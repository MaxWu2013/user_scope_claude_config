#!/usr/bin/env python3
"""Glob match() on Python 3.10, with PurePath.full_match parity on 3.13+."""

import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path, PurePath

sys.dont_write_bytecode = True

HOOK_DIR = Path(__file__).resolve().parent

# Frozen from PurePath.full_match on 3.14. Covers every REGISTRY / runtime-log
# pattern shape plus the spec edge cases.
CASES = [
    # * inside a segment and as a whole segment
    ("*", "b.py", True),
    ("*", ".hidden", True),
    ("*", "a/.hidden", False),
    ("a/*", "a/.hidden", True),
    ("*.py", "b.py", True),
    ("*.py", "a/b.py", False),
    ("settings*.json", "settings.json", True),
    ("settings*.json", "settings.local.json", True),
    ("settings*.json", "settingsXjson", False),
    ("foo*", "foo", True),
    ("foo*", "foobar", True),
    ("foo*", "foo/bar", False),
    # ** at the end
    ("dir/**", "dir", False),
    ("dir/**", "dir/a", True),
    ("dir/**", "dir/a/b", True),
    ("dir/**", "other/a", False),
    # ** in the middle (including zero segments)
    ("a/**/b", "a/b", True),
    ("a/**/b", "a/x/b", True),
    ("a/**/b", "a/x/y/b", True),
    ("a/**/b/**", "a/b", False),
    ("a/**/b/**", "a/b/c", True),
    # leading **
    ("**/CLAUDE.md", "CLAUDE.md", True),
    ("**/CLAUDE.md", "a/CLAUDE.md", True),
    ("**/CLAUDE.md", "foo/bar/CLAUDE.md", True),
    ("**/CLAUDE.md", "/abs/CLAUDE.md", True),
    ("**/CLAUDE.md", "/CLAUDE.md", False),
    ("**/CLAUDE.md", "AGENTS.md", False),
    ("**/AGENTS.md", "pkg/AGENTS.md", True),
    # runtime-log shape
    ("/tmp/claude-*/**/tasks/*.output", "/tmp/claude-foo/tasks/bar.output", True),
    ("/tmp/claude-*/**/tasks/*.output", "/tmp/claude-foo/x/tasks/bar.output", True),
    ("/tmp/claude-*/**/tasks/*.output", "/tmp/claude-foo/a/b/tasks/bar.output", True),
    ("/tmp/claude-*/**/tasks/*.output", "/tmp/other/tasks/bar.output", False),
    ("/private/tmp/claude-*/**/tasks/*.output", "/private/tmp/claude-x/y/tasks/z.output", True),
    # projects/*/memory/**
    ("projects/*/memory/**", "projects/foo/memory/x", True),
    ("projects/*/memory/**", "projects/foo/memory", False),
    ("projects/*/memory/**", "projects/foo/memory/a/b", True),
    ("projects/*/memory/**", "projects/memory/x", False),
    # whole-path, not suffix
    ("CLAUDE.md", "foo/CLAUDE.md", False),
    ("b/*.py", "/a/b/c.py", False),
    ("a/*", "a/b/c", False),
    ("*/c", "a/b/c", False),
    ("**", "", True),
    ("**", "a/b", True),
    ("*", "", False),
]


