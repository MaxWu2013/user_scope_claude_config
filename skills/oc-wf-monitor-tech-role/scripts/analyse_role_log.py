#!/usr/bin/env python3
"""Analyse an OpenClaw tech role's monitoring history and suggest runbook/config fixes.

Monitoring model: role_snapshot.py --record appends one NDJSON snapshot per call to
<log-dir>/<Role>/activity-YYYY-MM.ndjson.  This script combines those snapshots with a
live snapshot, a deeper live audit page, every run dir (live and archived) and the shared
observer logs filtered to the window, so it still produces a useful report on the very
first run.  Detectors are derived from real fleet incidents; each finding names concrete
evidence and one change to the ROLE's runbook or configuration.

Read-only rule: nothing here touches tmux, a role's observer.conf/ROLE.md/MONITORING.md or
runs/<RID> state.  Writes: the report under the monitor log dir and, only with
--learnings, an append to workspaces/<Role>/.learnings/LEARNINGS.md.
"""
import argparse
import datetime as dt
import json
import os
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from pathlib import Path

sys.dont_write_bytecode = True
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import role_snapshot as rs  # noqa: E402

SEV_RANK = {"critical": 0, "warn": 1, "info": 2}
AWAITING_REMOTE = {"working", "idle_a2a_owns_closure", "team_attention"}
ESC_TS_RE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d)-(\d\d)-(\d\d)([+-]\d\d)-(\d\d)$")
# Fleet-wide changes a heartbeat counter's start date is checked against (date, what changed).
FLEET_EVENTS = [("2026-09-16", "OpenClaw 9.4 cutover")]


def parse_since(text):
    if text == "all":
        return None
    m = re.fullmatch(r"(\d+)([hdw])", text)
    if not m:
        raise argparse.ArgumentTypeError("use e.g. 24h, 7d, 2w or all")
    return int(m.group(1)) * {"h": 3600, "d": 86400, "w": 604800}[m.group(2)]


def ts_of(s):
    return rs.parse_iso(s) or 0


def esc_ts(name):
    m = ESC_TS_RE.match(name)
    return rs.parse_iso(f"{m.group(1)}:{m.group(2)}:{m.group(3)}{m.group(4)}:{m.group(5)}") if m else None


# ---------------------------------------------------------------- loading
def load_snapshots(role_dir, since):
    snaps, bad = [], 0
    for path in sorted(role_dir.glob("activity-*.ndjson")):
        for line in rs.read_lines(path):
            try:
                rec = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if since is None or ts_of(rec.get("ts")) >= since:
                snaps.append(rec)
    if bad:
        rs.log(f"skipped {bad} unparsable snapshot line(s)")
    return sorted(snaps, key=lambda r: ts_of(r.get("ts")))


def load_transcripts(role_dir, since):
    """Token/cost totals from captured chat.history copies, de-duplicated across captures."""
    seen, tot = set(), Counter()
    files = [p for p in (role_dir / "transcripts").glob("*.json")
             if since is None or p.stat().st_mtime >= since] if (role_dir / "transcripts").is_dir() else []
    for p in files:
        try:
            data = rs.read_json(p)
        except (OSError, ValueError):
            continue
        for m in data.get("messages") or []:
            meta = m.get("__openclaw") or {}
            key = meta.get("id") or m.get("idempotencyKey") or (data.get("sessionKey"), m.get("timestamp"), m.get("role"))
            if key in seen or not m.get("usage"):
                continue
            if since is not None and (m.get("timestamp") or 0) / 1000 < since:
                continue
            seen.add(key)
            u = m["usage"]
            tot["messages"] += 1
            tot["input"] += u.get("input") or 0
            tot["output"] += u.get("output") or 0
            tot["cache_read"] += u.get("cacheRead") or 0
            tot["cost"] += (u.get("cost") or {}).get("total") or 0
    return {"files": len(files), **tot}


def in_window(run, since):
    if since is None:
        return True
    times = [ts_of(run.get(k)) for k in ("last_poll", "first_seen", "activity_mtime", "mtime")]
    return max(times) >= since


def load_run_dirs(workspace, since, now):
    runs = []
    for archived in (False, True):
        for p in rs.list_run_dirs(workspace, archived):
            try:
                r = rs.read_run(p, now, archived)
            except Exception as e:  # noqa: BLE001
                r = {"rid": p.name, "archived": archived, "path": str(p), "error": str(e)}
            if not archived or in_window(r, since):
                runs.append(r)
    return runs


def merge_runs(events, snaps, since):
    """Agent runs from the live audit page plus every snapshot's recent_runs, keyed by short runId."""
    merged = {}
    for rec in snaps:
        for r in ((rec.get("snapshot") or {}).get("audit") or {}).get("recent_runs") or []:
            merged[r["id"]] = r
    for r in rs.audit_runs(events).values():
        merged[r["id"]] = {**r, "tools": dict(r["tools"]), "failed": dict(r["failed"])}
    all_runs = sorted(merged.values(), key=lambda r: r.get("start") or r.get("end") or 0)
    win = [r for r in all_runs if since is None or ((r.get("start") or r.get("end") or 0) / 1000) >= since]
    return all_runs, win


