#!/usr/bin/env python3
"""Lint/fix Markdown via markdownlint-cli2. JSON on stdout (stderr for stdin)."""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.dont_write_bytecode = True

CONFIG_NAMES = (
    ".markdownlint-cli2.jsonc", ".markdownlint-cli2.yaml",
    ".markdownlint-cli2.cjs", ".markdownlint-cli2.mjs",
    ".markdownlint.jsonc", ".markdownlint.json",
    ".markdownlint.yaml", ".markdownlint.yml",
    ".markdownlint.cjs", ".markdownlint.mjs",
)
# Nested ignores are applied after enumeration and not shown in output.
CLI2_CONFIG_NAMES = (
    ".markdownlint-cli2.jsonc",
    ".markdownlint-cli2.yaml",
    ".markdownlint-cli2.cjs",
    ".markdownlint-cli2.mjs",
)
INSTALL = ["npm install -g markdownlint-cli2", "brew install markdownlint-cli2"]
ISSUE_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+)(?::(?P<col>\d+))?(?:\s+error)?\s+"
    r"(?P<rule>MD\d{3}\S*)\s+(?P<msg>.*)$"
)
BANNER_RE = re.compile(r"markdownlint-cli2 v(\S+)")
FINDING_RE = re.compile(r"^Finding:\s+(.*)$", re.M)
RUN_KEYS = ("cwd", "command", "config", "files", "exit_code", "issues", "evidence")
NPX_SPEC = "markdownlint-cli2@0.24.2"
MAX_FIX_PASSES = 3
CHECK_MODIFIED_MESSAGE = "project config enables fix; check results are unreliable"


def default_config_path() -> Path:
    return Path(__file__).resolve().parent.parent / "assets" / "default.markdownlint-cli2.jsonc"


def find_project_root(path: Path) -> Path:
    start = (path if path.is_dir() else path.parent).resolve()
    for candidate in [start, *start.parents]:
        if (candidate / ".git").exists() or (candidate / "package.json").is_file():
            return candidate
    return start


def _walk_up(start: Path, root: Path):
    current, root = start.resolve(), root.resolve()
    while True:
        yield current
        if current == root:
            return
        parent = current.parent
        if parent == current:
            return
        current = parent


def find_config_kind(path: Path, root: Path) -> str:
    folder = path if path.is_dir() else path.parent
    for directory in _walk_up(folder, root):
        if any((directory / name).is_file() for name in CONFIG_NAMES):
            return "project"
    return "skill-default"


def resolve_tool(files: list[Path], root: Path, allow_npx: bool) -> list[str] | None:
    seen: set[Path] = set()
    for path in files:
        start = (path if path.is_dir() else path.parent).resolve()
        if start in seen:
            continue
        seen.add(start)
        for directory in _walk_up(start, root):
            candidate = directory / "node_modules" / ".bin" / "markdownlint-cli2"
            if candidate.is_file() and os.access(candidate, os.X_OK):
                return [str(candidate)]
    found = shutil.which("markdownlint-cli2")
    if found:
        return [found]
    npx = shutil.which("npx") if allow_npx else None
    return [npx, "--yes", NPX_SPEC] if npx else None


