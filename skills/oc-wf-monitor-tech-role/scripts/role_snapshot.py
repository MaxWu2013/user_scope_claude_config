#!/usr/bin/env python3
"""Point-in-time snapshot of what an OpenClaw tech role is doing.

Monitoring model: a tech role is a tech-lead agent driving a remote Claude Code over
SSH + tmux + an a2a room.  This script gathers the signals the fleet already produces
about one role (openclaw.json, observer.conf, `openclaw sessions/audit/cron`, runs/<RID>
artifacts, shared observer logs, `rig-target.sh verify`, git config drift) and renders
a status block or JSON; --record appends one NDJSON line per call for analyse_role_log.py.

Read-only rule: never send tmux keys, never edit a role's observer.conf / ROLE.md /
MONITORING.md / runs/<RID> state, never kill anything.  Only the monitor log dir is written.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

OC = Path.home() / ".openclaw"
SCRIPTS = OC / "skills" / "claude-observer" / "scripts"
LOGS = OC / "logs"
DEFAULT_LOG_DIR = LOGS / "role-monitor"
CONF_KEYS = ("OBSERVER_PEER_PREFIX", "OBSERVER_RIG_HOST", "OBSERVER_GIT_CWD",
             "OBSERVER_ESCALATE_TELEGRAM_TARGET", "OBSERVER_ALERT_SESSION_KEY", "OBSERVER_INVITED_COUNT")
FAIL_STATUSES = {"failed", "timed_out", "blocked", "cancelled"}
HEARTBEAT_TOOL_RE = re.compile(r"^heartbeat", re.I)
DISCREPANCY_RE = re.compile(
    r"path[-_ ]discrepan|discrepan\w*[^.;|]{0,60}\b(path|checkout|cwd|repo|worktree|dir)"
    r"|\b(path|checkout|cwd|repo|worktree|directory)\b[^.;|]{0,60}(discrepan|mismatch)"
    r"|CWD_MISMATCH|wrong (checkout|repo|worktree|cwd|directory)", re.I)
SEND_ACTION_RE = re.compile(r"send|enter|push_back|nudge|relay|reply|ack:|answer", re.I)
CONF_LINE_RE = re.compile(r"""^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(?:"((?:[^"\\]|\\.)*)"|'([^']*)'|([^\s#]*))""")
WATCHDOG_RE = re.compile(r"^(\S+) \[watchdog\] ([^|]+?) \| ([^|]*?) \| (.*)$")
NDJSON_RE = re.compile(r"^activity-(\d{4})-(\d\d)\.ndjson$")
KEEP_LINES, KEEP_CHARS, NDJSON_WARN_BYTES = 5, 300, 20 * 1024 * 1024


def log(msg):
    print(f"[{os.path.basename(sys.argv[0])}] {msg}", file=sys.stderr)


def iso_at(epoch=None):
    return dt.datetime.fromtimestamp(time.time() if epoch is None else epoch).astimezone().isoformat(timespec="seconds")


def ms_iso(ms):
    return None if ms is None else iso_at(ms / 1000)


def parse_iso(s):
    """ISO8601 string -> epoch seconds (None on failure); naive strings are local time."""
    try:
        return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()
    except (ValueError, AttributeError, TypeError):
        return None


def fmt_age(sec):
    if sec is None:
        return "?"
    s = int(max(sec, 0))
    m, h, d = s // 60, s // 3600, s // 86400
    return f"{s}s" if s < 90 else f"{m}m" if m < 90 else f"{h}h{m % 60:02d}m" if h < 48 else f"{d}d{h % 24}h"


def fmt_span(sec):
    """Approximate span: '~21.2d' / '~5.5h' / '~30m'."""
    return "?" if sec is None else f"~{sec / 86400:.1f}d" if sec >= 86400 else \
        f"~{sec / 3600:.1f}h" if sec >= 3600 else f"~{int(sec // 60)}m"


def fmt_counts(c):
    return ", ".join(f"{k} {v}" for k, v in sorted(c.items(), key=lambda kv: -kv[1])) or "none"


def parse_duration(text):
    """'30m' / '1h30m' / '45s' / '2d' -> seconds (None if unparsable)."""
    parts = re.findall(r"(\d+(?:\.\d+)?)\s*([smhd])", str(text or "").lower())
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return int(sum(float(n) * mult[u] for n, u in parts)) if parts else None