# ---------------------------------------------------------------- metrics
def state_durations(runs, since, now):
    out = Counter()
    for r in runs:
        hist = [(ts_of(h["at"]), h.get("state_v2") or "unknown") for h in r.get("state_history") or [] if h.get("at")]
        end = ts_of(r.get("last_poll")) or now
        for i, (t, st) in enumerate(hist):
            nxt = hist[i + 1][0] if i + 1 < len(hist) else end
            lo = max(t, since or 0)
            if nxt > lo:
                out[st] += nxt - lo
    return {k: int(v) for k, v in out.most_common()}


def compute_metrics(ctx):
    since, now, win = ctx["since"], ctx["now"], ctx["win_runs"]
    first = min([since or now] + [((r.get("start") or r.get("end")) / 1000) for r in win if r.get("start") or r.get("end")])
    days = max((now - (since if since is not None else first)) / 86400, 1 / 24)
    tools, failed = Counter(), Counter()
    for r in win:
        tools.update(r.get("tools") or {})
        failed.update(r.get("failed") or {})
    durs = [(r["end"] - r["start"]) / 1000 for r in win if r.get("start") and r.get("end")]
    rid_runs = [r for r in ctx["run_dirs"] if not r.get("ghost")]
    rids = {r["rid"] for r in rid_runs}
    for rec in ctx["snaps"]:
        rids |= {x["rid"] for x in (((rec.get("snapshot") or {}).get("runs") or {}).get("live") or [])}
    escs = [(r["rid"], e) for r in ctx["run_dirs"] for e in r.get("escalations") or []
            if since is None or (esc_ts(e) or 0) >= since]
    return {
        "snapshots": len(ctx["snaps"]),
        "snapshot_range": [ctx["snaps"][0]["ts"], ctx["snaps"][-1]["ts"]] if ctx["snaps"] else None,
        "audit_events_live": len(ctx["events"]),
        "audit_oldest": rs.ms_iso(min(e["occurredAt"] for e in ctx["events"])) if ctx["events"] else None,
        "agent_runs": len(win), "runs_per_day": round(len(win) / days, 1),
        "tool_mix": dict(tools.most_common(10)), "tool_finished": sum(tools.values()),
        "tool_failed": sum(failed.values()), "tool_failures": dict(failed.most_common(5)),
        "tool_failure_rate": round(sum(failed.values()) / sum(tools.values()), 3) if tools else None,
        "run_duration_median_s": round(statistics.median(durs), 1) if durs else None,
        "run_duration_max_s": round(max(durs), 1) if durs else None,
        "transcripts": ctx["transcripts"],
        "parser_state_seconds": state_durations(rid_runs, since, now),
        "rids_seen": len(rids), "rids_archived": sum(1 for r in rid_runs if r["archived"]),
        "archive_rate": round(sum(1 for r in rid_runs if r["archived"]) / len(rid_runs), 2) if rid_runs else None,
        "escalations": len(escs),
        "send_keys_status": dict(Counter(x["status"] for x in ctx["send_keys"])),
        "watchdog_reasons": dict(Counter(x["reason"] for x in ctx["watchdog"])),
    }


# ---------------------------------------------------------------- detectors
def F(fid, sev, title, evidence, why, suggestion, at=None):
    return {"id": fid, "severity": sev, "title": title, "evidence": [e.replace("\t", "  ") for e in evidence[:8]],
            "why": why, "suggestion": suggestion, "at": at}


def span_of(items):
    ts = sorted(x["ts"] for x in items)
    return f"{ts[0]} .. {ts[-1]}" if ts else "-"


