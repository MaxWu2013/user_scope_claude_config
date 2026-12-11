#!/usr/bin/env python3
"""Tmp run specs: cursor-run new, execution checks, classification, hook policy.

Uses CURSOR_RUN_TMP_ROOT and CURSOR_RUN_AGENT_BIN. Prints a table and
`Tally: N passed, M failed`.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.dont_write_bytecode = True
ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import _paths

CURSOR_RUN = ROOT / "bin" / "cursor-run"
REQUIRE = ROOT / "require-cursor-agent.py"
ROUTE = ROOT / "route-tools.py"
TS_RE = re.compile(r"^\d{8}-\d{6}-\d{6}$")
STATE_DENY = "Specs, memory and plans belong to the orchestrator. Report back instead."
READER_WRITE_DENY = "file-reader is read-only."

FAKE_AGENT = r'''#!/usr/bin/env python3
import os, sys, time

marker = os.environ.get("FAKE_AGENT_MARKER")
if marker:
    with open(marker, "w", encoding="utf-8") as handle:
        handle.write("started\n")
mode = os.environ.get("FAKE_AGENT_MODE", "ok")
if mode == "ok":
    print("agent-ok")
elif mode == "fail":
    touch = os.environ.get("FAKE_AGENT_TOUCH")
    if touch:
        with open(touch, "a", encoding="utf-8") as handle:
            handle.write("\n# touched\n")
    print("agent-fail")
    raise SystemExit(1)
elif mode == "sleep":
    time.sleep(int(os.environ.get("FAKE_AGENT_SLEEP", "30")))
    print("awoke")
elif mode == "chmod-dir":
    print("chmod-dir")
    os.chmod(os.environ["FAKE_AGENT_SPEC_DIR"], 0o555)
else:
    print("unknown", mode)
    raise SystemExit(9)
'''


class Suite:
    def __init__(self):
        self.passed = 0
        self.failed = 0

    def check(self, number, name, ok, detail=""):
        status = "PASS" if ok else f"FAIL ({detail})"
        print(f"{number:>4}. {name} | {status}")
        if ok:
            self.passed += 1
        else:
            self.failed += 1


def _rmtree(path, handler=None, **kw):
    if handler is None:
        return shutil.rmtree(path, **kw)
    if sys.version_info >= (3, 12):
        return shutil.rmtree(path, onexc=handler, **kw)
    return shutil.rmtree(path, onerror=lambda f, p, ei: handler(f, p, ei[1]), **kw)


def _rm(path):
    def onexc(func, target, _exc):
        try:
            os.chmod(target, 0o700)
        except OSError:
            pass
        parent = os.path.dirname(target)
        if parent:
            try:
                os.chmod(parent, 0o700)
            except OSError:
                pass
        func(target)

    _rmtree(path, handler=onexc)


def _mode(path) -> int:
    return stat.S_IMODE(os.lstat(path).st_mode)


def _world(root: Path):
    home = root / "home"
    proj = root / "proj"
    tmp_root = root / "tmproot"
    agent = root / "fake-agent.py"
    home.mkdir()
    proj.mkdir()
    tmp_root.mkdir(mode=0o700)
    (proj / ".agents").mkdir()
    (proj / ".agents" / "cursor-agent.md").write_text(
        "---\nmodel: test-model\npermission: ask\n---\nbody\n",
        encoding="utf-8",
    )
    (home / ".claude" / "hooks").mkdir(parents=True)
    (home / ".claude" / "hooks" / "x.py").write_text("print(1)\n", encoding="utf-8")
    agent.write_text(FAKE_AGENT, encoding="utf-8")
    agent.chmod(0o755)
    return home, proj, tmp_root, agent


def _env(home, proj, tmp_root, agent, **extra):
    env = os.environ.copy()
    env["HOME"] = str(home)
    env["CLAUDE_PROJECT_DIR"] = str(proj)
    env["CLAUDE_ROUTING_MODE"] = "strict"
    env["CURSOR_RUN_TMP_ROOT"] = str(tmp_root)
    env["CURSOR_RUN_AGENT_BIN"] = str(agent)
    env.pop("SUB_AGENTS_DIR", None)
    env.pop("CURSOR_RUN_TIMEOUT", None)
    env.pop("CURSOR_RUN_VAULT_HELPER", None)
    env.pop("OBSIDIAN_VAULT", None)
    env.update(extra)
    return env


def _run(home, proj, tmp_root, agent, args, **extra):
    return subprocess.run(
        [str(CURSOR_RUN), *args],
        cwd=str(proj),
        env=_env(home, proj, tmp_root, agent, **extra),
        text=True,
        capture_output=True,
        check=False,
    )


def _json(stdout: str):
    lines = [line for line in stdout.splitlines() if line.strip()]
    if not lines:
        raise ValueError(f"no stdout: {stdout!r}")
    return json.loads(lines[-1])


def _new(home, proj, tmp_root, agent, task="task"):
    completed = _run(home, proj, tmp_root, agent, ["new", task])
    return completed, completed.stdout.strip()


def _marker(root: Path) -> Path:
    return root / "marker"


def _reject(suite, home, proj, tmp_root, agent, root, number, name, arg):
    marker = _marker(root)
    if marker.exists():
        marker.unlink()
    completed = _run(
        home, proj, tmp_root, agent, [arg], FAKE_AGENT_MARKER=str(marker),
    )
    try:
        status = _json(completed.stdout).get("status")
    except Exception as exc:
        status = f"unparsed:{exc}"
    suite.check(
        number,
        name,
        completed.returncode == 2 and status == "bad_input" and not marker.exists(),
        f"exit={completed.returncode} status={status} marker={marker.exists()} "
        f"stdout={completed.stdout!r} stderr={completed.stderr!r}",
    )
    return completed


def _hook(script, payload, project, tmp_root, extra=None):
    env = os.environ.copy()
    env["CLAUDE_PROJECT_DIR"] = str(project)
    env["CLAUDE_ROUTING_MODE"] = "strict"
    env["CURSOR_RUN_TMP_ROOT"] = str(tmp_root)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    fd, log_path = tempfile.mkstemp(prefix="spec-loc-routing-", suffix=".jsonl")
    os.close(fd)
    env["ROUTING_LOG"] = log_path
    env.pop("CURSOR_AGENT", None)
    env.pop("SUB_AGENTS_DIR", None)
    env.pop("CLAUDE_ROUTING", None)
    if extra:
        env.update(extra)
    return subprocess.run(
        [sys.executable, str(script)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env=env,
        cwd=str(project),
        check=False,
    )


def _decision(stdout: str):
    text = stdout.strip()
    if not text:
        return None, None
    data = json.loads(text)
    hook_out = data.get("hookSpecificOutput") or {}
    return hook_out.get("permissionDecision"), hook_out.get("permissionDecisionReason")


def test_t1(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t1-")))
    try:
        home, proj, tmp_root, agent = _world(root)
        completed, spec = _new(home, proj, tmp_root, agent, "task")
        path = Path(spec)
        shape = re.compile(
            rf"^{re.escape(str(tmp_root))}/{re.escape(proj.name)}/"
            rf"\d{{8}}-\d{{6}}-\d{{6}}/specs/task\.md$"
        )
        run_dir = path.parent.parent
        run_json = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
        created = run_json.get("created")
        parsed = None
        try:
            parsed = datetime.fromisoformat(created)
        except Exception:
            parsed = None
        suite.check(
            "T1",
            "new prints a 0700 run and does not create the spec",
            completed.returncode == 0
            and completed.stderr == ""
            and completed.stdout == spec + "\n"
            and shape.fullmatch(spec) is not None
            and TS_RE.fullmatch(run_dir.name) is not None
            and not path.exists()
            and _mode(tmp_root / proj.name) == 0o700
            and _mode(run_dir) == 0o700
            and _mode(path.parent) == 0o700
            and _mode(run_dir / "run.json") == 0o600
            and run_json.get("project") == str(proj)
            and run_json.get("repo_name") == proj.name
            and run_json.get("task") == "task"
            and run_json.get("head") is None
            and parsed is not None,
            f"exit={completed.returncode} stdout={completed.stdout!r} stderr={completed.stderr!r} "
            f"json={run_json!r} modes="
            f"{_mode(tmp_root / proj.name):o},{_mode(run_dir):o},{_mode(path.parent):o},"
            f"{_mode(run_dir / 'run.json'):o}",
        )
    finally:
        _rm(root)


def test_t2(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t2-")))
    try:
        home, proj, tmp_root, agent = _world(root)
        completed, spec = _new(home, proj, tmp_root, agent, "task")
        path = Path(spec)
        path.write_text("# task\nDo the thing.\n", encoding="utf-8")
        ran = _run(home, proj, tmp_root, agent, [spec], FAKE_AGENT_MARKER=str(_marker(root)))
        try:
            payload = _json(ran.stdout)
        except Exception as exc:
            payload = {"_error": str(exc), "_stdout": ran.stdout}
        log_path = Path(spec.removesuffix(".md") + ".log")
        result_path = Path(spec.removesuffix(".md") + ".result.json")
        legacy = proj / ".claude" / "specs"
        suite.check(
            "T2",
            "new, write, run -> exit 0 beside the spec; no .claude/specs",
            completed.returncode == 0
            and ran.returncode == 0
            and payload.get("status") == "ok"
            and payload.get("run_dir") == str(path.parent.parent)
            and payload.get("project") == str(proj)
            and log_path.is_file()
            and result_path.is_file()
            and _mode(log_path) == 0o600
            and _mode(result_path) == 0o600
            and "agent-ok" in log_path.read_text(encoding="utf-8")
            and not legacy.exists(),
            f"new={completed.returncode} exit={ran.returncode} payload={payload!r} "
            f"legacy={legacy.exists()} stderr={ran.stderr!r}",
        )
    finally:
        _rm(root)


def test_t3(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t3-")))
    try:
        home, proj, tmp_root, agent = _world(root)
        completed, spec = _new(home, proj, tmp_root, agent, "task")
        suite.check(
            "T3",
            "setup new",
            completed.returncode == 0 and spec.endswith("/specs/task.md"),
            completed.stdout + completed.stderr,
        )
        path = Path(spec)
        path.write_text("# task\n", encoding="utf-8")
        run_dir = path.parent.parent
        run_json = run_dir / "run.json"

        other = root / "elsewhere" / proj.name
        other.mkdir(parents=True)
        saved = json.loads(run_json.read_text(encoding="utf-8"))
        saved["project"] = str(other)
        run_json.write_text(json.dumps(saved) + "\n", encoding="utf-8")
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "other project via run.json", spec)
        saved["project"] = str(proj)
        run_json.write_text(json.dumps(saved) + "\n", encoding="utf-8")
        os.chmod(run_json, 0o600)

        mismatched = spec.replace(f"/{proj.name}/", "/othername/", 1)
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "repo-name mismatch", mismatched)

        aside = run_dir.parent / (run_dir.name + "-real")
        run_dir.rename(aside)
        run_dir.symlink_to(aside, target_is_directory=True)
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "symlinked run dir", spec)
        run_dir.unlink()
        aside.rename(run_dir)

        target = root / "elsewhere.md"
        target.write_text("# task\n", encoding="utf-8")
        path.unlink()
        path.symlink_to(target)
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "symlinked spec", spec)
        path.unlink()
        path.write_text("# task\n", encoding="utf-8")

        repo = tmp_root / proj.name
        repo_real = tmp_root / "repo-real"
        repo.rename(repo_real)
        repo.symlink_to(repo_real, target_is_directory=True)
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "symlinked repo-name dir", spec)
        fresh = _run(home, proj, tmp_root, agent, ["new", "other"])
        suite.check(
            "T3",
            "new refuses a symlinked repo-name dir",
            fresh.returncode == 2 and _json(fresh.stdout).get("status") == "bad_input",
            f"exit={fresh.returncode} stdout={fresh.stdout!r} stderr={fresh.stderr!r}",
        )
        repo.unlink()
        repo_real.rename(repo)

        dotted = spec.replace("/specs/", "/specs/../specs/")
        _reject(suite, home, proj, tmp_root, agent, root, "T3", ".. traversal", dotted)

        run_dir.chmod(0o777)
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "group/other-writable run dir", spec)
        run_dir.chmod(0o700)

        path.parent.chmod(0o707)
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "other-writable specs dir", spec)
        path.parent.chmod(0o700)

        run_json.unlink()
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "missing run.json", spec)
        run_json.write_text("{", encoding="utf-8")
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "garbled run.json", spec)
        run_json.write_text(json.dumps(saved) + "\n", encoding="utf-8")
        os.chmod(run_json, 0o600)

        for bad in ("Bad", "a_b", "-no", "a" * 65, ""):
            refused = _run(home, proj, tmp_root, agent, ["new", bad])
            try:
                status = _json(refused.stdout).get("status")
            except Exception as exc:
                status = f"unparsed:{exc}"
            suite.check(
                "T3",
                f"bad task name {bad!r} on new",
                refused.returncode == 2 and status == "bad_input",
                f"exit={refused.returncode} stdout={refused.stdout!r} stderr={refused.stderr!r}",
            )
        nope = str(path.parent / "Nope.md")
        Path(nope).write_text("# no\n", encoding="utf-8")
        _reject(suite, home, proj, tmp_root, agent, root, "T3", "bad task name on run", nope)

        legacy = proj / ".claude" / "specs" / "x.md"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("keep\n", encoding="utf-8")
        before = legacy.read_bytes()
        for arg, label in (
            (".claude/specs/x.md", "legacy relative"),
            (str(legacy), "legacy absolute"),
        ):
            done = _reject(suite, home, proj, tmp_root, agent, root, "T3", label, arg)
            error = ""
            try:
                error = _json(done.stdout).get("error") or ""
            except Exception:
                error = done.stdout
            suite.check(
                "T3",
                f"{label} names cursor-run new and leaves the file",
                "cursor-run new <task>" in error and legacy.read_bytes() == before,
                f"error={error!r} bytes={legacy.read_bytes()!r}",
            )
    finally:
        _rm(root)


def test_t4(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t4-")))
    try:
        home, proj, tmp_root, agent = _world(root)
        env = _env(home, proj, tmp_root, agent)
        procs = [
            subprocess.Popen(
                [str(CURSOR_RUN), "new", "same-task"],
                cwd=str(proj),
                env=env,
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            for _ in range(20)
        ]
        outs = [proc.communicate() for proc in procs]
        paths = []
        problems = []
        for proc, (stdout, stderr) in zip(procs, outs):
            if proc.returncode != 0 or stderr:
                problems.append((proc.returncode, stdout, stderr))
            paths.append(stdout.strip())
        suite.check(
            "T4",
            "20 parallel new calls -> 20 distinct run dirs",
            not problems and len(set(paths)) == 20 and all(Path(p).parent.parent.is_dir() for p in paths),
            f"problems={problems!r} paths={paths!r}",
        )
    finally:
        _rm(root)


def test_t5(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t5-")))
    try:
        home, proj, _plain, agent = _world(root)
        real = root / "real-tmp"
        link = root / "link-tmp"
        real.mkdir(mode=0o700)
        link.symlink_to(real, target_is_directory=True)
        completed, spec = _new(home, proj, link, agent, "task")
        path = Path(spec)
        path.write_text("# task\n", encoding="utf-8")
        ran = _run(home, proj, link, agent, [spec])
        try:
            payload = _json(ran.stdout)
        except Exception as exc:
            payload = {"_error": str(exc)}
        real_spec = os.path.realpath(spec)
        ran_real = _run(home, proj, link, agent, [real_spec])
        alias = path.parent / "alias.md"
        alias.symlink_to(path)
        # A symlink below the tmp root, even when it points at the real spec.
        rejected = _run(home, proj, link, agent, [str(alias)], FAKE_AGENT_MARKER=str(_marker(root)))
        suite.check(
            "T5",
            "symlink tmp root works; a deeper symlink is rejected",
            completed.returncode == 0
            and spec.startswith(str(link) + os.sep)
            and ran.returncode == 0
            and payload.get("status") == "ok"
            and ran_real.returncode == 0
            and rejected.returncode == 2
            and _json(rejected.stdout).get("status") == "bad_input"
            and not _marker(root).exists(),
            f"new={completed.returncode}/{completed.stdout!r} run={ran.returncode}/{payload!r} "
            f"real={ran_real.returncode}/{ran_real.stdout!r} "
            f"deep={rejected.returncode}/{rejected.stdout!r} stderr={rejected.stderr!r}",
        )
    finally:
        _rm(root)


def _classify(project, tmp_root, path):
    old_proj = os.environ.get("CLAUDE_PROJECT_DIR")
    old_tmp = os.environ.get("CURSOR_RUN_TMP_ROOT")
    os.environ["CLAUDE_PROJECT_DIR"] = str(project)
    os.environ["CURSOR_RUN_TMP_ROOT"] = str(tmp_root)
    try:
        return _paths.classify_write_target("Write", {"file_path": path})
    finally:
        if old_proj is None:
            os.environ.pop("CLAUDE_PROJECT_DIR", None)
        else:
            os.environ["CLAUDE_PROJECT_DIR"] = old_proj
        if old_tmp is None:
            os.environ.pop("CURSOR_RUN_TMP_ROOT", None)
        else:
            os.environ["CURSOR_RUN_TMP_ROOT"] = old_tmp


def test_t6(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t6-")))
    try:
        home, proj, _plain, agent = _world(root)
        real = root / "real-tmp"
        link = root / "link-tmp"
        real.mkdir(mode=0o700)
        link.symlink_to(real, target_is_directory=True)
        completed, spec = _new(home, proj, link, agent, "task")
        path = Path(spec)
        missing = _classify(proj, link, spec)
        path.write_text("# task\n", encoding="utf-8")
        present = _classify(proj, link, spec)
        run_dir = path.parent.parent
        run_dir.chmod(0o777)
        writable = _classify(proj, link, spec)
        run_dir.chmod(0o700)
        legacy = str(proj / ".claude" / "specs" / "old.md")
        legacy_cls = _classify(proj, link, legacy)
        suite.check(
            "T6",
            "valid spec is state, a failed check is outside, legacy stays state",
            completed.returncode == 0
            and missing == "state"
            and present == "state"
            and writable == "outside"
            and legacy_cls == "state",
            f"missing={missing} present={present} writable={writable} legacy={legacy_cls} "
            f"new={completed.returncode}/{completed.stderr!r}",
        )
    finally:
        _rm(root)


def test_t7(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t7-")))
    try:
        home, proj, tmp_root, agent = _world(root)
        completed, spec = _new(home, proj, tmp_root, agent, "task")
        write = {"tool_name": "Write", "tool_input": {"file_path": spec}}

        def role(agent_id=None, agent_type=None):
            body = dict(write)
            if agent_id is not None:
                body["agent_id"] = agent_id
            if agent_type is not None:
                body["agent_type"] = agent_type
            return body

        require_orch = _hook(REQUIRE, role(), proj, tmp_root)
        route_orch = _hook(ROUTE, role(), proj, tmp_root)
        reader = _hook(ROUTE, role("reader-1", "file-reader"), proj, tmp_root)
        writer = _hook(ROUTE, role("writer-1", "file-writer"), proj, tmp_root)
        other = _hook(ROUTE, role("other-1", "worker"), proj, tmp_root)
        Path(spec).write_text("# task\n", encoding="utf-8")
        require_present = _hook(REQUIRE, role(), proj, tmp_root)
        route_present = _hook(ROUTE, role(), proj, tmp_root)
        reader_d, reader_r = _decision(reader.stdout)
        writer_d, writer_r = _decision(writer.stdout)
        other_d, other_r = _decision(other.stdout)
        suite.check(
            "T7",
            "orchestrator may Write the run spec; other roles are denied",
            completed.returncode == 0
            and require_orch.returncode == 0
            and require_orch.stdout == ""
            and route_orch.returncode == 0
            and route_orch.stdout == ""
            and require_present.returncode == 0
            and require_present.stdout == ""
            and route_present.returncode == 0
            and route_present.stdout == ""
            and reader.returncode == 0
            and reader_d == "deny"
            and reader_r == READER_WRITE_DENY
            and writer.returncode == 0
            and writer_d == "deny"
            and writer_r == STATE_DENY
            and other.returncode == 0
            and other_d == "deny"
            and other_r == STATE_DENY,
            f"require={require_orch.returncode}/{require_orch.stdout!r}/{require_orch.stderr[:200]!r} "
            f"route={route_orch.returncode}/{route_orch.stdout!r} "
            f"reader={reader_d}/{reader_r} writer={writer_d}/{writer_r} other={other_d}/{other_r}",
        )
    finally:
        _rm(root)


def test_t8(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t8-")))
    try:
        home, proj, tmp_root, agent = _world(root)
        _completed, spec = _new(home, proj, tmp_root, agent, "task")
        path = Path(spec)
        path.write_text("# task\n", encoding="utf-8")
        touch = home / ".claude" / "hooks" / "x.py"
        ok = _run(home, proj, tmp_root, agent, [spec], FAKE_AGENT_MODE="ok")
        ok_payload = _json(ok.stdout)
        failed = _run(
            home, proj, tmp_root, agent, [spec],
            FAKE_AGENT_MODE="fail", FAKE_AGENT_TOUCH=str(touch),
        )
        failed_payload = _json(failed.stdout)
        touch.write_text("print(1)\n", encoding="utf-8")
        timed = _run(
            home, proj, tmp_root, agent, [spec],
            FAKE_AGENT_MODE="sleep", FAKE_AGENT_SLEEP="30", CURSOR_RUN_TIMEOUT="1",
        )
        timed_payload = _json(timed.stdout)
        result_path = Path(str(path).removesuffix(".md") + ".result.json")
        if result_path.exists():
            result_path.unlink()
        blocked = _run(
            home, proj, tmp_root, agent, [spec],
            FAKE_AGENT_MODE="chmod-dir", FAKE_AGENT_SPEC_DIR=str(path.parent),
        )
        blocked_payload = _json(blocked.stdout)
        path.parent.chmod(0o700)
        suite.check(
            "T8",
            "control checks on success, failure, timeout; report failure exits 5",
            ok.returncode == 0
            and ok_payload.get("status") == "ok"
            and ok_payload.get("control_changed") is False
            and ok_payload.get("run_dir") == str(path.parent.parent)
            and ok_payload.get("project") == str(proj)
            and failed.returncode == 3
            and failed_payload.get("status") == "failed"
            and failed_payload.get("control_changed") is True
            and str(touch) in failed_payload.get("changed_paths", [])
            and timed.returncode == 3
            and timed_payload.get("status") == "timeout"
            and timed_payload.get("control_changed") is False
            and blocked.returncode == 5
            and blocked_payload.get("status") == "ok"
            and blocked_payload.get("control_changed") is False
            and "report_error" in blocked_payload,
            f"ok={ok.returncode}/{ok_payload!r} fail={failed.returncode}/{failed_payload!r} "
            f"timeout={timed.returncode}/{timed_payload!r} "
            f"report={blocked.returncode}/{blocked_payload!r} stderr={blocked.stderr!r}",
        )
    finally:
        _rm(root)


def test_t9(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t9-")))
    try:
        home, proj, tmp_root, agent = _world(root)
        home_dir = os.path.expanduser("~")
        commands = (
            "~/.claude/hooks/bin/cursor-run new x",
            f"{home_dir}/.claude/hooks/bin/cursor-run new x",
            "~/.claude/hooks/bin/cursor-run /tmp/proj/20260101-010101-000001/specs/x.md",
            f"{home_dir}/.claude/hooks/bin/cursor-run /tmp/proj/20260101-010101-000001/specs/x.md",
        )
        problems = []
        for command in commands:
            payload = {"tool_name": "Bash", "tool_input": {"command": command}}
            extra = {"CURSOR_RUN_PATH": str(CURSOR_RUN)}
            for script, label in ((REQUIRE, "require"), (ROUTE, "route")):
                completed = _hook(script, payload, proj, tmp_root, extra)
                decision, _reason = (None, None)
                if completed.stdout.strip():
                    try:
                        decision, _reason = _decision(completed.stdout)
                    except Exception:
                        decision = "unparsed"
                if completed.returncode != 0 or completed.stdout != "" or decision == "allow":
                    problems.append((label, command, completed.returncode, completed.stdout, completed.stderr[:200]))
        suite.check(
            "T9",
            "neither hook emits an allow decision for cursor-run",
            not problems,
            f"problems={problems!r}",
        )
    finally:
        _rm(root)


def _write_vault_helper(
    path,
    payload=None,
    *,
    exit_code=0,
    stdout=None,
    marker=None,
    root=None,
    root_exit=None,
    root_stdout=None,
):
    """Fake helper that switches on argv[1] (`refresh` vs `root`)."""
    lines = ["#!/usr/bin/env python3\n", "import json, sys\n"]
    lines.append("cmd = sys.argv[1] if len(sys.argv) > 1 else ''\n")
    if marker is not None:
        lines.append(
            "open(%r, 'a', encoding='utf-8').write(cmd + '\\n')\n" % str(marker)
        )
    refresh_exit = exit_code
    root_exit_code = exit_code if root_exit is None else root_exit
    lines.append("if cmd == 'root':\n")
    if root_stdout is not None:
        lines.append("    print(%r)\n" % root_stdout)
    elif root is not None:
        lines.append("    print(json.dumps(%r))\n" % root)
    elif stdout is not None:
        lines.append("    print(%r)\n" % stdout)
    else:
        lines.append("    print(json.dumps(%r))\n" % payload)
    lines.append("    raise SystemExit(%d)\n" % root_exit_code)
    lines.append("if cmd == 'refresh':\n")
    if stdout is not None:
        lines.append("    print(%r)\n" % stdout)
    else:
        lines.append("    print(json.dumps(%r))\n" % payload)
    lines.append("    raise SystemExit(%d)\n" % refresh_exit)
    lines.append("raise SystemExit(99)\n")
    path.write_text("".join(lines), encoding="utf-8")
    path.chmod(0o755)
    return path


def _helper_extra(helper):
    return {"CURSOR_RUN_VAULT_HELPER": str(helper)}


def _tmp_run_dirs(tmp_root: Path, proj: Path):
    repo = tmp_root / proj.name
    if not repo.is_dir():
        return []
    return [p for p in repo.iterdir() if p.is_dir()]


def _impl_world(root: Path, slug="my-feature", plan="my-plan"):
    home, proj, tmp_root, agent = _world(root)
    vault = root / "vault"
    feature = vault / "SharedPlan" / "ImplementPlan" / slug
    feature.mkdir(parents=True)
    impl = feature / f"{plan}.impl.md"
    impl.write_text("# impl\n", encoding="utf-8")
    for path in (vault, vault / "SharedPlan", vault / "SharedPlan" / "ImplementPlan", feature):
        os.chmod(path, 0o755)
    helper = _write_vault_helper(
        root / "vault-helper.py",
        {"status": "ok", "vault": str(vault)},
        root={"status": "ok", "vault": str(vault), "vault_name": vault.name},
    )
    return home, proj, tmp_root, agent, vault, feature, impl, plan, helper


def _paths_env(proj, tmp_root, helper=None):
    keys = (
        "CLAUDE_PROJECT_DIR",
        "CURSOR_RUN_TMP_ROOT",
        "OBSIDIAN_VAULT",
        "CURSOR_RUN_VAULT_HELPER",
        "ROUTER_ORIGIN_PROJECT_DIR",
    )
    old = {key: os.environ.get(key) for key in keys}
    os.environ["CLAUDE_PROJECT_DIR"] = str(proj)
    os.environ["CURSOR_RUN_TMP_ROOT"] = str(tmp_root)
    os.environ.pop("OBSIDIAN_VAULT", None)
    os.environ.pop("ROUTER_ORIGIN_PROJECT_DIR", None)
    _paths._SKILL_VAULT_ROOT_CACHE.clear()
    if helper is not None:
        os.environ["CURSOR_RUN_VAULT_HELPER"] = str(helper)
    else:
        os.environ.pop("CURSOR_RUN_VAULT_HELPER", None)
    return old


def _paths_env_restore(old):
    for key, value in old.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def _vault_ts(spec: str) -> str:
    return os.path.basename(spec)[:22]


def test_t10(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t10-")))
    try:
        home, proj, tmp_root, agent, vault, feature, impl, plan, helper = _impl_world(root)
        slug = feature.name
        extra = _helper_extra(helper)
        rel_impl = f"SharedPlan/ImplementPlan/{slug}/{plan}.impl.md"
        impl_abs = str(impl)
        before = impl.read_bytes()
        shape = re.compile(
            rf"^{re.escape(str(vault))}/SharedPlan/ImplementPlan/{re.escape(slug)}/"
            rf"{re.escape(plan)}/specs/\d{{8}}-\d{{6}}-\d{{6}}-task\.md$"
        )
        for number, args in (
            ("T10a", ["new", "task", "--impl", impl_abs]),
            ("T10b", ["new", "--impl", impl_abs, "task"]),
            ("T10c", ["new", "task", "--impl", rel_impl]),
            ("T10d", ["new", "--impl", rel_impl, "task"]),
        ):
            completed = _run(home, proj, tmp_root, agent, args, **extra)
            spec = completed.stdout.strip()
            path = Path(spec)
            ts = _vault_ts(spec) if spec else ""
            run_dir = tmp_root / proj.name / ts
            run_json_path = run_dir / "run.json"
            try:
                run_json = json.loads(run_json_path.read_text(encoding="utf-8"))
            except Exception as exc:
                run_json = {"_error": str(exc)}
            suite.check(
                number,
                f"new {' '.join(args[1:])} prints vault spec and writes run.json",
                completed.returncode == 0
                and completed.stderr == ""
                and completed.stdout == spec + "\n"
                and shape.fullmatch(spec) is not None
                and TS_RE.fullmatch(ts) is not None
                and not path.exists()
                and path.parent.is_dir()
                and path.parent.parent.is_dir()
                and path.parent.name == "specs"
                and path.parent.parent.name == plan
                and not (run_dir / "specs").exists()
                and run_json_path.is_file()
                and _mode(run_dir) == 0o700
                and _mode(run_json_path) == 0o600
                and _mode(path.parent) == 0o755
                and _mode(path.parent.parent) == 0o755
                and run_json.get("project") == str(proj)
                and run_json.get("repo_name") == proj.name
                and run_json.get("task") == "task"
                and run_json.get("feature") == slug
                and run_json.get("plan") == plan
                and run_json.get("impl") == rel_impl
                and run_json.get("spec") == (
                    f"SharedPlan/ImplementPlan/{slug}/{plan}/specs/{ts}-task.md"
                )
                and "vault" not in run_json
                and not os.path.isabs(run_json.get("impl") or "")
                and not os.path.isabs(run_json.get("spec") or "")
                and impl.read_bytes() == before,
                f"exit={completed.returncode} stdout={completed.stdout!r} stderr={completed.stderr!r} "
                f"json={run_json!r} exists={path.exists()} tmp_specs={(run_dir / 'specs').exists()}",
            )
    finally:
        _rm(root)


def test_t11(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t11-")))
    try:
        home, proj, tmp_root, agent, vault, feature, impl, plan, helper = _impl_world(root)
        extra = _helper_extra(helper)
        impl_abs = str(impl)

        missing_path = str(
            vault / "SharedPlan" / "ImplementPlan" / "no-such-feature" / "x.impl.md"
        )
        missing = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", missing_path], **extra,
        )
        try:
            payload = _json(missing.stdout)
        except Exception as exc:
            payload = {"_error": str(exc), "_stdout": missing.stdout}
        suite.check(
            "T11",
            "missing impl file -> bad_input",
            missing.returncode == 2
            and payload.get("status") == "bad_input"
            and payload.get("error") == f"impl file not found: {missing_path}",
            f"exit={missing.returncode} payload={payload!r} stderr={missing.stderr!r}",
        )

        outside = root / "other.impl.md"
        outside.write_text("# no\n", encoding="utf-8")
        not_under = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", str(outside)], **extra,
        )
        try:
            not_under_payload = _json(not_under.stdout)
        except Exception as exc:
            not_under_payload = {"_error": str(exc), "_stdout": not_under.stdout}
        suite.check(
            "T11",
            "absolute --impl outside the returned vault -> bad_input",
            not_under.returncode == 2
            and not_under_payload.get("status") == "bad_input"
            and not_under_payload.get("error") == "impl is not in the vault",
            f"exit={not_under.returncode} payload={not_under_payload!r} stderr={not_under.stderr!r}",
        )

        aside = root / "aside.impl.md"
        os.rename(impl, aside)
        impl.symlink_to(aside)
        linked = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **extra,
        )
        try:
            linked_status = _json(linked.stdout).get("status")
        except Exception as exc:
            linked_status = f"unparsed:{exc}"
        suite.check(
            "T11",
            "impl is a symlink -> rejected",
            linked.returncode == 2 and linked_status == "bad_input",
            f"exit={linked.returncode} stdout={linked.stdout!r} stderr={linked.stderr!r}",
        )
        impl.unlink()
        os.rename(aside, impl)

        plan_dir = feature / plan
        real_plan = root / "plan-real"
        real_plan.mkdir()
        os.chmod(real_plan, 0o755)
        plan_dir.symlink_to(real_plan, target_is_directory=True)
        plan_linked = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **extra,
        )
        try:
            plan_status = _json(plan_linked.stdout).get("status")
        except Exception as exc:
            plan_status = f"unparsed:{exc}"
        suite.check(
            "T11",
            "plan folder is a symlink -> rejected",
            plan_linked.returncode == 2 and plan_status == "bad_input",
            f"exit={plan_linked.returncode} stdout={plan_linked.stdout!r} stderr={plan_linked.stderr!r}",
        )
        plan_dir.unlink()

        for args, label in (
            (["new", "task", "--feature", feature.name], "task then --feature"),
            (["new", "--feature", feature.name, "task"], "--feature then task"),
        ):
            refused = _run(home, proj, tmp_root, agent, args, **extra)
            try:
                refused_payload = _json(refused.stdout)
            except Exception as exc:
                refused_payload = {"_error": str(exc), "_stdout": refused.stdout}
            error = refused_payload.get("error") or ""
            suite.check(
                "T11",
                f"--feature rejected ({label})",
                refused.returncode == 2
                and refused_payload.get("status") == "bad_input"
                and "--impl" in error
                and "[--impl <impl.md>]" in error,
                f"exit={refused.returncode} payload={refused_payload!r} stderr={refused.stderr!r}",
            )

        cjk_root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t11-cjk-")))
        try:
            cjk_home, cjk_proj, cjk_tmp, cjk_agent, cjk_vault, _cjk_feature, cjk_impl, cjk_plan, cjk_helper = (
                _impl_world(cjk_root, slug="pz-地区榜", plan="my-plan")
            )
            cjk_extra = _helper_extra(cjk_helper)
            accepted = _run(
                cjk_home, cjk_proj, cjk_tmp, cjk_agent,
                ["new", "task", "--impl", str(cjk_impl)], **cjk_extra,
            )
            cjk_spec = accepted.stdout.strip()
            suite.check(
                "T11",
                "non-ASCII feature name pz-地区榜 accepted",
                accepted.returncode == 0
                and accepted.stderr == ""
                and "/pz-地区榜/" in cjk_spec
                and f"/{cjk_plan}/specs/" in cjk_spec
                and cjk_spec.startswith(str(cjk_vault) + "/"),
                f"exit={accepted.returncode} stdout={accepted.stdout!r} stderr={accepted.stderr!r}",
            )
        finally:
            _rm(cjk_root)
    finally:
        _rm(root)


def test_t12(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t12-")))
    try:
        home, proj, tmp_root, agent, vault, feature, impl, plan, helper = _impl_world(root)
        slug = feature.name
        extra = _helper_extra(helper)
        completed = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", str(impl)], **extra,
        )
        spec = completed.stdout.strip()
        Path(spec).write_text("# task\n", encoding="utf-8")
        ts = _vault_ts(spec)
        run_json_path = tmp_root / proj.name / ts / "run.json"
        saved = json.loads(run_json_path.read_text(encoding="utf-8"))
        slug = feature.name
        impl_rel = f"SharedPlan/ImplementPlan/{slug}/{plan}.impl.md"
        spec_rel = f"SharedPlan/ImplementPlan/{slug}/{plan}/specs/{ts}-task.md"
        plan_dir = feature / plan
        specs = plan_dir / "specs"
        old = _paths_env(proj, tmp_root, helper)
        try:
            ok = _paths.accept_run_spec(spec, str(proj), require_file=True)
            suite.check(
                "T12",
                "accept_run_spec accepts a valid vault spec",
                completed.returncode == 0 and ok is None,
                f"new={completed.returncode} accept={ok!r} stdout={completed.stdout!r}",
            )

            old_layout = feature / "specs"
            old_layout.mkdir()
            os.chmod(old_layout, 0o755)
            old_path = str(old_layout / f"{ts}-task.md")
            Path(old_path).write_text("# old\n", encoding="utf-8")
            suite.check(
                "T12",
                "reject old <feature>/specs/ layout",
                _paths.accept_run_spec(old_path, str(proj), require_file=True)
                == "spec is outside the tmp run root",
                _paths.accept_run_spec(old_path, str(proj), require_file=True),
            )

            wrong_ts = str(specs / "20261301-010101-000001-task.md")
            suite.check(
                "T12",
                "reject wrong ts",
                _paths.accept_run_spec(wrong_ts, str(proj), require_file=False)
                == "spec path is not a vault run spec",
                _paths.accept_run_spec(wrong_ts, str(proj), require_file=False),
            )

            wrong_task = str(specs / f"{ts}-Nope.md")
            Path(wrong_task).write_text("# no\n", encoding="utf-8")
            suite.check(
                "T12",
                "reject wrong task name",
                _paths.accept_run_spec(wrong_task, str(proj), require_file=True)
                == "spec path is not a vault run spec",
                _paths.accept_run_spec(wrong_task, str(proj), require_file=True),
            )

            impl.unlink()
            suite.check(
                "T12",
                "reject when impl file deleted after new",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "impl file not found: " + str(impl),
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            impl.write_text("# impl\n", encoding="utf-8")

            saved["plan"] = "other-plan"
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject run.json plan mismatch",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json plan does not match",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved["plan"] = plan
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)

            saved["impl"] = impl_rel + ".x"
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject run.json impl mismatch",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json impl does not match",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved["impl"] = impl_rel
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)

            saved["project"] = str(root / "elsewhere" / proj.name)
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject run.json project mismatch",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json project does not match",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved["project"] = str(proj)
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)

            saved["feature"] = "other-feature"
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject run.json feature mismatch",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json feature does not match",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved["feature"] = slug
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)

            saved["spec"] = spec_rel + ".x"
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject run.json spec mismatch",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json spec does not match",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved["spec"] = spec_rel
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)

            saved["vault"] = str(vault)
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject old-format run.json that still has a vault key",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json is not valid",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved.pop("vault", None)
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)

            saved["impl"] = str(impl)
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject old-format run.json with absolute impl",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json is not valid",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved["impl"] = impl_rel
            saved["spec"] = spec
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "reject old-format run.json with absolute spec",
                _paths.accept_run_spec(spec, str(proj), require_file=True)
                == "run.json is not valid",
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
            saved["spec"] = spec_rel
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T12",
                "accept run.json with relative impl/spec and no vault key",
                _paths.accept_run_spec(spec, str(proj), require_file=True) is None
                and saved.get("impl") == impl_rel
                and saved.get("spec") == spec_rel
                and "vault" not in saved,
                _paths.accept_run_spec(spec, str(proj), require_file=True),
            )
        finally:
            _paths_env_restore(old)
    finally:
        _rm(root)


def test_t20(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t20-")))
    try:
        home, proj, tmp_root, agent, vault, _feature, impl, _plan, helper = _impl_world(root)
        extra = _helper_extra(helper)
        completed = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", str(impl)], **extra,
        )
        spec = completed.stdout.strip()
        run_json_path = tmp_root / proj.name / _vault_ts(spec) / "run.json"
        old = _paths_env(vault, tmp_root, helper)
        try:
            os.environ["ROUTER_ORIGIN_PROJECT_DIR"] = str(proj)
            suite.check(
                "T20",
                "is_spec True when CLAUDE_PROJECT_DIR is vault and origin is repo",
                completed.returncode == 0 and _paths.is_spec(spec, str(vault)) is True,
                f"new={completed.returncode} is_spec={_paths.is_spec(spec, str(vault))} "
                f"stdout={completed.stdout!r}",
            )

            os.environ.pop("ROUTER_ORIGIN_PROJECT_DIR", None)
            suite.check(
                "T20",
                "is_spec False without ROUTER_ORIGIN_PROJECT_DIR",
                _paths.is_spec(spec, str(vault)) is False,
                f"is_spec={_paths.is_spec(spec, str(vault))}",
            )

            os.environ["ROUTER_ORIGIN_PROJECT_DIR"] = str(proj)
            saved = json.loads(run_json_path.read_text(encoding="utf-8"))
            original_project = saved.get("project")
            original_spec = saved.get("spec")
            saved["project"] = str(vault)
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T20",
                "is_spec False when origin is set but run.json project does not match",
                _paths.is_spec(spec, str(vault)) is False,
                f"is_spec={_paths.is_spec(spec, str(vault))} project={saved.get('project')!r}",
            )

            saved["project"] = original_project
            saved["spec"] = original_spec + ".x" if isinstance(original_spec, str) else "nope.md"
            run_json_path.write_text(json.dumps(saved) + "\n", encoding="utf-8")
            os.chmod(run_json_path, 0o600)
            suite.check(
                "T20",
                "is_spec False when origin is set but run.json spec does not match",
                _paths.is_spec(spec, str(vault)) is False,
                f"is_spec={_paths.is_spec(spec, str(vault))} spec={saved.get('spec')!r}",
            )
        finally:
            _paths_env_restore(old)
    finally:
        _rm(root)


def test_t13(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t13-")))
    try:
        home, proj, tmp_root, agent, vault, _feature, impl, _plan, helper = _impl_world(root)
        extra = _helper_extra(helper)
        completed = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", str(impl)], **extra,
        )
        spec = completed.stdout.strip()
        old = _paths_env(proj, tmp_root, helper)
        try:
            is_spec = _paths.is_spec(spec, str(proj))
            classified = _paths.classify_write_target("Write", {"file_path": spec})
            suite.check(
                "T13",
                "is_spec True for a not-yet-written vault spec; classify is state",
                completed.returncode == 0
                and not Path(spec).exists()
                and is_spec is True
                and classified == "state",
                f"new={completed.returncode} exists={Path(spec).exists()} "
                f"is_spec={is_spec} class={classified} stdout={completed.stdout!r}",
            )
        finally:
            _paths_env_restore(old)
    finally:
        _rm(root)


def test_t14(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t14-")))
    try:
        home, proj, tmp_root, agent, vault, _feature, impl, _plan, helper = _impl_world(root)
        extra = _helper_extra(helper)
        completed = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", str(impl)], **extra,
        )
        spec = completed.stdout.strip()
        Path(spec).write_text("# task\nDo the thing.\n", encoding="utf-8")
        ran = _run(home, proj, tmp_root, agent, [spec], **extra)
        try:
            payload = _json(ran.stdout)
        except Exception as exc:
            payload = {"_error": str(exc), "_stdout": ran.stdout}
        ts = _vault_ts(spec)
        run_dir = tmp_root / proj.name / ts
        log_path = run_dir / "task.log"
        result_path = Path(spec.removesuffix(".md") + ".result.json")
        vault_log = Path(spec.removesuffix(".md") + ".log")
        suite.check(
            "T14",
            "cmd_run writes log under tmp run dir and result.json next to vault spec",
            completed.returncode == 0
            and ran.returncode == 0
            and payload.get("status") == "ok"
            and payload.get("run_dir") == str(run_dir)
            and payload.get("log") == str(log_path)
            and payload.get("spec") == spec
            and payload.get("project") == str(proj)
            and log_path.is_file()
            and result_path.is_file()
            and not vault_log.exists()
            and _mode(log_path) == 0o600
            and _mode(result_path) == 0o600
            and "agent-ok" in log_path.read_text(encoding="utf-8"),
            f"new={completed.returncode} exit={ran.returncode} payload={payload!r} "
            f"log={log_path.is_file()} result={result_path.is_file()} "
            f"vault_log={vault_log.exists()} stderr={ran.stderr!r}",
        )
    finally:
        _rm(root)


def test_t15(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t15-")))
    try:
        home, proj, tmp_root, agent, vault, _feature, impl, _plan, _helper = _impl_world(root)
        impl_abs = str(impl)

        dirty = root / "dirty-helper.py"
        _write_vault_helper(
            dirty, {"status": "error", "error": "dirty"}, exit_code=1,
        )
        dirty_run = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **_helper_extra(dirty),
        )
        try:
            dirty_payload = _json(dirty_run.stdout)
        except Exception as exc:
            dirty_payload = {"_error": str(exc), "_stdout": dirty_run.stdout}
        suite.check(
            "T15",
            "helper exit 1 -> bad_input, no tmp run dir, refresh JSON kept",
            dirty_run.returncode == 2
            and dirty_payload.get("status") == "bad_input"
            and isinstance(dirty_payload.get("error"), str)
            and dirty_payload.get("error").startswith("vault refresh failed:")
            and dirty_payload.get("refresh") == {"status": "error", "error": "dirty"}
            and _tmp_run_dirs(tmp_root, proj) == [],
            f"exit={dirty_run.returncode} payload={dirty_payload!r} "
            f"dirs={_tmp_run_dirs(tmp_root, proj)!r} stderr={dirty_run.stderr!r}",
        )

        non_json = root / "nonjson-helper.py"
        _write_vault_helper(non_json, stdout="not-json")
        non_json_run = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **_helper_extra(non_json),
        )
        try:
            non_json_payload = _json(non_json_run.stdout)
        except Exception as exc:
            non_json_payload = {"_error": str(exc), "_stdout": non_json_run.stdout}
        suite.check(
            "T15",
            "helper non-JSON stdout -> bad_input, refresh null, no tmp run dir",
            non_json_run.returncode == 2
            and non_json_payload.get("status") == "bad_input"
            and isinstance(non_json_payload.get("error"), str)
            and non_json_payload.get("error").startswith("vault refresh failed:")
            and non_json_payload.get("refresh") is None
            and _tmp_run_dirs(tmp_root, proj) == [],
            f"exit={non_json_run.returncode} payload={non_json_payload!r} "
            f"dirs={_tmp_run_dirs(tmp_root, proj)!r} stderr={non_json_run.stderr!r}",
        )

        relative = root / "relative-helper.py"
        _write_vault_helper(relative, {"status": "ok", "vault": "relative/vault"})
        relative_run = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **_helper_extra(relative),
        )
        try:
            relative_payload = _json(relative_run.stdout)
        except Exception as exc:
            relative_payload = {"_error": str(exc), "_stdout": relative_run.stdout}
        suite.check(
            "T15",
            "helper relative vault -> bad_input, no tmp run dir",
            relative_run.returncode == 2
            and relative_payload.get("status") == "bad_input"
            and isinstance(relative_payload.get("error"), str)
            and relative_payload.get("error").startswith("vault refresh failed:")
            and relative_payload.get("refresh") == {"status": "ok", "vault": "relative/vault"}
            and _tmp_run_dirs(tmp_root, proj) == [],
            f"exit={relative_run.returncode} payload={relative_payload!r} "
            f"dirs={_tmp_run_dirs(tmp_root, proj)!r} stderr={relative_run.stderr!r}",
        )

        missing = root / "missing-helper.py"
        missing_run = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **_helper_extra(missing),
        )
        try:
            missing_payload = _json(missing_run.stdout)
        except Exception as exc:
            missing_payload = {"_error": str(exc), "_stdout": missing_run.stdout}
        suite.check(
            "T15",
            "helper missing -> bad_input, refresh null, no tmp run dir",
            missing_run.returncode == 2
            and missing_payload.get("status") == "bad_input"
            and isinstance(missing_payload.get("error"), str)
            and missing_payload.get("error").startswith("vault refresh failed:")
            and missing_payload.get("refresh") is None
            and _tmp_run_dirs(tmp_root, proj) == [],
            f"exit={missing_run.returncode} payload={missing_payload!r} "
            f"dirs={_tmp_run_dirs(tmp_root, proj)!r} stderr={missing_run.stderr!r}",
        )

        marker = root / "helper-called"
        marked = root / "marker-helper.py"
        _write_vault_helper(
            marked, {"status": "ok", "vault": str(vault)}, marker=marker,
        )
        unmarked = _run(
            home, proj, tmp_root, agent, ["new", "task"], **_helper_extra(marked),
        )
        suite.check(
            "T15",
            "new without --impl does not call the vault helper",
            unmarked.returncode == 0
            and unmarked.stderr == ""
            and not marker.exists()
            and unmarked.stdout.strip().endswith("/specs/task.md"),
            f"exit={unmarked.returncode} stdout={unmarked.stdout!r} "
            f"stderr={unmarked.stderr!r} marker={marker.exists()}",
        )
    finally:
        _rm(root)


def test_t16(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t16-")))
    try:
        home, proj, tmp_root, agent, vault, _feature, impl, _plan, helper = _impl_world(root)
        impl_abs = str(impl)
        extra = _helper_extra(helper)

        fail_root = root / "root-fail-helper.py"
        _write_vault_helper(
            fail_root,
            {"status": "ok", "vault": str(vault)},
            root={"status": "error", "error": "vault not found", "vault": str(vault)},
            root_exit=1,
        )
        failed_new = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **_helper_extra(fail_root),
        )
        try:
            failed_payload = _json(failed_new.stdout)
        except Exception as exc:
            failed_payload = {"_error": str(exc), "_stdout": failed_new.stdout}
        suite.check(
            "T16",
            "root failure on new --impl -> bad_input, no tmp run dir",
            failed_new.returncode == 2
            and failed_payload.get("status") == "bad_input"
            and failed_payload.get("error") == "vault root failed"
            and _tmp_run_dirs(tmp_root, proj) == [],
            f"exit={failed_new.returncode} payload={failed_payload!r} "
            f"dirs={_tmp_run_dirs(tmp_root, proj)!r} stderr={failed_new.stderr!r}",
        )

        completed = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", impl_abs], **extra,
        )
        spec = completed.stdout.strip()
        Path(spec).write_text("# task\n", encoding="utf-8")
        old = _paths_env(proj, tmp_root, fail_root)
        try:
            rejected = _paths.accept_run_spec(spec, str(proj), require_file=True)
            is_spec = _paths.is_spec(spec, str(proj))
            suite.check(
                "T16",
                "root failure rejects a vault-shaped spec",
                completed.returncode == 0
                and rejected == "vault root is not available"
                and is_spec is False,
                f"new={completed.returncode} rejected={rejected!r} is_spec={is_spec} "
                f"stdout={completed.stdout!r}",
            )
        finally:
            _paths_env_restore(old)
    finally:
        _rm(root)


def test_t17(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t17-")))
    try:
        home, proj, tmp_root, agent, vault, _feature, impl, _plan, _helper = _impl_world(root)
        other = root / "other-vault"
        other.mkdir()
        os.chmod(other, 0o755)
        mismatch = root / "mismatch-helper.py"
        _write_vault_helper(
            mismatch,
            {"status": "ok", "vault": str(vault)},
            root={"status": "ok", "vault": str(other), "vault_name": other.name},
        )
        ran = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", str(impl)], **_helper_extra(mismatch),
        )
        try:
            payload = _json(ran.stdout)
        except Exception as exc:
            payload = {"_error": str(exc), "_stdout": ran.stdout}
        suite.check(
            "T17",
            "refresh/root vault mismatch -> bad_input, no tmp run dir",
            ran.returncode == 2
            and payload.get("status") == "bad_input"
            and payload.get("error") == "vault mismatch"
            and _tmp_run_dirs(tmp_root, proj) == [],
            f"exit={ran.returncode} payload={payload!r} "
            f"dirs={_tmp_run_dirs(tmp_root, proj)!r} stderr={ran.stderr!r}",
        )
    finally:
        _rm(root)


def test_t18(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t18-")))
    try:
        home, proj, tmp_root, agent, vault, _feature, impl, _plan, _helper = _impl_world(root)
        marker = root / "helper-called"
        marked = root / "marker-helper.py"
        _write_vault_helper(
            marked,
            {"status": "ok", "vault": str(vault)},
            root={"status": "ok", "vault": str(vault), "vault_name": vault.name},
            marker=marker,
        )
        src = proj / "src" / "app.py"
        src.parent.mkdir()
        src.write_text("x = 1\n", encoding="utf-8")
        old = _paths_env(proj, tmp_root, marked)
        try:
            is_spec = _paths.is_spec(str(src), str(proj))
            classified = _paths.classify_write_target("Write", {"file_path": str(src)})
            suite.check(
                "T18",
                "non-vault project file never invokes the vault helper",
                is_spec is False
                and classified == "code"
                and not marker.exists(),
                f"is_spec={is_spec} class={classified} marker={marker.exists()}",
            )
        finally:
            _paths_env_restore(old)

        extra = _helper_extra(marked)
        completed = _run(
            home, proj, tmp_root, agent,
            ["new", "task", "--impl", str(impl)], **extra,
        )
        spec = completed.stdout.strip()
        Path(spec).write_text("# task\n", encoding="utf-8")
        if marker.exists():
            marker.unlink()
        _paths._SKILL_VAULT_ROOT_CACHE.clear()
        old = _paths_env(proj, tmp_root, marked)
        try:
            ok = _paths.accept_run_spec(spec, str(proj), require_file=True)
            suite.check(
                "T18",
                "vault-shaped spec does invoke the helper root command",
                completed.returncode == 0
                and ok is None
                and marker.exists()
                and "root" in marker.read_text(encoding="utf-8").splitlines(),
                f"new={completed.returncode} accept={ok!r} marker={marker.exists()} "
                f"text={marker.read_text(encoding='utf-8') if marker.exists() else None!r}",
            )
        finally:
            _paths_env_restore(old)
    finally:
        _rm(root)


def test_t19(suite: Suite):
    root = Path(os.path.realpath(tempfile.mkdtemp(prefix="spec-loc-t19-")))
    try:
        vault = root / "plain-vault"
        vault.mkdir()
        marker = root / "git-called"
        bindir = root / "bin"
        bindir.mkdir()
        git = bindir / "git"
        git.write_text(
            "#!/usr/bin/env python3\n"
            "import sys\n"
            "open(%r, 'a', encoding='utf-8').write(' '.join(sys.argv) + '\\n')\n"
            "raise SystemExit(1)\n" % str(marker),
            encoding="utf-8",
        )
        git.chmod(0o755)
        script = (
            ROOT.parent
            / "skills"
            / "tl-resolve-obsidian-doc"
            / "scripts"
            / "obsidian_vault.py"
        )
        env = os.environ.copy()
        env["PATH"] = str(bindir) + os.pathsep + env.get("PATH", "")
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, "-I", str(script), "--vault", str(vault), "root"],
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        try:
            data = json.loads(proc.stdout)
        except Exception as exc:
            data = {"_error": str(exc), "_stdout": proc.stdout}
        suite.check(
            "T19",
            "real skill root --vault tmpdir: JSON ok, no git",
            script.is_file()
            and proc.returncode == 0
            and data.get("status") == "ok"
            and os.path.realpath(data.get("vault") or "") == os.path.realpath(vault)
            and data.get("vault_name") == "plain-vault"
            and proc.stdout.count("\n") == 1
            and not marker.exists()
            and not (vault / ".git").exists(),
            f"exit={proc.returncode} data={data!r} stdout={proc.stdout!r} "
            f"stderr={proc.stderr!r} marker={marker.exists()}",
        )
    finally:
        _rm(root)


def main() -> int:
    suite = Suite()
    test_t1(suite)
    test_t2(suite)
    test_t3(suite)
    test_t4(suite)
    test_t5(suite)
    test_t6(suite)
    test_t7(suite)
    test_t8(suite)
    test_t9(suite)
    test_t10(suite)
    test_t11(suite)
    test_t12(suite)
    test_t20(suite)
    test_t13(suite)
    test_t14(suite)
    test_t15(suite)
    test_t16(suite)
    test_t17(suite)
    test_t18(suite)
    test_t19(suite)
    print(f"Tally: {suite.passed} passed, {suite.failed} failed")
    return 0 if suite.failed == 0 and suite.passed > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