def load_paths():
    spec = importlib.util.spec_from_file_location("_paths", HOOK_DIR / "_paths.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def load_hook(filename, name):
    if str(HOOK_DIR) not in sys.path:
        sys.path.insert(0, str(HOOK_DIR))
    spec = importlib.util.spec_from_file_location(name, HOOK_DIR / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def expanded_registry(paths_mod, proj):
    found = []
    for cls, patterns in paths_mod.REGISTRY.items():
        for pattern in patterns:
            found.append(
                (cls, pattern.replace("{P}", proj).replace("~", paths_mod.HOME))
            )
    return found


def sample_paths(home, proj):
    return [
        "",
        ".",
        "/",
        "CLAUDE.md",
        "AGENTS.md",
        "/CLAUDE.md",
        os.path.join(home, ".claude", "settings.json"),
        os.path.join(home, ".claude", "settings.local.json"),
        os.path.join(home, ".claude", "hooks"),
        os.path.join(home, ".claude", "hooks", "_paths.py"),
        os.path.join(home, ".claude", "hooks", "bin", "cursor-run"),
        os.path.join(home, ".claude", "plans", "x.md"),
        os.path.join(home, ".claude", "plans"),
        os.path.join(home, ".claude", "projects", "abc", "memory", "foo.md"),
        os.path.join(home, ".claude", "projects", "abc", "memory"),
        os.path.join(home, ".claude", "CLAUDE.md"),
        os.path.join(home, ".claude", "skills", "foo", "SKILL.md"),
        os.path.join(home, ".claude", "agents", "file-reader.md"),
        os.path.join(home, ".agents", "cursor-agent.md"),
        os.path.join(home, ".cursor", "hooks.json"),
        os.path.join(home, ".cursor", "hooks", "x.py"),
        os.path.join(proj, ".claude", "hooks", "h.py"),
        os.path.join(proj, ".claude", "settings.json"),
        os.path.join(proj, "CLAUDE.md"),
        os.path.join(proj, "src", "CLAUDE.md"),
        os.path.join(home, "workplace", "OlaChat", "InfoTank", "data", "ch", "source.json"),
        os.path.join(home, "workplace", "OlaChat", "InfoTank", "data", "source.json"),
        os.path.join(home, ".cache", "prd-review-chat-room", "x.log"),
        "/tmp/claude-abc/tasks/1.output",
        "/tmp/claude-abc/x/tasks/1.output",
        "/private/tmp/claude-abc/x/y/tasks/z.output",
        "/tmp/other/tasks/1.output",
        "dir",
        "dir/a",
        ".hidden",
        "a/.hidden",
    ]


def check(rows, name, ok, detail=""):
    status = "PASS" if ok else "FAIL"
    print(f"{name:<78} {status}")
    if not ok and detail:
        print(f"      {detail}")
    rows.append(ok)


def test_table(paths_mod, rows):
    for pattern, path, expected in CASES:
        actual = paths_mod.match(path, pattern)
        check(
            rows,
            f"match {path!r} {pattern!r}",
            actual is expected,
            f"expected={expected} actual={actual}",
        )


def test_full_match_parity(paths_mod, rows):
    if not hasattr(PurePath, "full_match"):
        print("PurePath.full_match absent; skip parity")
        return
    proj = "/tmp/hooks-py310-match-proj"
    pairs = list(CASES)
    for _cls, pattern in expanded_registry(paths_mod, proj):
        for path in sample_paths(paths_mod.HOME, proj):
            pairs.append((pattern, path, PurePath(path).full_match(pattern)))
    failed = 0
    first = None
    for pattern, path, expected in pairs:
        actual = paths_mod.match(path, pattern)
        want = PurePath(path).full_match(pattern)
        if actual is not want or actual is not expected:
            failed += 1
            if first is None:
                first = (path, pattern, want, actual, expected)
    check(
        rows,
        f"full_match parity ({len(pairs)} pairs)",
        failed == 0,
        f"failed={failed} first={first!r}",
    )


def test_plans_are_state(paths_mod, rows):
    plan = os.path.join(paths_mod.HOME, ".claude", "plans", "x.md")
    check(
        rows,
        "classify ~/.claude/plans/x.md is state",
        paths_mod.classify_write_target("Write", {"file_path": plan}) == "state",
    )


def test_require_hook_error_log(rows):
    log_root = Path(tempfile.mkdtemp(prefix="hooks-py310-reqlog-"))
    log_path = log_root / "routing.jsonl"
    stderr = io.StringIO()
    stdin = io.StringIO("{}")
    old_log = os.environ.get("ROUTING_LOG")
    os.environ["ROUTING_LOG"] = str(log_path)
    records = []
    code = None
    err = ""
    try:
        mod = load_hook("require-cursor-agent.py", "require_cursor_agent_match_test")

        def boom(_hook_input):
            raise AttributeError("no full_match")

        mod.decide = boom
        old_stdin, old_stderr = sys.stdin, sys.stderr
        sys.stdin, sys.stderr = stdin, stderr
        try:
            code = mod.main()
        finally:
            sys.stdin, sys.stderr = old_stdin, old_stderr
        err = stderr.getvalue()
        if log_path.exists():
            records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    finally:
        if old_log is None:
            os.environ.pop("ROUTING_LOG", None)
        else:
            os.environ["ROUTING_LOG"] = old_log
        shutil.rmtree(log_root, ignore_errors=True)

    rec = records[0] if records else {}
    check(
        rows,
        "require-cursor-agent logs hook_error",
        code == 2
        and "AttributeError: no full_match" in err
        and rec.get("class") == "hook_error"
        and rec.get("hook") == "require-cursor-agent"
        and rec.get("exception") == "AttributeError: no full_match"
        and "AttributeError" in (rec.get("traceback") or "")
        and "no full_match" in (rec.get("traceback") or ""),
        f"code={code} rec={rec!r} err={err[:200]!r}",
    )


def test_route_tools_hook_error(rows):
    log_root = Path(tempfile.mkdtemp(prefix="hooks-py310-rt-"))
    log_path = log_root / "routing.jsonl"
    old_log = os.environ.get("ROUTING_LOG")
    os.environ["ROUTING_LOG"] = str(log_path)
    records = []
    code = None
    stdout = ""
    try:
        mod = load_hook("route-tools.py", "route_tools_match_test")

        def boom(_data, _paths):
            raise RuntimeError("route boom")

        mod.decide = boom
        payload = json.dumps({
            "hook_event_name": "PreToolUse",
            "tool_name": "Write",
            "tool_input": {"file_path": "docs/x.md"},
        })
        old_stdin, old_stdout, old_stderr = sys.stdin, sys.stdout, sys.stderr
        sys.stdin = io.StringIO(payload)
        sys.stdout = io.StringIO()
        sys.stderr = io.StringIO()
        try:
            code = mod.main()
            stdout = sys.stdout.getvalue()
        finally:
            sys.stdin, sys.stdout, sys.stderr = old_stdin, old_stdout, old_stderr
        if log_path.exists():
            records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    finally:
        if old_log is None:
            os.environ.pop("ROUTING_LOG", None)
        else:
            os.environ["ROUTING_LOG"] = old_log
        shutil.rmtree(log_root, ignore_errors=True)

    rec = records[0] if records else {}
    check(
        rows,
        "route-tools fail-open logs hook_error",
        code == 0
        and stdout == ""
        and rec.get("class") == "hook_error"
        and rec.get("hook") == "route-tools"
        and rec.get("exception") == "RuntimeError: route boom"
        and "route boom" in (rec.get("traceback") or ""),
        f"code={code} stdout={stdout!r} rec={rec!r}",
    )


def test_route_tools_import_error(rows):
    broken = Path(tempfile.mkdtemp(prefix="hooks-py310-import-"))
    log_path = broken / "routing.jsonl"
    try:
        shutil.copy(HOOK_DIR / "route-tools.py", broken / "route-tools.py")
        (broken / "_paths.py").write_text(
            'raise RuntimeError("import boom")\n', encoding="utf-8"
        )
        completed = subprocess.run(
            [sys.executable, str(broken / "route-tools.py")],
            input=json.dumps({
                "hook_event_name": "PreToolUse",
                "tool_name": "Edit",
                "tool_input": {"file_path": "docs/x.md"},
            }),
            capture_output=True,
            text=True,
            env={
                **os.environ,
                "CLAUDE_PROJECT_DIR": str(broken),
                "CLAUDE_ROUTING_MODE": "strict",
                "ROUTING_LOG": str(log_path),
            },
            cwd=str(broken),
            check=False,
        )
        records = []
        if log_path.exists():
            records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines() if line.strip()]
        rec = records[0] if records else {}
        check(
            rows,
            "route-tools import failure logs hook_error and allows",
            completed.returncode == 0
            and completed.stdout == ""
            and completed.stderr == ""
            and rec.get("class") == "hook_error"
            and rec.get("hook") == "route-tools"
            and "import boom" in (rec.get("exception") or ""),
            f"exit={completed.returncode} out={completed.stdout!r} rec={rec!r}",
        )
    finally:
        shutil.rmtree(broken, ignore_errors=True)


def main():
    paths_mod = load_paths()
    rows = []
    test_table(paths_mod, rows)
    test_full_match_parity(paths_mod, rows)
    test_plans_are_state(paths_mod, rows)
    test_require_hook_error_log(rows)
    test_route_tools_hook_error(rows)
    test_route_tools_import_error(rows)
    passed = sum(1 for ok in rows if ok)
    failed = len(rows) - passed
    print(f"Tally: {passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