def detect(ctx):
    out, live, ident, ws = [], ctx["live"], ctx["ident"], ctx["ident"]["workspace"]
    sk, wd, now = ctx["send_keys"], ctx["watchdog"], ctx["now"]
    live_runs = [r for r in ctx["run_dirs"] if not r["archived"]]
    verify = f"{rs.SCRIPTS}/rig-target.sh verify --session <s> --workspace {ws}"

    # wrong_target
    ev, last = [], None
    for x in sk:
        if x["status"] == "BLOCKED-WRONG-TARGET":
            ev.append(f"tmux-send-keys.log: {x['line']}"); last = x["ts"]
    for x in wd:
        if x["reason"] == "wrong-target":
            ev.append(f"watchdog.log: {x['line']}"); last = max(last or "", x["ts"])
    missing = []
    for t in live.get("target") or []:
        if t["ok"] or t["reason"] == "UNREACHABLE":
            continue
        if t["reason"] == "MISSING":
            missing.append(t)
        else:
            ev.append(f"live rig-target verify: {t['line']}"); last = live["collected_at"]
    if ev:
        fixes = sorted({m.group(1) for e in ev for m in [re.search(r'fix="([^"]+)"', e)] if m})
        reasons = sorted({m.group(1) for e in ev for m in [re.search(r"reason=(\w+)", e)] if m})
        out.append(F("wrong_target", "critical", f"{len(ev)} wrong-target signal(s) ({', '.join(reasons) or 'see evidence'})", ev,
                     "Keys sent to an unverified target type into another role's Claude or a stray pane; a role must "
                     "never drive a session that rig-target.sh does not report as TARGET_OK.",
                     f"Make `{verify}` == TARGET_OK a hard precondition in the role's runbook before every send"
                     + (f"; the verifier's own fix for this incident: {'; '.join(fixes)}" if fixes else "")
                     + ".", last))
    if missing:
        sev = "critical" if live_runs else "info"
        fixes = [m.group(1) for t in missing for m in [re.search(r'fix="([^"]+)"', t["line"])] if m]
        out.append(F("wrong_target", sev, "Remote tmux session(s) missing" + ("" if live_runs else " (role idle)"),
                     [f"live rig-target verify: {t['line']}" for t in missing],
                     "A missing session means the next dispatch has nothing verified to drive; with an open RID "
                     "the run is silently stalled.",
                     "Before the next dispatch run " + ("; ".join(f"`{x}`" for x in fixes) or "the verifier's fix= command")
                     + "; if a RID is open, escalate instead of retrying sends.", live["collected_at"]))

    # path_discrepancy_ignored
    for r in ctx["run_dirs"]:
        d = (r.get("activity") or {}).get("discrepancy")
        if d and (d["later_send_actions"] or d["later_state_changes"]):
            out.append(F("path_discrepancy_ignored", "critical", f"{r['rid']}: path/checkout discrepancy noted, run kept going",
                         [f"{r['path']}/activity.log tick {d['tick']} at {d['first_at']}: \"{d['excerpt'][:200]}\"",
                          f"afterwards: {d['later_send_actions']} tick(s) with send/ack actions and "
                          f"{d['later_state_changes']} state change(s), last at {d['last_at']}"],
                         "A role that notices it is in the wrong checkout but keeps sending drives someone else's "
                         "work (techX drove techPM's session for two days this way).",
                         "Add a STOP rule to the role's runbook: on any path/cwd/checkout discrepancy, halt all sends "
                         f"for that RID, run `{verify}`, and escalate to the operator before continuing.", d["last_at"]))

    # config_self_edit
    drift = live.get("config_drift") or {}
    past = [rec["ts"] for rec in ctx["snaps"] if ((rec.get("snapshot") or {}).get("config_drift") or {}).get("drift")]
    wdd = [x for x in wd if x["reason"] == "config-drift"]
    if drift.get("drift") or past or wdd:
        ev = ([f"git status --porcelain: {drift['porcelain']}"] if drift.get("drift") else [])
        ev += [f"snapshot {t}: observer.conf drift" for t in past[-3:]] + [f"watchdog.log: {x['line'][:200]}" for x in wdd[-3:]]
        out.append(F("config_self_edit", "critical" if drift.get("drift") else "warn",
                     "observer.conf changed outside a commit" + ("" if drift.get("drift") else " (since resolved)"), ev,
                     "observer.conf is operator-owned; a role editing it can silently retarget itself "
                     "(the 2026-09-10 techX failure).",
                     f"Revert or commit {ws}/observer.conf deliberately, and add to the role's runbook: "
                     "'never edit observer.conf - escalate config changes to the operator'.",
                     live["collected_at"] if drift.get("drift") else (wdd[-1]["ts"] if wdd else past[-1])))

    # foreign_input_submitted / stuck_input_loop
    by_sess = defaultdict(list)
    for x in sk:
        by_sess[x["session"]].append(x)
    for s, items in by_sess.items():
        c, lastts = Counter(x["status"] for x in items), max(x["ts"] for x in items)
        foreign = [x for x in items if x["status"] in ("ENTER-ONLY-OK", "ENTER-ONLY-REFUSED-FOREIGN")]
        stuck = [x for x in items if x["status"] in ("ENTER-ONLY-NOOP", "ENTER-ONLY-NOT-CONFIRMED")]
        if c["ENTER-ONLY-REFUSED-FOREIGN"] or c["ENTER-ONLY-OK"] >= 3:
            out.append(F("foreign_input_submitted", "warn", f"session {s}: Enter submitted pre-existing input",
                         [f"tmux-send-keys.log session={s}: ENTER-ONLY-OK x{c['ENTER-ONLY-OK']}, "
                          f"ENTER-ONLY-REFUSED-FOREIGN x{c['ENTER-ONLY-REFUSED-FOREIGN']} between {span_of(foreign)}"]
                         + [x["line"][:200] for x in foreign[-2:]],
                         "A blind Enter submits whatever text sits in the remote prompt, including text a human or "
                         "another role typed.",
                         "Runbook: capture the pane and confirm the pending input is the role's own message before any "
                         "enter-only; otherwise escalate.", lastts))
        if len(stuck) >= 3:
            rids = Counter(x["rid"] for x in stuck if x.get("rid"))
            out.append(F("stuck_input_loop", "warn", f"session {s}: stuck-input loop; do not keep blind-Entering",
                         [f"tmux-send-keys.log session={s}: ENTER-ONLY-NOOP x{c['ENTER-ONLY-NOOP']}, "
                          f"ENTER-ONLY-NOT-CONFIRMED x{c['ENTER-ONLY-NOT-CONFIRMED']} between {span_of(stuck)}"
                          + (f"; RIDs: {rs.fmt_counts(rids)}" if rids else "")] + [x["line"][:200] for x in stuck[-2:]],
                         "Repeated Enters that change nothing mean the prompt is wedged; each retry burns a tick and "
                         "can submit stale text once it unwedges.",
                         "Runbook: after 2 enter-only NOOP/NOT-CONFIRMED on a RID, stop and escalate with a pane "
                         "capture instead of retrying.", lastts))

    # content_relay
    cr = [x for x in sk if x["status"] in ("BLOCKED-CONTENT-RELAY", "CONTENT-RELAY-OVERRIDE")]
    if cr:
        c = Counter(x["status"] for x in cr)
        out.append(F("content_relay", "warn", f"Content relayed through tmux {len(cr)} time(s)",
                     [f"tmux-send-keys.log: {rs.fmt_counts(c)} between {span_of(cr)}"]
                     + [x["line"][:200] for x in cr[-3:]],
                     "When an a2a room exists, tmux carrying message content duplicates the channel and the remote "
                     "gets the same instruction twice.",
                     "Runbook: deliver content via the a2a room (real-a2a send) and reserve tmux for Enter/approval keys; "
                     "CONTENT-RELAY-OVERRIDE must cite why a2a was unavailable.", cr[-1]["ts"]))

    # a2a_unhealthy
    for r in ctx["run_dirs"]:
        room = r.get("room")
        if not room:
            continue
        ev, sev, working = [], "warn", (not r["archived"] and (r.get("state_v2") or "").startswith("working"))
        if (room.get("restart_count") or 0) >= 3:
            ev.append(f"restart_count={room['restart_count']}")
        span = ts_of(r.get("last_poll")) - ts_of(r.get("first_seen"))
        if room.get("peer_ever_connected") is False and span > 600:
            ev.append(f"peer_ever_connected=false after {rs.fmt_age(span)}")
        if room.get("join_confirmed") is False and working:
            ev.append("join_confirmed=false while the run is working"); sev = "critical"
        bad = {k: v for k, v in (room.get("join_cwd") or {}).items() if v != "verified"}
        if bad:
            ev.append(f"join_cwd not verified: {bad}"); sev = "critical" if not r["archived"] else sev
        if ev:
            out.append(F("a2a_unhealthy", sev, f"{r['rid']}: a2a room unhealthy",
                         [f"{r['path']}/a2a/room.json: " + "; ".join(ev)],
                         "Without a confirmed join from the right cwd, the remote may never see instructions or may "
                         "be answering from the wrong checkout.",
                         "Runbook: treat join_confirmed/join_cwd=verified as a gate before dispatch; after 2 room "
                         "restarts escalate instead of re-running a2a-room-ensure.", r.get("last_poll")))

    for r in ctx["run_dirs"]:
        led = r.get("ledger") or {}
        if r.get("has_final_report") and led.get("unverified"):
            out.append(F("ledger_unverified", "warn", f"{r['rid']}: done with {led['unverified']} unverified claim(s)",
                         [f"{r['path']}/thread-ledger.json: {led['verified']}/{led['total']} verified, final report present"],
                         "A final report accepted over unverified ledger claims means user requirements may be unmet.",
                         "Runbook: the verification gate must refuse archive/ack while any thread-ledger claim is "
                         "verified=false; push back on the specific claim ids instead.", r.get("last_poll")))
    for r in live_runs:
        if (r.get("last_poll_age_s") or 0) > 86400:
            out.append(F("abandoned_run", "warn", f"{r['rid']}: no poll for {rs.fmt_age(r['last_poll_age_s'])}",
                         [f"{r['path']}/parser-state.json last_poll={r['last_poll']} state={r.get('state_v2')}"],
                         "Unarchived stale runs keep watchdog noise, cron jobs and a2a daemons alive.",
                         f"Close it with `{rs.SCRIPTS}/archive-rid.sh` (RID {r['rid']}) or resume it explicitly; add a "
                         "runbook rule to archive within 24h of the final report.", r.get("last_poll")))
        if r.get("ghost"):
            out.append(F("ghost_run_dir", "info", f"{r['rid']}: ghost run dir", [f"{r['path']} has no parser-state.json"],
                         "Left by a stale tick; it confuses RID listings and orphan detection.",
                         "Move it to runs/.archive/ (operator) and have the role's tick refuse to create run dirs "
                         "for RIDs it has not started.", r.get("mtime")))
    for name in (live.get("crons") or {}).get("orphaned_polls", []):
        out.append(F("orphaned_cron", "warn", f"poll cron {name} has no live run dir", [f"openclaw cron list: {name}"],
                     "Orphaned poll jobs wake the role for a job that no longer exists.",
                     f"Remove the job (openclaw cron) and make archive-rid.sh --cron-name part of the role's close-out "
                     "checklist.", live["collected_at"]))

    out += detect_heartbeat(ctx, live_runs)

    m = ctx["metrics"]
    if m["tool_finished"] >= 10 and m["tool_failed"] / m["tool_finished"] > 0.10:
        top = ", ".join(f"{k} x{v}" for k, v in m["tool_failures"].items())
        out.append(F("tool_failure_rate", "warn", f"Tool failure rate {m['tool_failure_rate']:.0%}",
                     [f"audit: {m['tool_failed']}/{m['tool_finished']} finished tool actions failed ({top})"],
                     "Failing tool calls waste ticks and often mean the runbook prescribes a command that no longer works.",
                     f"Run `role_snapshot.py --role {ident['id']} --capture-transcript 200` to see the failing calls, "
                     "then correct the command forms in the role's runbook.", None))
    loops = sorted(((n, tool, r) for r in ctx["win_runs"] for tool, n in (r.get("tools") or {}).items() if n > 20),
                   key=lambda x: -x[0])
    if loops:
        def dur(r):
            return rs.fmt_age((r["end"] - r["start"]) / 1000) if r.get("start") and r.get("end") else "?"
        out.append(F("repeat_tool_loop", "info", f"{len(loops)} run(s) called one tool >20 times - possible poll loop",
                     [f"audit run {r['id']} started {rs.ms_iso(r.get('start'))}: {tool} x{n} in {dur(r)}"
                      for n, tool, r in loops],
                     "Long same-tool streaks inside one turn are often sleep/poll loops that keep the role busy and "
                     "blind to new messages (legitimate long reviews look similar - check the transcript).",
                     "Runbook: never poll in-turn; end the turn and let the poll cron / heartbeat wake the role.",
                     max(rs.ms_iso(r.get("start") or r.get("end")) or "" for _, _, r in loops)))
    act = live.get("activity") or {}
    if act.get("state") == "idle":
        for r in live_runs:
            if not r.get("ghost") and r.get("state_v2") not in AWAITING_REMOTE:
                out.append(F("idle_but_open", "info", f"{r['rid']}: role idle while run is {r.get('state_v2')}",
                             [f"role idle for {rs.fmt_age(act.get('for_seconds'))}; {r['path']} state={r.get('state_v2')}"],
                             "The ball is in the role's court but nothing is waking it to act.",
                             "Confirm the poll cron for this RID is enabled, or archive the RID if the work is done.",
                             r.get("last_poll")))
    if not ctx["snaps"] and not ctx["events"]:
        out.append(F("no_data", "info", "No snapshots and no audit events in the window", [f"{ctx['role_dir']} has no snapshots"],
                     "Without history the analysis can only describe the present.",
                     f"Schedule `role_snapshot.py --role {ident['id']} --record` every 15 min (cron) so trends accumulate.", None))
    return sorted(out, key=lambda f: (SEV_RANK[f["severity"]], -ts_of(f["at"])))