def run_cmd(args, timeout):
    """Run a command; returns (rc, stdout, stderr). rc=124 on timeout, 127 if missing."""
    try:
        p = subprocess.run(args, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout, p.stderr
    except subprocess.TimeoutExpired:
        return 124, "", f"timeout after {timeout}s: {' '.join(args)}"
    except FileNotFoundError as e:
        return 127, "", str(e)


def openclaw_json(args, timeout):
    rc, out, err = run_cmd(["openclaw", *args], timeout)
    if rc != 0:
        raise RuntimeError(f"openclaw {' '.join(args)} exit {rc}: {(err or out).strip()[-300:]}")
    i = out.find("{")  # the CLI may print banner lines before the JSON
    if i < 0:
        raise ValueError(f"openclaw {args[0]}: no JSON object in output")
    return json.JSONDecoder().raw_decode(out[i:])[0]


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def read_lines(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().splitlines()
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------- role identity
def load_roles():
    """Agents from openclaw.json; supports both agents.list[] and agents.entries{} layouts."""
    agents = read_json(OC / "openclaw.json").get("agents", {})
    raw = [(a.get("id"), a) for a in agents["list"]] if isinstance(agents.get("list"), list) \
        else list((agents.get("entries") or {}).items())
    roles = []
    for key, a in ((k, a) for k, a in raw if k and isinstance(a, dict)):
        ws = a.get("workspace") or ""
        base = os.path.basename(ws.rstrip("/"))
        canon = (a.get("id") if a.get("id") and a["id"] != a["id"].lower() else None) \
            or (base if base.lower() == str(key).lower() else None) or a.get("name") or key
        roles.append({"id": canon, "lc": str(key).lower(), "workspace": ws, "agent_dir": a.get("agentDir"),
                      "heartbeat_every": (a.get("heartbeat") or {}).get("every")})
    return roles


def resolve_role(name):
    roles = load_roles()
    for r in roles:
        if name.lower() in (r["id"].lower(), r["lc"]):
            return r
    print(f"error: unknown role '{name}'. Known roles: {', '.join(sorted(r['id'] for r in roles))}", file=sys.stderr)
    sys.exit(2)


def collect_identity(role):
    # observer.conf is parsed literally, line by line: never sourced and never $HOME-expanded,
    # because values such as TELEGRAM_STATE_DIR must expand on the remote, not here.
    conf = {m.group(1): next((g for g in m.groups()[1:] if g is not None), "")
            for m in map(CONF_LINE_RE.match, read_lines(Path(role["workspace"]) / "observer.conf")) if m}
    n = int(conf["OBSERVER_INVITED_COUNT"]) if conf.get("OBSERVER_INVITED_COUNT", "").isdigit() else 0
    invited = [{"n": i, **{k.lower(): conf.get(f"OBSERVER_INVITED_{i}_{k}", "") for k in ("NAME", "HOST", "CWD")}}
               for i in range(1, n + 1) if conf.get(f"OBSERVER_INVITED_{i}_NAME")]
    return {**role, "heartbeat_seconds": parse_duration(role.get("heartbeat_every")),
            "conf": {k: conf[k] for k in CONF_KEYS if k in conf}, "invited": invited}


# ---------------------------------------------------------------- sessions / audit / crons
def collect_sessions(lc, timeout, now):
    data = openclaw_json(["sessions", "--agent", lc, "--json"], timeout)
    out = {"main": None, "mirrors": {}, "total": len(data.get("sessions", []))}
    pat = re.compile(rf"^agent:{re.escape(lc)}:(room|pane)-(.+)$")
    for s in data.get("sessions", []):
        key, upd, m = s.get("key", ""), s.get("updatedAt"), pat.match(s.get("key", ""))
        if key == f"agent:{lc}:main":
            out["main"] = {"key": key, "status": s.get("status"), "updated_at": ms_iso(upd),
                           "idle_seconds": int(now - upd / 1000) if upd else None,
                           "total_tokens": s.get("totalTokens"), "model": s.get("model")}
        elif m:
            out["mirrors"].setdefault(m.group(2), {})[m.group(1)] = {"key": key, "updated_at": ms_iso(upd)}
    return out


def fetch_audit(lc, limit, timeout, pages=1, stop_before_ms=None):
    """Newest-first audit events; follows nextCursor for up to `pages` pages."""
    events, cursor = [], None
    for _ in range(max(pages, 1)):
        data = openclaw_json(["audit", "--agent", lc, "--limit", str(limit), "--json"]
                             + (["--cursor", str(cursor)] if cursor else []), timeout)
        page, cursor = data.get("events", []), data.get("nextCursor")
        events.extend(page)
        if not cursor or not page or (stop_before_ms and page[-1].get("occurredAt", 0) < stop_before_ms):
            break
    return events


def audit_runs(events):
    """Pair agent_run started/finished by runId and attach finished tool actions to their run."""
    runs = {}
    for e in events:
        if not e.get("runId"):
            continue
        r = runs.setdefault(e["runId"], {"id": e["runId"][:12], "start": None, "end": None, "status": None,
                                         "tools": Counter(), "failed": Counter()})
        act, ts = e.get("action", ""), e.get("occurredAt")
        if e.get("kind") == "agent_run":
            if act.endswith("started"):
                r["start"] = ts
            elif act.endswith("finished"):
                r["end"], r["status"] = ts, e.get("status")
        elif e.get("kind") == "tool_action" and act.endswith("finished"):
            r["tools"][e.get("toolName") or "?"] += 1
            r["failed"][e.get("toolName") or "?"] += e.get("status") in FAIL_STATUSES
    for r in runs.values():
        r["failed"] = +r["failed"]
    return runs


def summarise_audit(events):
    runs = list(audit_runs(events).values())
    s = {"events": len(events)}
    if events:
        ts = [e.get("occurredAt", 0) for e in events]
        s["window"] = {"oldest": ms_iso(min(ts)), "newest": ms_iso(max(ts)), "span_seconds": int((max(ts) - min(ts)) / 1000)}
    finished = [e for e in events if e.get("action", "").endswith("finished")]
    s["runs_started"], s["runs_finished"] = sum(1 for r in runs if r["start"]), sum(1 for r in runs if r["end"])
    s["failures_by_status"] = dict(Counter(e.get("status") for e in finished if e.get("status") != "succeeded"))
    tools, failed = sum((r["tools"] for r in runs), Counter()), sum((r["failed"] for r in runs), Counter())
    s["tool_finished"], s["tool_failed"] = sum(tools.values()), sum(failed.values())
    s["tool_mix"], s["tool_failures"] = dict(tools.most_common(10)), dict(failed.most_common(10))
    s["last_run_finished_at"] = ms_iso(max((r["end"] for r in runs if r["end"]), default=None))
    durs = [(r["end"] - r["start"]) / 1000 for r in runs if r["start"] and r["end"]]
    s["run_duration_median_s"] = round(statistics.median(durs), 1) if durs else None
    s["run_duration_max_s"] = round(max(durs), 1) if durs else None
    s["open_run_since"] = ms_iso(max((r["start"] for r in runs if r["start"] and not r["end"]), default=None))
    s["heartbeat_only"] = bool(runs) and all(HEARTBEAT_TOOL_RE.match(t) for r in runs for t in r["tools"])
    ordered = sorted(runs, key=lambda r: r["start"] or r["end"] or 0, reverse=True)[:15]
    s["recent_runs"] = [{**r, "tools": dict(r["tools"]), "failed": dict(r["failed"])} for r in ordered]
    return s


def collect_crons(lc, timeout, live_rids):
    data = openclaw_json(["cron", "list", "--all", "--json"], timeout)
    jobs, orphans, hb = [], [], None
    for j in data.get("jobs", []):
        if str(j.get("agentId") or "").lower() != lc:
            continue
        st, sched = j.get("state") or {}, j.get("schedule") or {}
        job = {"name": j.get("name") or "", "enabled": j.get("enabled"), "every_ms": sched.get("everyMs"),
               "schedule": sched.get("expr") or sched.get("kind"), "payload": (j.get("payload") or {}).get("kind"),
               "last_run_at": ms_iso(st.get("lastRunAtMs")),
               "last_status": st.get("lastRunStatus") or j.get("lastRunStatus"),
               "consecutive_errors": st.get("consecutiveErrors"), "consecutive_skipped": st.get("consecutiveSkipped"),
               "last_duration_ms": st.get("lastDurationMs"), "last_error": st.get("lastError") or j.get("lastRunError")}
        job["skipped_span_s"] = int(job["consecutive_skipped"] * job["every_ms"] / 1000) \
            if job["consecutive_skipped"] and job["every_ms"] else None
        if "-poll-" in job["name"]:  # archive-rid.sh names poll jobs <agentSlug>-poll-<RID>
            job["rid"] = job["name"].split("-poll-", 1)[1]
            orphans += [job["name"]] if job["rid"] not in live_rids else []
        hb = job if job["payload"] == "heartbeat" else hb
        jobs.append(job)
    return {"jobs": jobs, "heartbeat": hb, "orphaned_polls": orphans}


# ---------------------------------------------------------------- run artifacts
def scan_activity(path):
    """Last activity entry plus the first path/checkout-discrepancy mention and what followed it."""
    out, disc, prev_state = {"lines": 0, "last": None, "discrepancy": None}, None, None
    for line in filter(str.strip, read_lines(path)):
        out["lines"] += 1
        try:
            e = json.loads(line)
        except ValueError:
            e = None
        e = e if isinstance(e, dict) else {"note": line}
        actions = [str(a) for a in e.get("actions") or []]
        text = " ".join([str(e.get("note", "")), " ".join(actions), str(e.get("state_v2", ""))])
        state, m = e.get("state_v2"), (DISCREPANCY_RE.search(text) if disc is None else None)
        if m:
            disc = {"first_at": e.get("at"), "tick": e.get("tick"), "last_at": e.get("at"),
                    "excerpt": text[max(m.start() - 80, 0):m.end() + 120].strip(),
                    "later_send_actions": 0, "later_state_changes": 0}
        elif disc is not None:
            disc["later_send_actions"] += any(SEND_ACTION_RE.search(a) for a in actions)
            disc["later_state_changes"] += bool(state and prev_state and state != prev_state)
            disc["last_at"] = e.get("at") or disc["last_at"]
        prev_state = state or prev_state
        out["last"] = {k: e.get(k) for k in ("at", "tick", "state", "state_v2", "note", "actions")}
    out["discrepancy"] = disc
    return out


def read_run(path, now, archived=False):
    path = Path(path)
    r = {"rid": path.name, "archived": archived, "path": str(path)}
    if not (path / "parser-state.json").exists():
        r.update(ghost=True, mtime=iso_at(path.stat().st_mtime))
    else:
        ps = read_json(path / "parser-state.json")
        hist = ps.get("state_history") or []
        lp = parse_iso(ps.get("last_poll"))
        r.update(state=ps.get("state"), state_v2=ps.get("state_v2") or (hist[-1].get("state_v2") if hist else None),
                 first_seen=ps.get("first_seen"), last_poll=ps.get("last_poll"),
                 last_poll_age_s=int(now - lp) if lp else None, poll_count=ps.get("poll_count"),
                 consecutive_idle_polls=ps.get("consecutive_idle_polls"),
                 state_history=[{"at": h.get("at"), "state_v2": h.get("state_v2")} for h in hist],
                 has_final_report=any(isinstance(x, dict) and x.get("type") == "final_report"
                                      for x in (ps.get("entries") or {}).values()))
    if (path / "a2a" / "room.json").exists():
        room = read_json(path / "a2a" / "room.json")
        jc = room.get("join_cwd")
        jc = dict(jc) if isinstance(jc, dict) else ({"*": jc} if jc else {})
        jc.update({k[len("join_cwd_"):]: v for k, v in room.items() if k.startswith("join_cwd_")})
        r["room"] = {**{k: room.get(k) for k in ("room", "hosting", "restart_count", "watching", "peer_connected",
                                                  "peer_ever_connected", "join_confirmed", "join_confirmed_peers",
                                                  "updated_at")}, "join_cwd": jc}
    if (path / "thread-ledger.json").exists():
        claims = read_json(path / "thread-ledger.json")
        claims = claims.get("claims", []) if isinstance(claims, dict) else claims
        ver = sum(1 for c in claims if isinstance(c, dict) and c.get("verified") is True)
        r["ledger"] = {"total": len(claims), "verified": ver, "unverified": len(claims) - ver}
    esc = path / "escalations"
    r["escalations"] = sorted(p.name for p in esc.iterdir() if p.is_dir()) if esc.is_dir() else []
    if (path / "activity.log").exists():
        r["activity_mtime"] = iso_at((path / "activity.log").stat().st_mtime)
        r["activity"] = scan_activity(path / "activity.log")
        if "archived" in (r["activity"]["last"] or {}).get("actions", []):
            r["has_final_report"] = True
    return r


def list_run_dirs(workspace, archived=False):
    base = Path(workspace) / "runs" / (".archive" if archived else "")
    return sorted(p for p in base.iterdir() if p.is_dir() and not p.name.startswith(".")) if base.is_dir() else []


def collect_runs(workspace, now):
    live = []
    for p in list_run_dirs(workspace):
        try:
            run = read_run(p, now)
            run.pop("state_history", None)
            live.append(run)
        except Exception as e:  # noqa: BLE001 - one unreadable run must not hide the others
            live.append({"rid": p.name, "path": str(p), "error": f"{type(e).__name__}: {e}"})
    arch = sorted(list_run_dirs(workspace, archived=True), key=lambda p: p.stat().st_mtime, reverse=True)
    return {"live": live, "archived_count": len(arch), "latest_archived": [p.name for p in arch[:5]]}


# ---------------------------------------------------------------- target / logs / drift
def collect_target(ident, timeout):
    """rig-target.sh verify for the primary session and each invited peer (exit 7 WRONG_TARGET, 1 unreachable)."""
    out = []
    sessions = [("primary", ident["conf"].get("OBSERVER_PEER_PREFIX"))]
    for label, s in sessions + [(f"invited_{p['n']}", p["name"]) for p in ident["invited"]]:
        if not s:
            continue
        rc, so, se = run_cmd([str(SCRIPTS / "rig-target.sh"), "verify", "--session", s,
                              "--workspace", ident["workspace"]], timeout)
        line = ((so.strip() or se.strip()).splitlines() or [""])[-1]
        m = re.search(r"reason=(\S+)", line)
        reason = "OK" if rc == 0 else m.group(1) if m else "UNREACHABLE" if rc == 1 else f"EXIT_{rc}"
        out.append({"peer": label, "session": s, "ok": rc == 0, "exit": rc, "reason": reason, "line": line})
    return out


def role_rids(workspace):
    return {p.name for p in list_run_dirs(workspace) + list_run_dirs(workspace, True)}


def watchdog_for_role(ident, rids):
    """Parsed watchdog lines whose subject is one of the role's RIDs, its id, or its workspace."""
    out = []
    for line in read_lines(LOGS / "watchdog.log"):
        m = WATCHDOG_RE.match(line)
        if not m:
            continue
        ts, reason, subj, detail = (g.strip() for g in m.groups())
        if subj in rids or subj.lower() == ident["lc"] or ident["workspace"] in subj \
                or f"expected_role={ident['id']} " in detail:
            out.append({"ts": ts, "reason": reason, "subject": subj, "detail": detail, "line": line})
    return out


def send_keys_for_role(ident):
    sessions = ({ident["conf"].get("OBSERVER_PEER_PREFIX")} | {p["name"] for p in ident["invited"]}) - {None, ""}
    out = []
    for line in read_lines(LOGS / "tmux-send-keys.log"):
        f = line.split("\t")
        kv = dict(x.split("=", 1) for x in f[3:] if "=" in x)
        if len(f) >= 4 and kv.get("session") in sessions:
            out.append({"ts": f[0], "kind": f[1], "status": f[2], "session": kv["session"], "rid": kv.get("rid"),
                        "line": line.replace("\t", "  ")})
    return sorted(sessions), out


def collect_logs(ident, now):
    wd = watchdog_for_role(ident, role_rids(ident["workspace"]))
    sessions, sk = send_keys_for_role(ident)
    recent = [x for x in sk if (parse_iso(x["ts"]) or 0) >= now - 86400]
    return {"watchdog_tail": [x["line"] for x in wd[-50:]],
            "send_keys": {"sessions": sessions, "counts_all": dict(Counter(x["status"] for x in sk)),
                          "counts_24h": dict(Counter(x["status"] for x in recent)),
                          "last_non_ok": [x["line"][:300] for x in sk if x["status"] != "OK"][-5:]},
            "healer_tail": read_lines(LOGS / "pazzy-stuck-input-healer.log")[-5:],
            "invite_tail": [ln for ln in read_lines(LOGS / "a2a-invite-peers.log") if f"\trole={ident['lc']}\t" in ln][-5:]}


def collect_config_drift(workspace, timeout):
    rel = os.path.relpath(Path(workspace) / "observer.conf", OC)
    rc, out, err = run_cmd(["git", "-C", str(OC), "status", "--porcelain", "--", rel], timeout)
    if rc != 0:
        raise RuntimeError(f"git status exit {rc}: {err.strip()[-200:]}")
    return {"porcelain": out.strip(), "drift": bool(out.strip())}


# ---------------------------------------------------------------- transcripts
def capture_transcripts(ident, snap, limit, log_dir, timeout):
    # OpenClaw 9.4 deletes session transcripts on a retention schedule (the sessions dir only
    # holds *.jsonl.deleted.*.zst or nothing), so monitoring must keep its own copy of
    # chat.history if it wants to look at content or token spend later.
    lc = ident["lc"]
    known = {v["key"] for kinds in ((snap.get("sessions") or {}).get("mirrors") or {}).values() for v in kinds.values()}
    keys = [f"agent:{lc}:main"] + [k for run in (snap.get("runs") or {}).get("live", []) for kind in ("room", "pane")
                                   for k in [f"agent:{lc}:{kind}-{run['rid'].lower()}"] if not known or k in known]
    out_dir = Path(log_dir) / ident["id"] / "transcripts"
    out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    stamp, saved = f"{dt.datetime.now():%Y%m%dT%H%M%S}", []
    for key in keys:
        try:
            data = openclaw_json(["gateway", "call", "chat.history", "--json", "--params",
                                  json.dumps({"sessionKey": key, "limit": limit})], timeout)
            path = out_dir / f"{re.sub(r'[^A-Za-z0-9._-]+', '_', key)}-{stamp}.json"
            with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            usage = [m.get("usage") or {} for m in data.get("messages") or []]
            saved.append({"key": key, "path": str(path), "messages": len(data.get("messages") or []),
                          "output_tokens": sum(u.get("output") or 0 for u in usage),
                          "cost": round(sum((u.get("cost") or {}).get("total") or 0 for u in usage), 6)})
        except Exception as e:  # noqa: BLE001
            saved.append({"key": key, "error": f"{type(e).__name__}: {e}"})
    return saved


# ---------------------------------------------------------------- assemble
def derive_activity(snap, now):
    audit, main = snap.get("audit") or {}, (snap.get("sessions") or {}).get("main") or {}
    for state, since, basis in (("working", audit.get("open_run_since"), "agent_run started, not finished"),
                                ("idle", audit.get("last_run_finished_at"), "last agent_run finished"),
                                ("idle", main.get("updated_at"), "main session updatedAt")):
        if since:
            return {"state": state, "since": since, "for_seconds": int(now - parse_iso(since)), "basis": basis}
    return {"state": "unknown", "basis": "no audit events and no main session"}


def derive_alerts(snap):
    a, ident, audit = [], snap.get("role") or {}, snap.get("audit") or {}
    crons, live = snap.get("crons") or {}, (snap.get("runs") or {}).get("live", [])
    for t in snap.get("target") or []:
        if not t["ok"]:
            idle = " - no open run, fix before the next dispatch" if t["reason"] == "MISSING" and not live else ""
            a.append(f"target {t['session']} ({t['peer']}): {t['reason']}{idle}")
    if (snap.get("config_drift") or {}).get("drift"):
        a.append("observer.conf has uncommitted changes (roles must never edit their own config)")
    for r in live:
        room = r.get("room") or {}
        checks = [(r.get("error"), f"unreadable run dir: {r.get('error')}"),
                  (r.get("ghost"), "ghost run dir (no parser-state.json)"),
                  ((r.get("last_poll_age_s") or 0) > 86400,
                   f"last_poll {fmt_age(r.get('last_poll_age_s'))} ago - abandoned? (archive-rid.sh)"),
                  ((r.get("activity") or {}).get("discrepancy"), "activity log mentions a path/checkout discrepancy"),
                  ((room.get("restart_count") or 0) >= 3, f"a2a room restarted {room.get('restart_count')} times"),
                  (room and room.get("join_confirmed") is False, "a2a join not confirmed")]
        a += [f"{r['rid']}: {msg}" for cond, msg in checks if cond]
    a += [f"cron {name}: poll job without a live run dir" for name in crons.get("orphaned_polls", [])]
    hb = crons.get("heartbeat")
    if crons and ident.get("heartbeat_every") and not hb:
        a.append("no heartbeat cron job found for this role")
    elif hb and not hb["enabled"]:
        a.append(f"heartbeat cron {hb['name']} is disabled")
    elif hb and hb.get("last_status") == "skipped" and live:
        a.append(f"heartbeat skipped ({hb.get('last_error')}) while {len(live)} run(s) are open")
    a += [f"cron {j['name']} failing ({j.get('consecutive_errors')}x): {str(j.get('last_error'))[:120]}"
          for j in crons.get("jobs", []) if j["enabled"] and (j.get("consecutive_errors") or j.get("last_status") == "error")]
    if audit.get("tool_finished") and audit["tool_failed"] / audit["tool_finished"] > 0.10:
        a.append(f"tool failures {audit['tool_failed']}/{audit['tool_finished']} in the audit window "
                 f"({fmt_counts(audit['tool_failures'])})")
    if snap.get("errors"):
        a.append("partial data: " + ", ".join(sorted(snap["errors"])))
    return a


def collect(role, timeout=25, audit_limit=300, with_target=True):
    now, snap = time.time(), {"collected_at": iso_at(), "errors": {}}

    def section(name, fn):
        try:
            snap[name] = fn()
        except Exception as e:  # noqa: BLE001 - a partial snapshot beats no snapshot
            snap[name], snap["errors"][name] = None, f"{type(e).__name__}: {e}"
            log(f"{name}: {snap['errors'][name]}")

    section("role", lambda: collect_identity(role))
    ident = snap["role"] or {**role, "conf": {}, "invited": []}
    section("sessions", lambda: collect_sessions(role["lc"], timeout, now))
    section("audit", lambda: summarise_audit(fetch_audit(role["lc"], audit_limit, timeout)))
    section("runs", lambda: collect_runs(role["workspace"], now))
    live_rids = {r["rid"] for r in (snap["runs"] or {}).get("live", [])}
    section("crons", lambda: collect_crons(role["lc"], timeout, live_rids))
    if with_target:
        section("target", lambda: collect_target(ident, timeout))
    section("logs", lambda: collect_logs(ident, now))
    section("config_drift", lambda: collect_config_drift(role["workspace"], timeout))
    snap["activity"] = derive_activity(snap, now)
    snap["alerts"] = derive_alerts(snap)
    return snap


def render(snap):
    r, act = snap.get("role") or {}, snap.get("activity") or {}
    conf, main = r.get("conf", {}), (snap.get("sessions") or {}).get("main")
    L = [f"ROLE      {r.get('id')} (agent id {r.get('lc')})   snapshot {snap['collected_at']}",
         f"WORKSPACE {r.get('workspace')}",
         f"POINTS AT session={conf.get('OBSERVER_PEER_PREFIX', '?')} host={conf.get('OBSERVER_RIG_HOST', '?')} "
         f"cwd={conf.get('OBSERVER_GIT_CWD', '?')}"]
    L += [f"          invited #{p['n']} session={p['name']} host={p['host']} cwd={p['cwd']}" for p in r.get("invited", [])]
    sess = f"; main session {main.get('status') or '-'}, {main.get('total_tokens') or 0} tokens" if main else ""
    L.append(f"ACTIVITY  {act.get('state', '?').upper()} for {fmt_age(act.get('for_seconds'))} "
             f"(since {act.get('since', '?')}, {act.get('basis')}){sess}")
    a = snap.get("audit")
    if a and a["events"]:
        w = a["window"]
        L.append(f"AUDIT     {a['events']} events over {fmt_age(w['span_seconds'])} (newest {w['newest']}): "
                 f"{a['runs_finished']} runs finished, median {a['run_duration_median_s']}s, longest "
                 f"{a['run_duration_max_s']}s{'; heartbeat-only wakes' if a['heartbeat_only'] else ''}")
        L.append(f"          tools: {fmt_counts(dict(list(a['tool_mix'].items())[:6]))}; failed "
                 f"{a['tool_failed']}/{a['tool_finished']}" + (f" ({fmt_counts(a['tool_failures'])})" if a["tool_failed"] else ""))
    elif a is not None:
        L.append("AUDIT     no audit events for this agent")
    if c := snap.get("crons"):
        hb = c.get("heartbeat")
        L.append(f"HEARTBEAT every {r.get('heartbeat_every')} via {hb['name']} enabled={hb['enabled']} last="
                 f"{hb['last_run_at']} {hb['last_status']}" + (f" ({hb['last_error']})" if hb.get("last_error") else "")
                 + (f" consecutive_skipped={hb['consecutive_skipped']}" if hb.get("consecutive_skipped") is not None else "")
                 + (f" ({fmt_span(hb['skipped_span_s'])})" if hb.get("skipped_span_s") else "")
                 + (f" consecutive_errors={hb['consecutive_errors']}" if hb.get("consecutive_errors") else "")
                 if hb else f"HEARTBEAT every {r.get('heartbeat_every') or '-'}; no heartbeat cron job")
        for j in (j for j in c["jobs"] if j is not hb):
            every = fmt_age(j["every_ms"] / 1000) if j["every_ms"] else j["schedule"]
            L.append(f"CRON      {j['name']} enabled={j['enabled']} schedule={every} payload={j['payload']} "
                     f"last={j['last_status']}" + (f" ({str(j['last_error'])[:80]})" if j.get("last_error") else ""))
    if runs := snap.get("runs"):
        L.append(f"RUNS      {len(runs['live'])} live, {runs['archived_count']} archived "
                 f"(latest archived: {', '.join(runs['latest_archived'][:3]) or '-'})")
        for x in runs["live"]:
            room, led = x.get("room") or {}, x.get("ledger") or {}
            note = ((x.get("activity") or {}).get("last") or {}).get("note")
            L.append(f"  {x['rid']}: " + (x.get("error") or "GHOST (no parser-state.json)" if x.get("ghost") or x.get("error") else
                     f"state={x.get('state_v2')} last_poll {fmt_age(x.get('last_poll_age_s'))} ago, "
                     f"polls={x.get('poll_count')}; room restarts={room.get('restart_count', '-')} "
                     f"peer={room.get('peer_connected', '-')} join={room.get('join_confirmed', '-')}; "
                     f"ledger {led.get('verified', 0)}/{led.get('total', 0)} verified; escalations={len(x['escalations'])}"))
            L += [f"      last note: {str(note)[:160]}"] if note else []
    L += [f"TARGET    {t['peer']}: {t['line'][:220] or t['reason']}" for t in snap.get("target") or []]
    if lg := snap.get("logs"):
        sk = lg["send_keys"]
        L.append(f"SENDKEYS  {','.join(sk['sessions'])}: 24h [{fmt_counts(sk['counts_24h'])}]; all-time [{fmt_counts(sk['counts_all'])}]")
        wd = Counter(m.group(2).strip() for m in map(WATCHDOG_RE.match, lg["watchdog_tail"]) if m)
        L.append(f"WATCHDOG  last {len(lg['watchdog_tail'])} role lines: {fmt_counts(wd)}")
        L += [f"          newest: {lg['watchdog_tail'][-1][:170]}"] if lg["watchdog_tail"] else []
    if (d := snap.get("config_drift")) is not None:
        L.append(f"CONFIG    observer.conf {'DRIFT: ' + d['porcelain'] if d['drift'] else 'clean (matches git)'}")
    L += [f"CAPTURED  {t['key']}: " + (t.get("error") or f"{t['messages']} msgs -> {t['path']}")
          for t in snap.get("transcripts") or []]
    L.append("ALERTS    none" if not snap["alerts"] else "ALERTS")
    return "\n".join(L + [f"  - {x}" for x in snap["alerts"]])


# ---------------------------------------------------------------- persistence
def slim_logs(lg, prev_logs):
    """Counts plus the last few interesting lines not already recorded; full tails stay in terminal/--json output."""
    wd = [m for m in map(WATCHDOG_RE.match, lg["watchdog_tail"]) if m]
    picks = [(m.group(1), m.group(0)) for m in wd]
    picks += [(ln.split()[0], ln) for ln in lg["send_keys"]["last_non_ok"] + lg["healer_tail"] if ln.strip()]
    picks = sorted(((parse_iso(t) or 0, ln) for t, ln in picks), key=lambda p: p[0])
    mark = (prev_logs or {}).get("interesting_through") or 0
    newest = max([mark] + [t for t, _ in picks])
    picks = [p for p in picks if p[0] > mark]
    return {"persisted": "summary", "interesting_through": newest,
            "watchdog": {"lines": len(lg["watchdog_tail"]),
                         "reason_counts": dict(Counter(m.group(2).strip() for m in wd))},
            "send_keys": {k: lg["send_keys"][k] for k in ("sessions", "counts_all", "counts_24h")},
            "healer_lines": len(lg["healer_tail"]), "invite_lines": len(lg["invite_tail"]),
            "interesting": [ln.replace("\t", "  ")[:KEEP_CHARS] for _, ln in picks[-KEEP_LINES:]]}


def last_record(path):
    """Last NDJSON record of `path` (None if missing/unparsable); reads only the file's tail."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size, chunk = f.tell(), 65536
            while True:
                f.seek(max(size - chunk, 0))
                lines = f.read().splitlines()
                if len(lines) > 1 or chunk >= size:
                    break
                chunk *= 4
        return json.loads(lines[-1]) if lines else None
    except (OSError, ValueError):
        return None


def persisted_form(snap, prev, full_logs):
    """The recorded copy: slim logs, and role identity / recent_runs / log lines only when new since the previous record."""
    out, prev = dict(snap), (prev or {}).get("snapshot") or {}
    if r := snap.get("role"):
        h = digest(r)
        out["role"] = {"id": r.get("id"), "digest": h} if (prev.get("role") or {}).get("digest") == h else {**r, "digest": h}
    if snap.get("logs") and not full_logs:
        out["logs"] = slim_logs(snap["logs"], prev.get("logs"))
    if c := snap.get("crons"):
        hb = c.get("heartbeat") or {}
        out["crons"] = {**{k: v for k, v in c.items() if k != "heartbeat"}, "heartbeat_job": hb.get("name"),
                        "heartbeat_counters": {k: hb.get(k) for k in ("consecutive_skipped", "consecutive_errors",
                                                                      "skipped_span_s")} if hb else None}
    if (a := snap.get("audit")) and a.get("recent_runs"):
        digests = [digest(r) for r in a["recent_runs"]]
        seen = set((prev.get("audit") or {}).get("recent_run_digests") or [])
        out["audit"] = {**a, "recent_runs": [r for r, h in zip(a["recent_runs"], digests) if h not in seen],
                        "recent_run_digests": digests}
    return out


def digest(obj):
    return hashlib.sha1(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()[:8]


def prune(log_dir, role_id, days):
    """Delete captured transcripts and whole-month NDJSON files older than `days`; never touches reports/."""
    d, cutoff, gone = Path(log_dir) / role_id, time.time() - days * 86400, []
    tdir = d / "transcripts"
    for p in (tdir.iterdir() if tdir.is_dir() else []):
        if p.is_file() and p.stat().st_mtime < cutoff:
            p.unlink(); gone.append(p.name)
    for p in (d.iterdir() if d.is_dir() else []):
        if p.is_file() and (m := NDJSON_RE.match(p.name)):
            y, mo = int(m.group(1)), int(m.group(2))
            if dt.datetime(y + mo // 12, mo % 12 + 1, 1).timestamp() < cutoff:  # month ended before the cutoff
                p.unlink(); gone.append(p.name)
    log(f"pruned {len(gone)} file(s) older than {days}d under {d}" + (f": {', '.join(gone[:10])}" if gone else ""))


def append_record(log_dir, role_id, snap, full_logs=False):
    d = Path(log_dir) / role_id
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = d / f"activity-{dt.datetime.now():%Y-%m}.ndjson"
    rec = persisted_form(snap, last_record(path), full_logs)
    data = (json.dumps({"schema": 1, "ts": snap["collected_at"], "role": role_id, "snapshot": rec},
                       ensure_ascii=False, default=str, separators=(",", ":")) + "\n").encode()
    # One O_APPEND write per record so concurrent cron runs never interleave lines.
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600), "wb", buffering=0) as f:
        if (n := f.write(data)) != len(data):
            log(f"short write to {path}: {n}/{len(data)} bytes")
    if (size := path.stat().st_size) > NDJSON_WARN_BYTES:
        log(f"warning: {path} is {size / 1048576:.1f} MB (> {NDJSON_WARN_BYTES // 1048576} MB); "
            f"consider --prune-days N to drop old months and transcripts")
    return path, len(data)


def main():
    ap = argparse.ArgumentParser(description="Read-only status snapshot of an OpenClaw tech role.")
    ap.add_argument("--role", required=True, help="role id, any letter case (e.g. techMacTech)")
    ap.add_argument("--record", action="store_true", help="append the snapshot to <log-dir>/<role>/activity-YYYY-MM.ndjson")
    ap.add_argument("--capture-transcript", type=int, metavar="N",
                    help="also save the last N chat.history messages of the main + live RID mirror sessions")
    ap.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR), help=f"default {DEFAULT_LOG_DIR}")
    ap.add_argument("--json", action="store_true", help="print the snapshot as one JSON object")
    ap.add_argument("--timeout", type=int, default=25, help="seconds per external command (default 25)")
    ap.add_argument("--full-logs", action="store_true",
                    help="with --record, persist the full log tails (one-off deep capture) instead of counts + last lines")
    ap.add_argument("--prune-days", type=int, metavar="N",
                    help="first delete this role's captured transcripts and monthly NDJSON files older than N days "
                         "(reports are never deleted; default: no pruning)")
    args = ap.parse_args()
    if args.capture_transcript is not None and args.capture_transcript < 1:
        ap.error("--capture-transcript must be >= 1")
    if args.prune_days is not None and args.prune_days < 1:
        ap.error("--prune-days must be >= 1")
    role = resolve_role(args.role)
    snap = collect(role, args.timeout)
    snap["role"] = snap["role"] or role
    try:
        if args.prune_days:
            prune(args.log_dir, role["id"], args.prune_days)
        if args.capture_transcript:
            snap["transcripts"] = capture_transcripts(snap["role"], snap, args.capture_transcript, args.log_dir, args.timeout)
        if args.record:
            path, n = append_record(args.log_dir, role["id"], snap, args.full_logs)
            log(f"recorded {n} bytes{' (full logs)' if args.full_logs else ''} -> {path}")
    except OSError as e:
        log(f"could not write under {args.log_dir}: {e}")
    print(json.dumps(snap, indent=2, ensure_ascii=False, default=str) if args.json else render(snap))
    return 0


if __name__ == "__main__":
    sys.exit(main())
