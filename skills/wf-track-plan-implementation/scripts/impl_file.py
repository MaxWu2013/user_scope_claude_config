#!/usr/bin/env python3
"""Read and update SharedPlan implementation files.

Each subcommand prints one JSON object on stdout. On failure it prints
{"error": ...} and exits non-zero. Python 3 standard library only.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import traceback
import urllib.parse
from pathlib import Path
from typing import Any

FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---[ \t]*(?:\r?\n|$)", re.S)
H2_RE = re.compile(r"^##[ \t]+(.+?)[ \t]*$")
ORIGIN_RE = re.compile(r"github\.com[:/]([^/]+)/([^/]+)$", re.I)
SECTIONS = (
    "Handover", "Approach", "Roadmap", "Approval",
    "Decisions and deviations", "Open questions", "Progress log", "Final summary",
)
HANDOVER_FIELDS = (
    "Status", "Branch @ last commit", "Uncommitted work", "Done", "Now",
    "Next action", "Verify before continuing", "Blockers", "Watch out",
)
ROADMAP_KEYS = ("n", "step", "files", "depends_on", "done_when", "status", "commit")
FILE_STATUSES = (
    "drafting", "awaiting-approval", "in-progress", "blocked", "done", "abandoned",
)
STEP_STATUSES = ("todo", "doing", "done", "blocked", "skipped")
BARE_FM = frozenset({"type", "feature", "status", "roadmap_revision", "created", "tags"})
FM_ORDER = (
    "type", "plan", "feature", "repo", "repo_path", "branch", "base", "ref", "status",
    "roadmap_revision", "current_step", "created", "updated", "updated_by", "tags",
)
TEMPLATE = Path(__file__).resolve().parent.parent / "assets" / "impl-template.md"
EMPTY = frozenset({"", "—", "-"})
HAND_FLAGS = {
    "done": "Done", "now": "Now", "next": "Next action",
    "verify": "Verify before continuing", "blockers": "Blockers", "watch": "Watch out",
}


class AppError(Exception):
    """User-facing failure; JSON {"error": ...} on stdout."""


def emit(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def vault_root() -> Path:
    env = os.environ.get("OBSIDIAN_VAULT")
    if env:
        return Path(env).expanduser().resolve()
    return (Path.home() / "workplace" / "project" / "Obsidian_doc").resolve()


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    match = FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    meta: dict[str, str] = {}
    for line in match.group(1).splitlines():
        if ":" not in line:
            continue
        key, raw = line.split(":", 1)
        value = raw.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {'"', "'"}:
            value = value[1:-1]
        meta[key.strip()] = value
    return meta, text[match.end() :]


def now_local() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M")


def require_safe_ref(ref: str | None) -> None:
    if ref is not None and ref.startswith("-"):
        raise AppError("--ref must not start with '-'")


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return (proc.stdout or "").rstrip("\n") if proc.returncode == 0 else ""


def branch_at_commit(repo: Path, ref: str = "") -> str:
    if ref:
        sha = git(repo, "rev-parse", "--short", ref)
        return f"{ref} @ {sha}" if sha else f"{ref} @ ?"
    branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    sha = git(repo, "rev-parse", "--short", "HEAD")
    if branch and sha:
        return f"{branch} @ {sha}"
    return ""


def plan_heading_title(body: str) -> str:
    lines = body.splitlines()
    index = next((i for i, ln in enumerate(lines) if ln.startswith("# ")), None)
    if index is None:
        return ""
    h1 = lines[index][2:].strip()
    if h1 != "Task Submission":
        return h1
    i = index + 1
    while i < len(lines):
        stripped = lines[i].strip()
        i += 1
        if not stripped:
            continue
        if stripped.startswith("<!--"):
            while not stripped.endswith("-->") and i < len(lines):
                stripped = lines[i].strip()
                i += 1
            continue
        return stripped
    return h1


def porcelain_summary(text: str) -> str:
    staged, modified, untracked = [], [], []
    for line in text.splitlines():
        if not line:
            continue
        path = line[3:] if len(line) >= 3 else line[2:].lstrip()
        if " -> " in path:
            path = path.split(" -> ", 1)[-1]
        if line.startswith("??"):
            untracked.append(path)
            continue
        x, y = (line + "  ")[:2]
        if x not in (" ", "?"):
            staged.append(path)
        if y in ("M", "D"):
            modified.append(path)
    parts = []
    if staged:
        parts.append("staged: " + ", ".join(staged))
    if modified:
        parts.append("modified: " + ", ".join(modified))
    if untracked:
        parts.append("untracked: " + ", ".join(untracked))
    return "; ".join(parts) if parts else "none"


def resolve_user(vault: Path, raw: str) -> Path:
    path = Path(raw).expanduser()
    return (path if path.is_absolute() else vault / path).resolve()


def assert_impl(vault: Path, path: Path) -> Path:
    path, root = path.resolve(), (vault / "SharedPlan" / "ImplementPlan").resolve()
    if path == root or not is_within(path, root):
        raise AppError(f"refusing to write outside SharedPlan/ImplementPlan: {path}")
    return path


def existing(path: Path, *suffixes: str) -> Path:
    if path.is_file():
        return path
    for suffix in suffixes:
        cand = Path(str(path) + suffix)
        if cand.is_file():
            return cand
    return path


def resolve_plan(vault: Path, raw: str) -> Path:
    plan = existing(resolve_user(vault, raw), ".md")
    if not plan.is_file():
        raise AppError(f"plan not found: {plan}")
    dev = (vault / "SharedPlan" / "DevelopmentPlan").resolve()
    if not is_within(plan, dev) or len(plan.resolve().relative_to(dev).parts) != 2:
        raise AppError(f"plan is not under SharedPlan/DevelopmentPlan/<feature>/: {plan}")
    return plan.resolve()


def impl_for_plan(vault: Path, plan: Path) -> Path:
    return assert_impl(
        vault, vault / "SharedPlan" / "ImplementPlan" / plan.parent.name / f"{plan.stem}.impl.md"
    )


def resolve_impl(vault: Path, raw: str, must_exist: bool = True) -> Path:
    path = assert_impl(vault, existing(resolve_user(vault, raw), ".impl.md", ".md"))
    if must_exist and not path.is_file():
        raise AppError(f"impl not found: {path}")
    return path


def dump_fm(meta: dict[str, str]) -> str:
    items = [(k, meta[k]) for k in FM_ORDER if k in meta]
    items += [(k, v) for k, v in meta.items() if k not in FM_ORDER]
    lines = ["---"]
    for key, value in items:
        lines.append(f"{key}: {value}" if key in BARE_FM else f"{key}: {json.dumps(value)}")
    return "\n".join(lines) + "\n---\n"


def write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def save_impl(path: Path, meta: dict[str, str], body: str, who: str) -> None:
    meta = dict(meta)
    meta["updated"], meta["updated_by"] = now_local(), who
    if body and not body.endswith("\n"):
        body += "\n"
    write_text(path, dump_fm(meta) + "\n" + body.lstrip("\n"))


def split_row(line: str) -> list[str] | None:
    raw = line.rstrip("\r\n").strip()
    if not raw.startswith("|"):
        return None
    inner = raw[1:-1] if raw.endswith("|") else raw[1:]
    cells, buf, i = [], [], 0
    while i < len(inner):
        if inner[i] == "\\" and i + 1 < len(inner) and inner[i + 1] == "|":
            buf.append("|"); i += 2; continue
        if inner[i] == "|":
            cells.append("".join(buf).strip()); buf = []; i += 1; continue
        buf.append(inner[i]); i += 1
    cells.append("".join(buf).strip())
    if cells and all(re.fullmatch(r":?-+:?", (c.replace(" ", "") or "-")) for c in cells):
        return None
    return cells


def format_row(cells: list[str]) -> str:
    esc = [c.replace("\r\n", "\n").replace("\n", "; ").replace("|", "\\|") for c in cells]
    return "| " + " | ".join(esc) + " |\n"


def span(body: str, name: str) -> tuple[list[str], int, int]:
    lines = body.splitlines(keepends=True)
    heading = None
    for i, ln in enumerate(lines):
        m = H2_RE.match(ln.rstrip("\r\n"))
        if m and m.group(1).strip() == name:
            heading = i
            break
    if heading is None:
        raise AppError(f"missing section: {name}")
    end = len(lines)
    for j in range(heading + 1, len(lines)):
        if H2_RE.match(lines[j].rstrip("\r\n")):
            end = j
            break
    return lines, heading, end


def section(body: str, name: str) -> str:
    try:
        lines, heading, end = span(body, name)
    except AppError:
        return ""
    return "".join(lines[heading + 1 : end])


def replace_section(body: str, name: str, content: str) -> str:
    lines, heading, end = span(body, name)
    if not content.endswith("\n"):
        content += "\n"
    if end < len(lines) and not content.endswith("\n\n"):
        content += "\n"
    return "".join(lines[: heading + 1]) + content + "".join(lines[end:])


def parse_handover(body: str) -> dict[str, str]:
    out = {field: "" for field in HANDOVER_FIELDS}
    for line in section(body, "Handover").splitlines():
        cells = split_row(line)
        if cells and len(cells) >= 2 and cells[0] != "Field":
            out[cells[0]] = cells[1]
    return out


def write_handover(body: str, values: dict[str, str]) -> str:
    rows = ["\n", "| Field | Value |\n", "|---|---|\n"]
    rows += [format_row([f, values.get(f, "—") or "—"]) for f in HANDOVER_FIELDS]
    return replace_section(body, "Handover", "".join(rows))


def parse_roadmap(body: str) -> list[dict[str, str]]:
    rows = []
    for line in section(body, "Roadmap").splitlines():
        cells = split_row(line)
        if not cells or cells[0] in {"#", ""}:
            continue
        cells = (cells + [""] * 7)[:7]
        rows.append(dict(zip(ROADMAP_KEYS, cells)))
    return rows


def set_roadmap_row(body: str, n: str, updates: dict[str, str]) -> tuple[str, dict[str, str]]:
    lines = section(body, "Roadmap").splitlines(keepends=True)
    found = None
    for i, line in enumerate(lines):
        cells = split_row(line)
        if not cells or cells[0] in {"#", ""}:
            continue
        cells = (cells + [""] * 7)[:7]
        if cells[0] != n:
            continue
        found = dict(zip(ROADMAP_KEYS, cells))
        found.update(updates)
        lines[i] = format_row([found[k] for k in ROADMAP_KEYS])
        break
    if found is None:
        raise AppError(f"roadmap row {n} does not exist")
    return replace_section(body, "Roadmap", "".join(lines)), found


def parse_questions(body: str) -> list[dict[str, Any]]:
    out = []
    for line in section(body, "Open questions").splitlines():
        stripped = line.strip()
        if not stripped.startswith("- "):
            continue
        id_m = re.search(r"\*\*(Q-\S+)\*\*", stripped)
        ident = id_m.group(1) if id_m else stripped[2:].split()[0]
        status_m = re.search(r"status:\s*(\S+)", stripped, re.I)
        status = status_m.group(1) if status_m else "open"
        if status.lower() == "answered":
            continue
        text = stripped[id_m.end():].strip() if id_m else stripped[2:]
        text = re.split(r" · blocking:", text, maxsplit=1)[0].strip()
        blocking = bool(re.search(r"blocking:\s*(yes|true)", stripped, re.I))
        out.append({"id": ident, "text": text, "blocking": blocking, "status": status})
    return out


def parse_log(body: str) -> list[str]:
    return [ln.rstrip() for ln in section(body, "Progress log").splitlines() if ln.strip().startswith("- ")]


def log_line(when: str, who: str, event: str, commit: str | None, result: str | None, note: str | None) -> str:
    return "- " + " · ".join([when, who, event, commit or "—", result or "—", note or "—"])


def append_log(body: str, line: str) -> str:
    lines = section(body, "Progress log").splitlines(keepends=True)
    while lines and lines[-1].strip() == "":
        lines.pop()
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(line if line.endswith("\n") else line + "\n")
    lines.append("\n")
    return replace_section(body, "Progress log", "".join(lines))


def cmd_path(vault: Path, plan_arg: str) -> dict[str, Any]:
    plan = resolve_plan(vault, plan_arg)
    impl = impl_for_plan(vault, plan)
    rel = impl.resolve().relative_to(vault.resolve()).as_posix()
    return {"plan": str(plan), "impl": str(impl), "vault_relative_path": rel, "exists": impl.is_file()}


def cmd_init(vault, plan_arg, repo_arg, base, title, force, who, ref=None) -> dict[str, Any]:
    require_safe_ref(ref)
    plan = resolve_plan(vault, plan_arg)
    impl = impl_for_plan(vault, plan)
    if impl.exists() and not force:
        raise AppError(f"target exists: {impl}")
    if not TEMPLATE.is_file():
        raise AppError(f"template not found: {TEMPLATE}")
    meta, body = parse_frontmatter(plan.read_text(encoding="utf-8"))
    title_text = title or meta.get("title") or plan_heading_title(body) or plan.stem
    repo_name = repo_path = branch = ""
    if repo_arg:
        repo = Path(repo_arg).expanduser().resolve()
        repo_path = str(repo)
        url = git(repo, "remote", "get-url", "origin").rstrip("/")
        if url.endswith(".git"):
            url = url[:-4]
        m = ORIGIN_RE.search(url)
        repo_name = f"{m.group(1)}/{m.group(2)}" if m else ""
        branch = git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    text = TEMPLATE.read_text(encoding="utf-8")
    for key, value in {
        "PLAN_LINK": f"[[{plan.stem}]]", "FEATURE": plan.parent.name, "TITLE": title_text,
        "REPO": repo_name, "REPO_PATH": repo_path, "BRANCH": branch, "BASE": base or "",
        "CREATED": datetime.date.today().isoformat(), "UPDATED": now_local(), "UPDATED_BY": who,
    }.items():
        text = text.replace("{{" + key + "}}", value)
    if ref:
        out_meta, out_body = parse_frontmatter(text)
        out_meta["ref"] = ref
        text = dump_fm(out_meta) + "\n" + out_body.lstrip("\n")
    write_text(impl, text)
    rel = impl.resolve().relative_to(vault.resolve()).as_posix()
    file_param = rel[:-3] if rel.endswith(".md") else rel
    uri = "obsidian://open?vault=" + urllib.parse.quote(vault.name, safe="") + "&file=" + urllib.parse.quote(file_param, safe="")
    return {"impl": str(impl), "vault_relative_path": rel, "obsidian_uri": uri, "written": True}


def cmd_show(vault: Path, impl_arg: str) -> dict[str, Any]:
    impl = resolve_impl(vault, impl_arg)
    meta, body = parse_frontmatter(impl.read_text(encoding="utf-8"))
    return {
        "impl": str(impl), "frontmatter": meta, "handover": parse_handover(body),
        "roadmap": parse_roadmap(body), "open_questions": parse_questions(body),
        "last_log": parse_log(body)[-5:],
    }


def cmd_step(vault, impl_arg, n, status, commit, result, note, who) -> dict[str, Any]:
    impl = resolve_impl(vault, impl_arg)
    meta, body = parse_frontmatter(impl.read_text(encoding="utf-8"))
    n = str(n).strip()
    updates = {"status": status}
    if commit:
        updates["commit"] = commit
    body, row = set_roadmap_row(body, n, updates)
    current = meta.get("current_step", "")
    if status in {"doing", "blocked"}:
        meta["current_step"] = n
    elif status in {"done", "skipped"} and current == n:
        meta["current_step"] = ""
    save_impl(impl, meta, append_log(body, log_line(now_local(), who, f"step {n} {status}", commit, result, note)), who)
    return row


def cmd_status(vault, impl_arg, status, note, who) -> dict[str, Any]:
    impl = resolve_impl(vault, impl_arg)
    meta, body = parse_frontmatter(impl.read_text(encoding="utf-8"))
    if status == "done":
        bad = [r["n"] for r in parse_roadmap(body) if r["status"] not in {"done", "skipped"}]
        if bad:
            raise AppError(f"cannot set status done; unfinished steps: {', '.join(bad)}")
    meta["status"] = status
    values = parse_handover(body)
    values["Status"] = status
    body = append_log(write_handover(body, values), log_line(now_local(), who, f"status {status}", None, None, note))
    save_impl(impl, meta, body, who)
    return {"impl": str(impl), "status": status}


def cmd_log(vault, impl_arg, note, commit, result, event, who) -> dict[str, Any]:
    impl = resolve_impl(vault, impl_arg)
    meta, body = parse_frontmatter(impl.read_text(encoding="utf-8"))
    line = log_line(now_local(), who, event, commit, result, note)
    save_impl(impl, meta, append_log(body, line), who)
    return {"impl": str(impl), "line": line[2:]}


def cmd_handover(vault, impl_arg, repo_arg, flags, who, ref=None) -> dict[str, Any]:
    require_safe_ref(ref)
    impl = resolve_impl(vault, impl_arg)
    meta, body = parse_frontmatter(impl.read_text(encoding="utf-8"))
    if ref:
        meta["ref"] = ref
    values = parse_handover(body)
    values["Status"] = meta.get("status", values.get("Status", ""))
    raw = repo_arg or meta.get("repo_path") or ""
    repo = Path(raw).expanduser().resolve() if raw else None
    if repo is not None and repo.exists():
        line = branch_at_commit(repo, (meta.get("ref") or "").strip())
        if line:
            values["Branch @ last commit"] = line
        values["Uncommitted work"] = porcelain_summary(git(repo, "status", "--porcelain=v1"))
    for key, field in HAND_FLAGS.items():
        if flags.get(key) is not None:
            values[field] = flags[key] or ""
    if flags.get("done") is None:
        done_ns = [r["n"] for r in parse_roadmap(body) if r["status"] == "done"]
        values["Done"] = ("steps " + ", ".join(done_ns)) if done_ns else "none"
    body = append_log(write_handover(body, values), log_line(now_local(), who, "handover", None, None, None))
    save_impl(impl, meta, body, who)
    return values


def cmd_check(vault: Path, impl_arg: str) -> dict[str, Any]:
    impl = resolve_impl(vault, impl_arg)
    meta, body = parse_frontmatter(impl.read_text(encoding="utf-8"))
    problems: list[str] = []
    names = [m.group(1).strip() for ln in body.splitlines() if (m := H2_RE.match(ln))]
    if names != list(SECTIONS):
        problems.append("sections must be present in order: " + ", ".join(SECTIONS))
    status = meta.get("status", "")
    if status not in FILE_STATUSES:
        problems.append(f"invalid status: {status}")
    rows = parse_roadmap(body)
    for row in rows:
        if not row["step"]:
            problems.append(f"roadmap row {row['n']} has empty Step")
        if not row["done_when"]:
            problems.append(f"roadmap row {row['n']} has empty Done when")
        if row["status"] not in STEP_STATUSES:
            problems.append(f"roadmap row {row['n']} has invalid Status: {row['status']}")
    if status != "drafting" and not rows:
        problems.append("roadmap has no rows")
    if status == "done":
        if any(r["status"] not in {"done", "skipped"} for r in rows):
            problems.append("status done requires all steps done/skipped")
        if not section(body, "Final summary").strip():
            problems.append("status done requires a non-empty Final summary")
    nxt = (parse_handover(body).get("Next action") or "").strip()
    if status in {"in-progress", "blocked"} and nxt in EMPTY:
        problems.append("Handover Next action is empty")
    if status == "in-progress":
        rest = re.sub(r"[-\s]", "", section(body, "Approval").replace("Roadmap approved: —", ""))
        if not rest:
            problems.append("Approval is still Roadmap approved: —")
    current = (meta.get("current_step") or "").strip()
    if current and current not in {r["n"] for r in rows}:
        problems.append(f"current_step {current} is not an existing roadmap row")
    return {"problems": problems} if problems else {"ok": True}


class JsonParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        emit({"error": message})
        raise SystemExit(1)


def build_parser() -> JsonParser:
    parser = JsonParser(prog="impl_file.py", description="Read and update SharedPlan implementation files.")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help: str, writing: bool = False) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help)
        if writing:
            p.add_argument("--by", default="agent")
        return p

    add("path", "resolve plan and impl paths").add_argument("plan")
    p = add("init", "create impl file from template", True)
    p.add_argument("plan"); p.add_argument("--repo", default=None)
    p.add_argument("--base", default=None); p.add_argument("--title", default=None)
    p.add_argument("--ref", default=None, help="git ref for Branch @ last commit (PR head)")
    p.add_argument("--force", action="store_true")
    add("show", "show impl file state").add_argument("impl")
    p = add("step", "update a roadmap step", True)
    p.add_argument("impl"); p.add_argument("n")
    p.add_argument("--status", required=True, choices=STEP_STATUSES)
    p.add_argument("--commit", default=None); p.add_argument("--result", default=None)
    p.add_argument("--note", default=None)
    p = add("status", "set file status", True)
    p.add_argument("impl"); p.add_argument("status", choices=FILE_STATUSES)
    p.add_argument("--note", default=None)
    p = add("log", "append a progress log line", True)
    p.add_argument("impl"); p.add_argument("--note", required=True)
    p.add_argument("--commit", default=None); p.add_argument("--result", default=None)
    p.add_argument("--event", default="note")
    p = add("handover", "refresh handover table", True)
    p.add_argument("impl"); p.add_argument("--repo", default=None)
    p.add_argument("--ref", default=None, help="git ref for Branch @ last commit (PR head)")
    for flag in HAND_FLAGS:
        p.add_argument(f"--{flag}", default=None)
    add("check", "validate impl file").add_argument("impl")
    return parser


def dispatch(args: argparse.Namespace) -> dict[str, Any]:
    vault, who = vault_root(), getattr(args, "by", "agent")
    if args.command == "path":
        return cmd_path(vault, args.plan)
    if args.command == "init":
        return cmd_init(vault, args.plan, args.repo, args.base, args.title, args.force, who, args.ref)
    if args.command == "show":
        return cmd_show(vault, args.impl)
    if args.command == "step":
        return cmd_step(vault, args.impl, args.n, args.status, args.commit, args.result, args.note, who)
    if args.command == "status":
        return cmd_status(vault, args.impl, args.status, args.note, who)
    if args.command == "log":
        return cmd_log(vault, args.impl, args.note, args.commit, args.result, args.event, who)
    if args.command == "handover":
        return cmd_handover(vault, args.impl, args.repo, {k: getattr(args, k) for k in HAND_FLAGS}, who, args.ref)
    if args.command == "check":
        return cmd_check(vault, args.impl)
    raise AppError(f"unknown command: {args.command}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
        result = dispatch(args)
        emit(result)
        if args.command == "check" and result.get("problems"):
            return 2
        return 0
    except AppError as exc:
        emit({"error": str(exc)})
        return 1
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return code if isinstance(code, int) else 1
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        emit({"error": f"{type(exc).__name__}: {exc}"})
        return 1


if __name__ == "__main__":
    sys.exit(main())