def detect_heartbeat(ctx, live_runs):
    hb = (ctx["live"].get("crons") or {}).get("heartbeat") or {}
    if hb.get("consecutive_skipped") is not None or hb.get("consecutive_errors") is not None:
        return heartbeat_from_counters(ctx, hb, live_runs)
    return heartbeat_from_audit(ctx, live_runs)


def fleet_event_near(epoch, days=2):
    for day, what in FLEET_EVENTS:
        if abs(epoch - ts_of(day + "T00:00:00")) <= days * 86400:
            return f"{day} {what}"
    return None


def heartbeat_from_counters(ctx, hb, live_runs):
    """OpenClaw's own per-job counters: exact, unlike inferring wakes from a truncated audit window."""
    ident, ws, out = ctx["ident"], ctx["ident"]["workspace"], []
    interval = (hb.get("every_ms") or 0) / 1000 or ident.get("heartbeat_seconds")
    skipped, errors = hb.get("consecutive_skipped") or 0, hb.get("consecutive_errors") or 0
    sev, idle = ("critical", "") if live_runs else ("warn", " (role idle)")
    err = json.dumps(hb["last_error"]) if hb.get("last_error") else "none recorded"
    state = (f"openclaw cron {hb.get('name')}: enabled={hb.get('enabled')} lastRunAt={hb.get('last_run_at')} "
             f"lastRunStatus={hb.get('last_status')} lastDurationMs={hb.get('last_duration_ms')} "
             f"consecutiveSkipped={skipped} consecutiveErrors={errors}")
    if interval and skipped * interval > 86400:
        span = skipped * interval
        start = (ts_of(hb.get("last_run_at")) or ctx["now"]) - (skipped - 1) * interval
        newest = max((r.get("start") or r.get("end") or 0 for r in ctx["all_runs"]), default=0)
        ok_missing, peer_ev = peer_heartbeats(ctx)
        ev = [state,
              f"{skipped} consecutive skipped wakes x every {rs.fmt_age(interval)} = {rs.fmt_span(span)}; first skip "
              f"~{rs.ms_iso(start * 1000)} (lastRunAt - (n-1) x interval)",
              f"lastRunError (verbatim from OpenClaw): {err}",
              f"{ws}/HEARTBEAT.md: {heartbeat_file(ws)}"] + peer_ev
        ev.append(f"newest agent_run seen (audit + snapshots): {rs.ms_iso(newest) if newest else 'none'}")
        contrast = (f"{', '.join(ok_missing)} report lastRunStatus=ok with HEARTBEAT.md also missing, so"
                    if ok_missing else "Not compared against other roles (see evidence), and")
        event = fleet_event_near(start)
        out.append(F("heartbeat_gap", sev,
                     f"Heartbeat wakes fire but every turn is skipped: {skipped} in a row ({rs.fmt_span(span)}); "
                     f"cause not established{idle}", ev,
                     f"OpenClaw runs {hb.get('name')} on schedule but has discarded every agent turn for "
                     f"{rs.fmt_span(span)}, so the role has not been woken for real work in that time. The missing "
                     f"HEARTBEAT.md is correlated with the skip, not an established cause: {contrast} creating the file "
                     "may not fix it. "
                     + ("With a RID open, nobody is driving the job." if live_runs else
                        "Each skipped wake costs nothing while idle, but the wake chain has been dead that whole time "
                        "and the next dispatch will not be polled."),
                     "Compare the span against known fleet events: the counter's estimated start "
                     f"(~{rs.ms_iso(start * 1000)[:10]}) "
                     + (f"lines up with the {event}, and a counter that started at a known change usually names the "
                        "cause - check what that change did to heartbeat handling. " if event else
                        "matches no recorded fleet event; check upgrades, gateway restarts and config changes around "
                        "that date, since a counter that started at a known change usually names the cause. ")
                     + "Then diff this role's heartbeat job and agent heartbeat config against a role reporting ok "
                     f"(`openclaw cron list --all --json`: compare {hb.get('name')} with "
                     f"{(ok_missing or ['an ok heartbeat job'])[0]}; then the agents' `heartbeat` blocks in "
                     "openclaw.json), do not assume creating HEARTBEAT.md fixes it, and confirm consecutiveSkipped "
                     "returns to 0 after any fix"
                     + ("; meanwhile escalate the open RID to the operator, since nothing will poll it." if live_runs
                        else "."),
                     hb.get("last_run_at")))
    if errors >= 3:
        out.append(F("heartbeat_failing", sev, f"Heartbeat job failing: {errors} consecutive errors{idle}",
                     [f"lastRunError (verbatim from OpenClaw): {err}", state],
                     "Distinct from skipping: the wake is attempted and errors, so the scheduler leg itself is broken "
                     "(past causes: a missing PATH entry in the systemd/cron environment, an agent absent from the "
                     "gateway's wake map)."
                     + (" With a RID open, nobody is driving the job." if live_runs else ""),
                     "Fix what the verbatim error names, then confirm consecutiveErrors returns to 0; a single ok run "
                     "is not proof until the counter resets"
                     + ("; meanwhile escalate the open RID to the operator." if live_runs else "."),
                     hb.get("last_run_at")))
    return out