def rel_posix(path: Path, root: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(root.resolve()).as_posix()
    except ValueError:
        return resolved.as_posix()


def build_lint_command(
    tool: list[str], rel_files: list[str], config: str, extra: list[str] | None = None,
) -> list[str]:
    cmd = list(tool) + (list(extra) if extra else []) + ["--no-globs"]
    if config == "skill-default":
        cmd.extend(["--config", str(default_config_path())])
    cmd.extend(":" + Path(rel).as_posix() for rel in rel_files)
    return cmd


def parse_issues(stderr: str) -> list[dict[str, object]]:
    issues: list[dict[str, object]] = []
    for line in stderr.splitlines():
        match = ISSUE_RE.match(line)
        if not match:
            continue
        col = match.group("col")
        issues.append({
            "file": match.group("file"),
            "line": int(match.group("line")),
            "column": int(col) if col else None,
            "rule": match.group("rule"),
            "message": match.group("msg"),
        })
    return issues


def parse_version(stdout: str) -> str | None:
    match = BANNER_RE.search(stdout)
    return match.group(1) if match else None


def negated_finding_names(finding: str) -> set[str]:
    names: set[str] = set()
    for tok in finding.split():
        if tok.startswith("!") or tok.startswith("#"):
            names.add(tok[1:].lstrip(":"))
    return names


def has_nested_ignores(rel_file: str, cwd: Path) -> bool:
    """True if a nested markdownlint-cli2 config may hide ignores.

    Nested ignores are applied after enumeration and not shown in output,
    so Finding: cannot be trusted for files under such a config. Heuristic:
    a .markdownlint-cli2.{jsonc,yaml,cjs,mjs} in a folder below the run cwd
    and on the file's path (file folder up to, excluding, cwd) contains the
    text ``ignores``.
    """
    rel = Path(rel_file)
    file_path = rel if rel.is_absolute() else cwd / rel
    folder = file_path.resolve().parent
    cwd_resolved = cwd.resolve()
    try:
        folder.relative_to(cwd_resolved)
    except ValueError:
        return False
    for directory in _walk_up(folder, cwd_resolved):
        if directory == cwd_resolved:
            return False
        for name in CLI2_CONFIG_NAMES:
            config = directory / name
            if not config.is_file():
                continue
            try:
                text = config.read_text(encoding="utf-8")
            except OSError:
                continue
            if "ignores" in text:
                return True
    return False


def file_evidence(
    rel_files: list[str],
    stdout: str,
    cwd: Path,
    *,
    failed: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """Map each requested file to checked / ignored / unverified."""
    if not rel_files:
        return {}, []
    if failed:
        return {rel: "unverified" for rel in rel_files}, []
    finding_match = FINDING_RE.search(stdout)
    if not finding_match:
        return (
            {rel: "unverified" for rel in rel_files},
            ["progress-output-suppressed"],
        )
    negated = negated_finding_names(finding_match.group(1))
    evidence: dict[str, str] = {}
    reasons: list[str] = []
    for rel in rel_files:
        if has_nested_ignores(rel, cwd):
            evidence[rel] = "unverified"
            if "nested-ignores-not-verifiable" not in reasons:
                reasons.append("nested-ignores-not-verifiable")
        elif rel.lstrip(":") in negated:
            evidence[rel] = "ignored"
        else:
            evidence[rel] = "checked"
    return evidence, reasons


def all_files_checked(runs: list[dict[str, object]]) -> bool:
    for run in runs:
        evidence = run.get("evidence") or {}
        files = run.get("files") or []
        if not isinstance(evidence, dict):
            return False
        for rel in files:
            if evidence.get(rel) != "checked":
                return False
        for status in evidence.values():
            if status != "checked":
                return False
    return True


def aggregate_exit(runs: list[dict[str, object]]) -> int:
    if any(int(run["exit_code"]) == 2 or run.get("failed_to_start") for run in runs):
        return 2
    if not all_files_checked(runs):
        return 4
    if any(run.get("issues") or int(run["exit_code"]) == 1 for run in runs):
        return 1
    return 0


def collect_unverified_reasons(runs: list[dict[str, object]]) -> list[str]:
    reasons: list[str] = []
    for run in runs:
        for reason in run.get("unverified_reason") or []:
            if reason not in reasons:
                reasons.append(reason)
    return reasons


def emit(payload: dict, stream) -> None:
    json.dump(payload, stream, ensure_ascii=False)
    stream.write("\n")


def _with_evidence(base: dict[str, object], evidence: dict[str, str], reasons: list[str]) -> dict[str, object]:
    base["evidence"] = evidence
    if reasons:
        base["unverified_reason"] = reasons
    return base


def execute(
    tool: list[str], rel_files: list[str], config: str, cwd: Path,
    extra: list[str] | None = None, stdin_text: str | None = None,
) -> dict[str, object]:
    command = build_lint_command(tool, rel_files, config, extra)
    base: dict[str, object] = {
        "cwd": str(cwd), "command": command, "config": config, "files": rel_files,
    }
    try:
        proc = subprocess.run(
            command, cwd=str(cwd), input=stdin_text,
            capture_output=True, text=True, encoding="utf-8",
        )
    except OSError as exc:
        evidence, reasons = file_evidence(rel_files, "", cwd, failed=True)
        return _with_evidence(
            {**base, "exit_code": 2, "issues": [],
             "failed_to_start": True, "stdout": "", "stderr": str(exc)},
            evidence, reasons,
        )
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    failed = proc.returncode == 2
    evidence, reasons = file_evidence(rel_files, stdout, cwd, failed=failed)
    return _with_evidence(
        {**base, "exit_code": proc.returncode, "issues": parse_issues(stderr),
         "stdout": stdout, "stderr": stderr, "version": parse_version(stdout)},
        evidence, reasons,
    )


def group_files(files: list[Path]) -> list[tuple[Path, str, list[Path]]]:
    groups: dict[tuple[Path, str], list[Path]] = {}
    order: list[tuple[Path, str]] = []
    for path in files:
        root = find_project_root(path)
        key = (root, find_config_kind(path, root))
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(path)
    return [(root, kind, groups[(root, kind)]) for root, kind in order]


def public_run(run: dict[str, object]) -> dict[str, object]:
    out = {key: run[key] for key in RUN_KEYS}
    if "fix_passes" in run:
        out["fix_passes"] = run["fix_passes"]
    if "unverified_reason" in run:
        out["unverified_reason"] = run["unverified_reason"]
    return out


def iterate_fix_passes(
    run_once: Callable[[], dict[str, object]],
    changed: Callable[[dict[str, object]], bool],
    max_passes: int = MAX_FIX_PASSES,
) -> tuple[dict[str, object], int]:
    """Repeat a --fix/--format run until content is stable, max_passes, or failure.

    Stops immediately on failed_to_start or an exit other than 0 or 1.
    Otherwise stops when changed(run) is False, or after max_passes.
    Returns (last_run, pass_count).
    """
    last: dict[str, object] | None = None
    passes = 0
    while passes < max_passes:
        last = run_once()
        passes += 1
        if last.get("failed_to_start") or int(last["exit_code"]) not in (0, 1):
            break
        if not changed(last):
            break
    if last is None:
        raise ValueError("max_passes must be >= 1")
    return last, passes


def snapshot_bytes(files: list[Path]) -> dict[Path, bytes]:
    return {path: path.read_bytes() for path in files}


def restore_changed_files(snapshots: dict[Path, bytes]) -> list[str]:
    restored: list[str] = []
    for path, original in snapshots.items():
        try:
            current = path.read_bytes()
        except OSError:
            path.write_bytes(original)
            restored.append(str(path))
            continue
        if current != original:
            path.write_bytes(original)
            restored.append(str(path))
    return restored


def run_with_check_guard(
    files: list[Path],
    runner: Callable[[], object],
) -> tuple[object, list[str]]:
    """Snapshot files, run runner, restore any that the runner rewrote."""
    snapshots = snapshot_bytes(files)
    result = runner()
    return result, restore_changed_files(snapshots)


def check_modified_payload(restored: list[str]) -> dict[str, object]:
    return {
        "error": "check-modified-file",
        "restored": restored,
        "message": CHECK_MODIFIED_MESSAGE,
    }


def report(tool: list[str] | None, version: str | None, mode: str, runs: list[dict]) -> tuple[dict, int]:
    code = aggregate_exit(runs)
    payload: dict[str, object] = {
        "tool": tool or [],
        "version": version,
        "mode": mode,
        "runs": [public_run(run) for run in runs],
        "exit_code": code,
        "all_checked": all_files_checked(runs),
    }
    reasons = collect_unverified_reasons(runs)
    if reasons:
        payload["unverified_reason"] = reasons
    return payload, code


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        emit({"error": "usage", "message": message}, sys.stdout)
        raise SystemExit(64)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = Parser(prog="format_markdown.py")
    parser.add_argument("--allow-npx", action="store_true")
    sub = parser.add_subparsers(dest="mode", required=True)
    for name in ("check", "fix"):
        sub.add_parser(name).add_argument("files", nargs="+")
    sub.add_parser("stdin").add_argument("--path-hint")
    return parser.parse_args(argv)


def hint_anchor(path_hint: str | None) -> Path:
    if not path_hint:
        return Path.cwd()
    path = Path(path_hint)
    if path.exists():
        return path
    return path.parent if path.parent.exists() else Path.cwd()


def run_check_or_fix(mode: str, files: list[Path], allow_npx: bool) -> tuple[dict, int]:
    missing = next((path for path in files if not path.is_file()), None)
    if missing is not None:
        return {"error": "missing-file", "path": str(missing)}, 64
    snapshots = snapshot_bytes(files) if mode == "check" else None
    runs: list[dict[str, object]] = []
    tool_used: list[str] | None = None
    version: str | None = None
    for root, kind, group in group_files(files):
        tool = resolve_tool(group, root, allow_npx)
        if tool is None:
            return {"error": "tool-missing", "install": INSTALL}, 3
        tool_used = tool_used or tool
        rels = [rel_posix(path, root) for path in group]
        if mode == "fix":
            before = [path.read_bytes() for path in group]

            def run_once() -> dict[str, object]:
                return execute(tool, rels, kind, root, extra=["--fix"])

            def changed(_run: dict[str, object]) -> bool:
                nonlocal before
                after = [path.read_bytes() for path in group]
                did = after != before
                before = after
                return did

            first, passes = iterate_fix_passes(run_once, changed)
            run = first
            if not first.get("failed_to_start") and int(first["exit_code"]) != 2:
                run = execute(tool, rels, kind, root)
            run["fix_passes"] = passes
        else:
            run = execute(tool, rels, kind, root)
        version = run.get("version") or version  # type: ignore[assignment]
        runs.append(run)
    if snapshots is not None:
        restored = restore_changed_files(snapshots)
        if restored:
            return check_modified_payload(restored), 2
    return report(tool_used, version, mode, runs)


def run_stdin(path_hint: str | None, allow_npx: bool) -> tuple[dict, int, str]:
    anchor = hint_anchor(path_hint)
    root = find_project_root(anchor)
    tool = resolve_tool([anchor], root, allow_npx)
    if tool is None:
        return {"error": "tool-missing", "install": INSTALL}, 3, ""
    rels: list[str] = []
    if path_hint:
        hinted = Path(path_hint)
        rels = [rel_posix(hinted, root)] if hinted.exists() else [hinted.as_posix()]
    text = sys.stdin.read()
    kind = find_config_kind(anchor, root)

    def run_once() -> dict[str, object]:
        return execute(tool, [], kind, root, extra=["--format"], stdin_text=text)

    def changed(run: dict[str, object]) -> bool:
        nonlocal text
        out = str(run.get("stdout") or "")
        if out == text:
            return False
        text = out
        return True

    run, passes = iterate_fix_passes(run_once, changed)
    run["files"] = rels
    run["fix_passes"] = passes
    failed = bool(run.get("failed_to_start") or int(run["exit_code"]) == 2)
    if rels:
        run["evidence"] = {rel: "unverified" if failed else "checked" for rel in rels}
        run.pop("unverified_reason", None)
    payload, code = report(tool, run.get("version"), "stdin", [run])  # type: ignore[arg-type]
    if run.get("failed_to_start") or int(run["exit_code"]) == 2:
        code = 2
        payload["exit_code"] = 2
    markdown = "" if run.get("failed_to_start") else str(run.get("stdout") or "")
    return payload, code, markdown


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.mode == "stdin":
        payload, code, markdown = run_stdin(args.path_hint, args.allow_npx)
        sys.stdout.write(markdown)
        emit(payload, sys.stderr)
        return code
    payload, code = run_check_or_fix(args.mode, [Path(item) for item in args.files], args.allow_npx)
    emit(payload, sys.stdout)
    return code


if __name__ == "__main__":
    sys.exit(main())