def heartbeat_from_audit(ctx, live_runs):
    """Weaker fallback when cron state is unavailable: infer missing wakes from gaps between agent_runs."""
    hb_s = ctx["ident"].get("heartbeat_seconds")
    if not hb_s:
        return []
    now, since, live = ctx["now"], ctx["since"], ctx["live"]
    hb = (live.get("crons") or {}).get("heartbeat") or {}
    starts = [r["start"] / 1000 for r in ctx["all_runs"] if r.get("start")]
    audit_oldest = min((e["occurredAt"] / 1000 for e in ctx["events"]), default=now)
    snap_ts = [ts_of(r["ts"]) for r in ctx["snaps"]]
    gaps, prev = [], None
    for t in starts + [now]:
        lo = max(prev if prev is not None else (since or t), since or 0)
        if t - lo > 3 * hb_s and (lo >= audit_oldest or any(lo + 3 * hb_s < s < t for s in snap_ts) or t == now):
            gaps.append((lo, t))
        prev = t
    if not gaps:
        return []
    lo, hi = max(gaps, key=lambda g: g[1] - g[0])
    ev = [f"no agent_run between {rs.ms_iso(lo * 1000)} and {rs.ms_iso(hi * 1000)} ({rs.fmt_age(hi - lo)}; "
          f"heartbeat every {ctx['ident']['heartbeat_every']})"]
    if hb:
        ev.append(f"openclaw cron {hb.get('name')}: enabled={hb.get('enabled')} lastRunStatus={hb.get('last_status')} "
                  f"consecutiveSkipped={hb.get('consecutive_skipped')} consecutiveErrors={hb.get('consecutive_errors')}"
                  + (f" lastError={json.dumps(hb['last_error'])}" if hb.get("last_error") else ""))
    skipped_empty = hb.get("last_status") == "skipped" and "empty-heartbeat-file" in str(hb.get("last_error"))
    if skipped_empty:
        ok_missing, peer_ev = peer_heartbeats(ctx)
        ev += [f"{ctx['ident']['workspace']}/HEARTBEAT.md: {heartbeat_file(ctx['ident']['workspace'])}"] + peer_ev
        contrast = (f"{', '.join(ok_missing)} report lastRunStatus=ok with HEARTBEAT.md also missing, so"
                    if ok_missing else "Not compared against other roles (see evidence), and")
        return [F("heartbeat_gap", "critical" if live_runs else "info",
                  "Heartbeat wakes fire but the turn is skipped; cause not established"
                  + ("" if live_runs else " (role idle)"), ev,
                  f"OpenClaw runs {hb.get('name')} on schedule but skips the agent turn (its lastError is quoted above). "
                  f"The missing HEARTBEAT.md is correlated with the skip, not an established cause: {contrast} "
                  "creating the file may not fix it. "
                  + ("With a RID open, nothing is waking the role to poll it." if live_runs else
                     "Harmless while idle, but the wake chain stays untested until the next dispatch."),
                  "Investigate before changing anything: diff this role's heartbeat job and agent heartbeat config "
                  f"against a role reporting ok (`openclaw cron list --all --json`: compare {hb.get('name')} with "
                  f"{(ok_missing or ['an ok heartbeat job'])[0]}; then the agents' `heartbeat` blocks in openclaw.json), "
                  "and do not assume creating HEARTBEAT.md fixes it"
                  + ("; meanwhile escalate the open RID to the operator, since nothing will poll it." if live_runs else "."),
                  rs.ms_iso(hi * 1000))]
    sev = "critical" if live_runs else "warn"
    return [F("heartbeat_gap", sev, f"No agent_run for {rs.fmt_age(hi - lo)} (> 3x heartbeat)", ev,
              "The wake chain is broken - this fleet has silently lost wake delivery before, leaving open RIDs unpolled.",
              "Check `openclaw cron list` for the heartbeat job (enabled, lastError) and the role's HEARTBEAT.md; "
              "add a runbook check that the last heartbeat is younger than 2x the interval.", rs.ms_iso(hi * 1000))]


def heartbeat_file(workspace):
    if not workspace:
        return "no workspace"
    p = Path(workspace) / "HEARTBEAT.md"
    return f"present, {p.stat().st_size} bytes" if p.is_file() else "absent"


def peer_heartbeats(ctx):
    """Other agents' heartbeat jobs: (names reporting ok without a HEARTBEAT.md, evidence lines)."""
    try:
        jobs = rs.openclaw_json(["cron", "list", "--all", "--json"], ctx["timeout"]).get("jobs", [])
        ws = {r["lc"]: r["workspace"] for r in rs.load_roles()}
    except Exception as e:  # noqa: BLE001
        return [], [f"could not compare with other roles' heartbeat jobs: {type(e).__name__}: {e}"]
    peers = [(j.get("name"), (j.get("state") or {}).get("lastRunStatus"), heartbeat_file(ws.get(str(j.get("agentId")).lower())))
             for j in jobs if (j.get("payload") or {}).get("kind") == "heartbeat"
             and str(j.get("agentId") or "").lower() != ctx["ident"]["lc"]]
    ok_missing = [n for n, st, f in peers if st == "ok" and f == "absent"]
    return ok_missing, ["other heartbeat jobs on this box (lastRunStatus, HEARTBEAT.md): "
                        + ("; ".join(f"{n} {st} ({f})" for n, st, f in peers) or "none")]


# ---------------------------------------------------------------- report
def narrative(ctx):
    m, live, ident = ctx["metrics"], ctx["live"], ctx["ident"]
    act = live.get("activity") or {}
    s = []
    if m["agent_runs"]:
        tools = ", ".join(f"{k} ({v})" for k, v in list(m["tool_mix"].items())[:4]) or "no tools"
        s.append(f"{ident['id']} ran {m['agent_runs']} agent turns in the window (~{m['runs_per_day']}/day; median "
                 f"{m['run_duration_median_s']}s, longest {m['run_duration_max_s']}s), mostly using {tools}.")
    else:
        s.append(f"{ident['id']} ran no agent turns in the window.")
    if all(all(rs.HEARTBEAT_TOOL_RE.match(t) for t in (r.get("tools") or {})) for r in ctx["win_runs"]) and ctx["win_runs"]:
        s.append("Every turn was a heartbeat-only wake with no real work.")
    s.append(f"Right now it is {act.get('state', 'unknown')} for {rs.fmt_age(act.get('for_seconds'))} "
             f"(since {act.get('since', '?')}).")
    live_runs = [r["rid"] for r in ctx["run_dirs"] if not r["archived"]]
    top_state = next(iter(m["parser_state_seconds"].items()), None)
    s.append(f"It touched {m['rids_seen']} RID(s) ({m['rids_archived']} archived, {len(live_runs)} open"
             + (f": {', '.join(live_runs[:4])}" if live_runs else "") + ")"
             + (f"; remote time was mostly '{top_state[0]}' ({rs.fmt_age(top_state[1])})." if top_state else "."))
    tg = live.get("target") or []
    if tg:
        s.append("Remote targets: " + ", ".join(f"{t['session']} {'OK' if t['ok'] else t['reason']}" for t in tg) + ".")
    if m["send_keys_status"] or m["watchdog_reasons"]:
        s.append(f"Observer logs in the window: send-keys [{rs.fmt_counts(m['send_keys_status'])}], "
                 f"watchdog [{rs.fmt_counts(m['watchdog_reasons'])}].")
    return " ".join(s[:6])


def build_report(ctx, findings):
    ident, m, since, now = ctx["ident"], ctx["metrics"], ctx["since"], ctx["now"]
    L = [f"# {ident['id']} monitoring analysis", "", "## Window", "",
         f"- Window: {ctx['since_label']} ({rs.ms_iso(since * 1000) if since else 'all history'} -> {rs.ms_iso(now * 1000)})",
         f"- Snapshots analysed: {m['snapshots']}" + (f" ({m['snapshot_range'][0]} .. {m['snapshot_range'][1]})" if m["snapshot_range"] else
                                                      " - first analysis: no recorded snapshots yet, using live data only"),
         f"- Live audit events: {m['audit_events_live']}" + (f" (oldest {m['audit_oldest']})" if m["audit_oldest"] else "")
         + f"; run dirs considered: {len(ctx['run_dirs'])}",
         "", "## What the role has been doing", "", narrative(ctx), "", "## Findings", ""]
    if not findings:
        L.append("No findings: nothing in the window matched any detector.")
    else:
        L += ["| severity | id | title |", "|---|---|---|"]
        L += [f"| {f['severity']} | {f['id']} | {f['title'].replace('|', '/')} |" for f in findings]
        for i, f in enumerate(findings, 1):
            L += ["", f"### {i}. [{f['severity']}] {f['id']}: {f['title']}", "", "**Evidence**", ""]
            L += [f"- `{e}`" for e in f["evidence"]]
            L += ["", f"**Why it matters**: {f['why']}", "", f"**Suggested change**: {f['suggestion']}"]
    L += ["", "## Metrics", "", "| metric | value |", "|---|---|"]
    for k, v in m.items():
        if k not in ("snapshot_range",):
            L.append(f"| {k} | {json.dumps(v, default=str) if isinstance(v, (dict, list)) else v} |")
    L += ["", "## Suggested next steps", ""]
    steps, seen = [], set()
    for f in findings:
        if f["severity"] != "info" or len(steps) < 3:
            if f["id"] not in seen:
                seen.add(f["id"]); steps.append(f["suggestion"])
    if not ctx["snaps"]:
        steps.append(f"Record snapshots on a schedule: `role_snapshot.py --role {ident['id']} --record` every 15 min.")
    L += [f"- {s}" for s in steps[:5]] or ["- Nothing to change; keep recording snapshots."]
    return "\n".join(L) + "\n"


def append_learnings(ident, findings, label):
    d = Path(ident["workspace"]) / ".learnings"
    d.mkdir(parents=True, exist_ok=True)
    lines = [f"\n## {dt.datetime.now():%Y-%m-%d %H:%M} - monitoring analysis (window {label})\n"]
    lines += [f"- [{f['severity']}] {f['id']}: {f['title']} -> {f['suggestion']}\n" for f in findings] or ["- no findings\n"]
    with open(d / "LEARNINGS.md", "a", encoding="utf-8") as fh:
        fh.write("".join(lines))
    return d / "LEARNINGS.md"


def main():
    ap = argparse.ArgumentParser(description="Analyse a tech role's monitoring log and suggest improvements.")
    ap.add_argument("--role", required=True, help="role id, any letter case")
    ap.add_argument("--since", default="7d", help="window: e.g. 24h, 7d, 2w or all (default 7d)")
    ap.add_argument("--log-dir", default=str(rs.DEFAULT_LOG_DIR), help=f"default {rs.DEFAULT_LOG_DIR}")
    ap.add_argument("--out", help="report path (default <log-dir>/<role>/reports/analysis-<ts>.md)")
    ap.add_argument("--json", action="store_true", help="print structured findings + metrics as JSON")
    ap.add_argument("--learnings", action="store_true", help="append findings to workspaces/<Role>/.learnings/LEARNINGS.md")
    ap.add_argument("--timeout", type=int, default=25, help="seconds per external command (default 25)")
    args = ap.parse_args()
    try:
        span = parse_since(args.since)
    except argparse.ArgumentTypeError as e:
        ap.error(str(e))
    role = rs.resolve_role(args.role)
    now = time.time()
    since = now - span if span else None
    role_dir = Path(args.log_dir) / role["id"]
    live = rs.collect(role, args.timeout)
    ident = live.get("role") or {**role, "conf": {}, "invited": [], "heartbeat_seconds": rs.parse_duration(role.get("heartbeat_every"))}
    try:
        events = rs.fetch_audit(role["lc"], 500, args.timeout, pages=10, stop_before_ms=(since or 0) * 1000)
    except Exception as e:  # noqa: BLE001
        rs.log(f"audit: {e}")
        events = []
    snaps = load_snapshots(role_dir, since)
    ctx = {"ident": ident, "live": live, "now": now, "since": since, "since_label": args.since, "role_dir": role_dir,
           "timeout": args.timeout,
           "events": events, "snaps": snaps, "run_dirs": load_run_dirs(ident["workspace"], since, now),
           "transcripts": load_transcripts(role_dir, since)}
    ctx["all_runs"], ctx["win_runs"] = merge_runs(events, snaps, since)
    _, sk = rs.send_keys_for_role(ident)
    ctx["send_keys"] = [x for x in sk if since is None or ts_of(x["ts"]) >= since]
    rids = rs.role_rids(ident["workspace"])
    ctx["watchdog"] = [x for x in rs.watchdog_for_role(ident, rids) if since is None or ts_of(x["ts"]) >= since]
    ctx["metrics"] = compute_metrics(ctx)
    findings = detect(ctx)
    if args.json:
        print(json.dumps({"role": ident["id"], "window": args.since, "generated_at": rs.iso_at(),
                          "metrics": ctx["metrics"], "findings": findings, "errors": live.get("errors")},
                         indent=2, default=str))
    else:
        out = Path(args.out) if args.out else role_dir / "reports" / f"analysis-{dt.datetime.now():%Y%m%dT%H%M%S}.md"
        out.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        out.write_text(build_report(ctx, findings), encoding="utf-8")
        sev = Counter(f["severity"] for f in findings)
        print(f"report: {out}")
        print(f"{ident['id']} window={args.since} snapshots={len(snaps)} findings: "
              f"{sev['critical']} critical, {sev['warn']} warn, {sev['info']} info")
        for f in findings[:8]:
            print(f"  [{f['severity']}] {f['id']}: {f['title']}")
    if args.learnings:
        rs.log(f"learnings appended -> {append_learnings(ident, findings, args.since)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
