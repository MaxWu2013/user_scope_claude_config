#!/usr/bin/env python3
"""Subprocess tests for the Opus arbitration post hook and its judge protocol.

HOME and the ledger are temp paths. Prints a table and `Tally: N passed, M failed`.
"""

import io
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import test_opus_arbitration as base
import test_session_cost as cost

POST = ROOT / "opus-arbitration-post.py"
REQUIRE = ROOT / "require-cursor-agent.py"
JUDGE = ROOT.parent / "agents" / "opus-judge.md"


def run_post(world, payload):
    return subprocess.run(
        [sys.executable, str(POST)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=world.env(),
        cwd=str(world.project),
        timeout=30,
        check=False,
    )


def context_of(proc):
    if proc.returncode != 0 or proc.stdout.strip() == "":
        return ""
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return ""
    hook = data.get("hookSpecificOutput") or {}
    return hook.get("additionalContext") or ""


def launch_judge(world, payload):
    denied = base.run_gate(world, payload)
    kind, reason = base.verdict(denied)
    request_id, packet = base.pending_from_deny(reason)
    if kind != "deny" or not request_id or not packet:
        raise AssertionError("deny %s %s" % (kind, reason[:240]))
    bad = base.judge_payload(world, "not the packet", payload["session_id"], "judge-bad-" + request_id)
    bad_kind, bad_reason = base.verdict(base.run_gate(world, bad))
    launched = base.run_gate(world, base.judge_payload(
        world, packet, payload["session_id"], "judge-" + request_id,
    ))
    launch_kind, launch_reason = base.verdict(launched)
    return {
        "packet": packet,
        "request_id": request_id,
        "bad_kind": bad_kind,
        "bad_reason": bad_reason,
        "launch_kind": launch_kind,
        "launch_reason": launch_reason,
        "tool_use_id": "judge-" + request_id,
    }


def test_decisions(suite):
    world = base.World()
    try:
        cases = (
            ("U11", "CONTINUE", "decision=CONTINUE", "Next step: follow the decision"),
            ("U12", "RETRY", "decision=RETRY", "using: follow the decision"),
            ("U13", "STOP", "decision=STOP", "move on: needs a closer look"),
        )
        for number, decision, needle, extra in cases:
            payload = base.agent_payload(
                world, model="opus", session_id="sess-" + decision, description=decision, prompt="work " + decision,
            )
            launched = launch_judge(world, payload)
            posted = run_post(world, base.judge_result(
                world, launched["request_id"], launched["tool_use_id"], decision, session_id=payload["session_id"],
            ))
            text = context_of(posted)
            grants = [row for row in base.rows(world, "grants") if row["session_id"] == payload["session_id"]]
            suite.check(
                number,
                "%s context and no grant" % decision,
                posted.returncode == 0
                and launched["bad_kind"] == "deny"
                and launched["launch_kind"] == "allow"
                and needle in text
                and extra in text
                and "Do not use Opus" in text
                and grants == [],
                "bad=%s launch=%s text=%r grants=%s" % (launched["bad_kind"], launched["launch_kind"], text[:240], grants),
            )
        payload = base.agent_payload(
            world, model="opus", session_id="sess-esc", description="approved", prompt="do the approved thing",
        )
        launched = launch_judge(world, payload)
        posted = run_post(world, base.judge_result(
            world, launched["request_id"], launched["tool_use_id"], "ESCALATE", session_id="sess-esc",
        ))
        text = context_of(posted)
        suite.check(
            "U14",
            "pending ESCALATE names the one-use grant",
            "decision=ESCALATE" in text and "expires in 300s" in text and "unchanged" in text,
            text[:300],
        )
        allowed = base.run_gate(world, {**payload, "tool_use_id": "reissue-1"})
        kind, reason = base.verdict(allowed)
        again = base.run_gate(world, {**payload, "tool_use_id": "reissue-2"})
        again_kind, again_reason = base.verdict(again)
        suite.check(
            "U14",
            "reissued call is allowed once",
            kind == "allow" and allowed.stdout == "" and again_kind == "deny",
            "first=%s second=%s %s" % (kind, again_kind, again_reason[:160]),
        )
        rejected = (
            ("U15", "malformed", {"text": "not json"}, "judge_invalid_json"),
            ("U15", "fenced", {"fence": True}, "judge_invalid_json"),
            ("U15", "extra key", {"extra_key": True}, "judge_invalid_json"),
            ("U16", "wrong request id", {"request_id_override": "esc-wrongwrongwrong"}, "judge_invalid_json"),
            ("U10", "sonnet resolved model", {"resolved_model": "claude-sonnet-5-5"}, "judge_wrong_model"),
        )
        for number, label, options, code in rejected:
            payload = base.agent_payload(
                world,
                model="opus",
                session_id="sess-bad-" + label.replace(" ", "-"),
                description=label,
                prompt="bad " + label,
            )
            launched = launch_judge(world, payload)
            before = len(base.rows(world, "grants"))
            posted = run_post(world, base.judge_result(
                world, launched["request_id"], launched["tool_use_id"], "ESCALATE",
                session_id=payload["session_id"], **options,
            ))
            text = context_of(posted)
            state = base.arb.show_request(launched["request_id"])["state"]
            suite.check(
                number,
                "post %s fail-closes" % label,
                posted.returncode == 0
                and "ARBITRATION_FAILED" in text
                and "reason=%s" % code in text
                and state == "FAILED_CLOSED"
                and len(base.rows(world, "grants")) == before
                and "Do not relaunch the judge" in text,
                "state=%s text=%r" % (state, text[:240]),
            )
        pending_payload = base.agent_payload(
            world, model="opus", session_id="sess-async-pending",
            description="async pending", prompt="wait for background judge",
        )
        pending_launched = launch_judge(world, pending_payload)
        pending_agent = "a" + "7" * 16
        pending_posted = run_post(world, base.judge_result(
            world, pending_launched["request_id"], pending_launched["tool_use_id"], "ESCALATE",
            session_id="sess-async-pending", agent_id=pending_agent, async_launched=True,
        ))
        pending_text = context_of(pending_posted)
        pending_state = base.arb.show_request(pending_launched["request_id"])["state"]
        pending_events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        suite.check(
            "U17",
            "async_launched emits ARBITRATION_PENDING and stays JUDGE_RUNNING",
            pending_posted.returncode == 0
            and "ARBITRATION_PENDING" in pending_text
            and pending_launched["request_id"] in pending_text
            and "Wait for its completion notification" in pending_text
            and pending_state == "JUDGE_RUNNING"
            and "judge_backgrounded" in pending_events
            and "ARBITRATION_FAILED" not in pending_text,
            "state=%s text=%r" % (pending_state, pending_text[:240]),
        )
    finally:
        world.close()


def test_composed(suite):
    world = base.World()
    try:
        footer = {
            "schema_version": 1,
            "task_id": "task-need",
            "status": "NEEDS_JUDGMENT",
            "reason_code": "CONFLICTING_REQUIREMENTS",
            "unresolved": ["A conflicts with B"],
            "evidence_refs": ["spec.md#1"],
            "attempts": [],
            "suggested_scope": "resolve the conflict",
        }
        text = "report\n```json\n%s\n```\n" % json.dumps(footer)
        posted = run_post(world, {
            "hook_event_name": "PostToolUse",
            "tool_name": "Agent",
            "session_id": "sess-compose",
            "cwd": str(world.project),
            "tool_use_id": "worker-1",
            "tool_input": {"subagent_type": "file-reader", "description": "read", "prompt": "look"},
            "tool_response": {
                "status": "completed",
                "agentId": "a" + "3" * 16,
                "agentType": "file-reader",
                "resolvedModel": "claude-haiku-4-5",
                "content": [{"type": "text", "text": text}],
            },
        })
        candidate = context_of(posted)
        request_id = base.request_id_from_text(candidate)
        packet = base.stored_packet(request_id)
        suite.check(
            "U14",
            "needs-judgment footer emits a candidate",
            posted.returncode == 0
            and packet is not None
            and "ARBITRATION_CANDIDATE" in candidate
            and "trigger=CONFLICTING_REQUIREMENTS" in candidate
            and 'prompt exactly "ARBITRATION-PACKET request_id=%s"' % request_id in candidate
            and "<<<PACKET" not in candidate,
            candidate[:300],
        )
        if packet is None:
            return
        launch_kind, launch_reason = base.verdict(base.run_gate(world, base.judge_payload(
            world, packet, "sess-compose", "judge-compose",
        )))
        judged = run_post(world, base.judge_result(
            world, request_id, "judge-compose", "ESCALATE", session_id="sess-compose",
        ))
        decision = context_of(judged)
        grants = [row for row in base.rows(world, "grants") if row.get("request_id") == request_id]
        raw = grants[0].get("invocation_json") if grants else None
        composed = json.loads(raw) if isinstance(raw, str) else None
        suite.check(
            "U14",
            "composed ESCALATE names the grant reference",
            launch_kind == "allow"
            and isinstance(composed, dict)
            and composed.get("model") == "opus"
            and "expires in 300s" in decision
            and 'prompt exactly "ARBITRATION-GRANT request_id=%s"' % request_id in decision
            and 'subagent_type "%s"' % composed.get("subagent_type") in decision
            and "<<<PACKET" not in decision,
            "launch=%s %s text=%r" % (launch_kind, launch_reason[:120], decision[:300]),
        )
        if not isinstance(composed, dict):
            return
        call = base.agent_payload(
            world, session_id="sess-compose", tool_use_id="composed-1", transcript=world.opus_transcript,
        )
        call["tool_input"] = composed
        kind, reason = base.verdict(base.run_gate(world, call))
        second = dict(call)
        second["tool_use_id"] = "composed-2"
        second_kind, second_reason = base.verdict(base.run_gate(world, second))
        modified = dict(call)
        modified["tool_use_id"] = "composed-3"
        modified["tool_input"] = dict(composed)
        modified["tool_input"]["prompt"] = composed["prompt"] + " more"
        modified_kind, modified_reason = base.verdict(base.run_gate(world, modified))
        suite.check(
            "U14",
            "composed call allowed once and a modified prompt denied",
            kind == "allow" and second_kind == "deny" and modified_kind == "deny",
            "first=%s second=%s %s modified=%s %s" % (kind, second_kind, second_reason[:80], modified_kind, modified_reason[:80]),
        )
    finally:
        world.close()


def _bash(world, spec, status, session, tool_use):
    binary = str(world.home / ".claude" / "hooks" / "bin" / "cursor-run")
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "session_id": session,
        "cwd": str(world.project),
        "tool_use_id": tool_use,
        "tool_input": {"command": "%s %s" % (binary, spec)},
        "tool_response": {"stdout": json.dumps({"status": status}) + "\n"},
    }


def test_cursor_run(suite):
    world = base.World()
    try:
        first = world.project / "spec-a.md"
        second = world.project / "spec-b.md"
        first.write_text("approach a\n", encoding="utf-8")
        second.write_text("approach b\n", encoding="utf-8")
        one = run_post(world, _bash(world, first, "failed", "sess-t04", "bash-a"))
        two = run_post(world, _bash(world, second, "failed", "sess-t04", "bash-b"))
        suite.check(
            "T04",
            "two different cursor-run specs become a candidate",
            context_of(one) == "" and "ARBITRATION_CANDIDATE" in context_of(two) and two.returncode == 0,
            "one=%r two=%r" % (context_of(one)[:120], context_of(two)[:200]),
        )
        same = world.project / "spec-same.md"
        same.write_text("same approach\n", encoding="utf-8")
        left = run_post(world, _bash(world, same, "failed", "sess-same", "bash-s1"))
        right = run_post(world, _bash(world, same, "failed", "sess-same", "bash-s2"))
        suite.check(
            "T04",
            "the same spec twice is not a candidate",
            context_of(left) == "" and context_of(right) == "",
            "left=%r right=%r" % (context_of(left)[:120], context_of(right)[:120]),
        )
        timed = world.project / "spec-time.md"
        timed.write_text("slow\n", encoding="utf-8")
        timeout = run_post(world, _bash(world, timed, "timeout", "sess-time", "bash-time"))
        suite.check("T04", "timeout status emits nothing", timeout.returncode == 0 and context_of(timeout) == "", context_of(timeout)[:160])
    finally:
        world.close()


def test_retry_wording(suite):
    world = base.World()
    try:
        cases = (
            ("haiku", "on haiku (or answer directly)", False),
            ("sonnet", "on sonnet (or answer directly)", False),
            ("opus", "on the current non-Opus model", True),
            ("", "on the current non-Opus model", True),
        )
        for model, needle, generic in cases:
            payload = base.agent_payload(
                world, model="opus", session_id="sess-retry-" + (model or "missing"),
                description="retry " + (model or "missing"), prompt="retry body " + (model or "missing"),
            )
            launched = launch_judge(world, payload)
            posted = run_post(world, base.judge_result(
                world, launched["request_id"], launched["tool_use_id"], "RETRY",
                session_id=payload["session_id"], recommended_model=model,
            ))
            text = context_of(posted)
            suite.check(
                "U12",
                "RETRY on %s names a non-Opus model" % (model or "missing"),
                posted.returncode == 0
                and "decision=RETRY" in text
                and needle in text
                and "using: follow the decision" in text
                and "on the same model" not in text
                and "on opus" not in text.lower()
                and ("Do not use Opus" in text)
                and (generic or model in text),
                text[:300],
            )
    finally:
        world.close()


def test_general_purpose_footer(suite):
    world = base.World()
    try:
        def posted(agent_type, footer, tool_use):
            text = "report\n```json\n%s\n```\n" % json.dumps(footer)
            return run_post(world, {
                "hook_event_name": "PostToolUse",
                "tool_name": "Agent",
                "session_id": "sess-" + tool_use,
                "cwd": str(world.project),
                "tool_use_id": tool_use,
                "tool_input": {"subagent_type": agent_type, "description": "work", "prompt": "look"},
                "tool_response": {
                    "status": "completed",
                    "agentId": "a" + "4" * 16,
                    "agentType": agent_type,
                    "resolvedModel": "claude-haiku-4-5",
                    "content": [{"type": "text", "text": text}],
                },
            })

        empty = {
            "schema_version": 1,
            "task_id": "task-empty",
            "status": "NEEDS_JUDGMENT",
            "reason_code": "UNRESOLVED",
            "unresolved": [],
            "attempts": [],
        }
        filled = dict(empty)
        filled["task_id"] = "task-filled"
        filled["unresolved"] = ["which index"]
        owned = posted("file-reader", empty, "owned-empty")
        generic = posted("general-purpose", empty, "generic-empty")
        claimed = posted("general-purpose", filled, "generic-filled")
        claimed_text = context_of(claimed)
        body = base.packet_object(base.stored_packet(base.request_id_from_text(claimed_text))) or {}
        suite.check(
            "T03",
            "general-purpose footer needs attempts or unresolved",
            owned.returncode == 0
            and "ARBITRATION_CANDIDATE" in context_of(owned)
            and generic.returncode == 0
            and context_of(generic) == ""
            and "ARBITRATION_CANDIDATE" in claimed_text
            and body.get("current_model_observed") == "claude-haiku-4-5"
            and body.get("objective_failure_evidence") == [{"unresolved": "which index"}],
            "owned=%r generic=%r claimed=%r" % (context_of(owned)[:120], context_of(generic)[:80], claimed_text[:220]),
        )
    finally:
        world.close()


def test_import_failure(suite):
    tmp = Path(tempfile.mkdtemp(prefix="opus-post-import-"))
    try:
        dest = tmp / "opus-arbitration-post.py"
        dest.write_text(POST.read_text(encoding="utf-8"), encoding="utf-8")
        env = os.environ.copy()
        env.pop("PYTHONPATH", None)
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run(
            [sys.executable, str(dest)],
            input="{}",
            text=True,
            capture_output=True,
            env=env,
            cwd=str(tmp),
            timeout=15,
            check=False,
        )
        suite.check(
            "POST",
            "import failure exits 0 with no output",
            proc.returncode == 0 and proc.stdout == "" and proc.stderr == "",
            "exit=%s stdout=%r stderr=%r" % (proc.returncode, proc.stdout[:200], proc.stderr[:300]),
        )
    finally:
        import shutil
        shutil.rmtree(tmp, ignore_errors=True)


def test_judge_file(suite):
    text = JUDGE.read_text(encoding="utf-8")
    front = text.split("---", 2)[1]
    suite.check("U33", "opus-judge pins opus and Read", "\nmodel: opus\n" in front and "\ntools: Read\n" in front, front)


def test_worker_writes(suite):
    world = base.World()
    try:
        payload = base.agent_payload(
            world, model="opus", session_id="sess-worker", description="worker", prompt="analyze",
        )
        _call, _request, result = base.escalate(world, payload)
        suite.check("U34", "worker setup escalates", result.get("decision") == "ESCALATE", str(result)[:200])
        agent_id = "a" + "7" * 16
        base.arb.record_agent_result({
            "session_id": "sess-worker",
            "cwd": str(world.project),
            "tool_use_id": "consume-worker",
            "tool_response": {
                "status": "completed",
                "agentId": agent_id,
                "agentType": "general-purpose",
                "resolvedModel": "claude-opus-5-5",
            },
        })
        # The grant is not consumed yet, so this run is routine. Consume, then record again.
        kind, _reason = base.verdict(base.run_gate(world, {**payload, "tool_use_id": "consume-worker"}))
        base.arb.record_agent_result({
            "session_id": "sess-worker",
            "cwd": str(world.project),
            "tool_use_id": "consume-worker",
            "tool_response": {
                "status": "completed",
                "agentId": agent_id,
                "agentType": "general-purpose",
                "resolvedModel": "claude-opus-5-5",
            },
        })
        runs = [row for row in base.rows(world, "agent_runs") if row["agent_id"] == agent_id]
        suite.check("U34", "escalated worker is recorded", kind == "allow" and runs and runs[0]["kind"] == "escalated", str(runs))

        def write(path):
            body = {
                "tool_name": "Write",
                "tool_input": {"file_path": path, "content": "x = 1\n"},
                "agent_id": agent_id,
                "session_id": "sess-worker",
                "cwd": str(world.project),
            }
            env = world.env()
            env["CLAUDE_PROJECT_DIR"] = str(world.project)
            return subprocess.run(
                [sys.executable, str(REQUIRE)],
                input=json.dumps(body),
                text=True,
                capture_output=True,
                env=env,
                cwd=str(world.project),
                timeout=20,
                check=False,
            )

        code = write(str(world.project / "lib" / "foo.py"))
        suite.check(
            "U34",
            "escalated worker still cannot write a py file",
            code.returncode == 2 and code.stdout == "",
            "exit=%s stdout=%r stderr=%r" % (code.returncode, code.stdout[:120], code.stderr[:120]),
        )
        hooks = write(str(world.home / ".claude" / "hooks" / "x.py"))
        asked = ""
        try:
            asked = json.loads(hooks.stdout)["hookSpecificOutput"]["permissionDecision"]
        except (json.JSONDecodeError, KeyError, TypeError):
            asked = ""
        suite.check(
            "U35",
            "escalated worker still cannot write a hook",
            hooks.returncode == 0 and asked == "ask",
            "exit=%s stdout=%r" % (hooks.returncode, hooks.stdout[:200]),
        )
    finally:
        world.close()


def test_failure_and_bash(suite):
    world = base.World()
    try:
        payload = base.agent_payload(
            world, model="opus", session_id="sess-fail", description="fail", prompt="judge will fail",
        )
        launched = launch_judge(world, payload)
        failed = run_post(world, {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Agent",
            "session_id": "sess-fail",
            "cwd": str(world.project),
            "tool_use_id": launched["tool_use_id"],
            "tool_input": payload["tool_input"],
            "error": "agent crashed",
        })
        state = base.arb.show_request(launched["request_id"])["state"]
        suite.check(
            "FAIL",
            "judge tool failure is FAILED_CLOSED and prints nothing",
            failed.returncode == 0 and failed.stdout == "" and state == "FAILED_CLOSED",
            "exit=%s state=%s stdout=%r" % (failed.returncode, state, failed.stdout[:120]),
        )
    finally:
        world.close()
    quiet = base.World()
    try:
        proc = run_post(quiet, {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "session_id": "sess-echo",
            "cwd": str(quiet.project),
            "tool_input": {"command": "echo hi"},
            "tool_response": {"stdout": "hi\n"},
        })
        ledger = quiet.home / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
        suite.check(
            "BASH",
            "non-cursor-run bash prints nothing and creates no ledger",
            proc.returncode == 0 and proc.stdout == "" and not ledger.exists(),
            "exit=%s stdout=%r ledger=%s" % (proc.returncode, proc.stdout[:80], ledger.exists()),
        )
    finally:
        quiet.close()
    crash = base.World()
    try:
        ledger = crash.home / ".claude" / "logs" / "opus-arbitration"
        ledger.mkdir(parents=True)
        (ledger / "ledger.db").write_text("this is not a database", encoding="utf-8")
        proc = run_post(crash, {
            "hook_event_name": "PostToolUse",
            "tool_name": "Agent",
            "session_id": "sess-crash",
            "cwd": str(crash.project),
            "tool_use_id": "tool-crash",
            "tool_response": {
                "status": "completed",
                "agentId": "a" + "8" * 16,
                "agentType": "file-reader",
                "content": [{"type": "text", "text": "hi"}],
            },
        })
        suite.check(
            "CRASH",
            "corrupt ledger exits 0 with no output",
            proc.returncode == 0 and proc.stdout == "",
            "exit=%s stdout=%r stderr=%r" % (proc.returncode, proc.stdout[:80], proc.stderr[:200]),
        )
    finally:
        crash.close()


def test_session_cost(suite):
    root = Path(tempfile.mkdtemp(prefix="arb-cost-"))
    home = root / "home"
    project = root / "leaf-project"
    stub = root / "ccusage"
    payload = root / "payload.json"
    prices = root / "prices.json"
    try:
        cost.stub_script(stub)
        cost.pricing_file(prices)
        cost.build_core(root / "projects", home, project)
        cost.ccusage_payload(
            payload,
            [
                cost.entry("2026-01-01T00:00:00.000Z", "claude-opus-5-5", 10, 1, 0.5),
                cost.entry("2026-01-01T00:01:00.000Z", "claude-haiku-5-5", 5, 6, 1.25),
                cost.entry("2026-01-01T00:02:00.000Z", "claude-sonnet-5-5", 3, 3, 0.25),
                cost.entry("2026-01-01T00:03:00.000Z", "claude-opus-5-5", 4, 4, 0.1),
            ],
            2.1,
            36,
        )
        env = cost.stub_env(payload)
        missing = cost.base_config(root / "projects", home, stub, prices)
        missing["ledger_path"] = str(root / "missing.db")
        bare = json.loads(cost.run([cost.SID, "--json"], missing, env).stdout)
        human_bare = cost.run([cost.SID], missing, env)
        ledger = root / "ledger.db"
        conn = sqlite3.connect(ledger)
        conn.executescript(
            """
            CREATE TABLE requests (request_id TEXT, session_id TEXT, decision TEXT, state TEXT);
            CREATE TABLE grants (grant_id TEXT, session_id TEXT, consumed_tool_use_id TEXT, expires REAL);
            CREATE TABLE agent_runs (agent_id TEXT, session_id TEXT, kind TEXT);
            """
        )
        conn.execute(
            "INSERT INTO requests VALUES (?,?,?,?)",
            ("esc-1", cost.SID, "CONTINUE", "JUDGED_CONTINUE"),
        )
        conn.execute(
            "INSERT INTO requests VALUES (?,?,?,?)",
            ("esc-2", cost.SID, "ESCALATE", "GRANT_CONSUMED"),
        )
        conn.execute(
            "INSERT INTO requests VALUES (?,?,?,?)",
            ("esc-3", cost.SID, "STOP", "FAILED_CLOSED"),
        )
        conn.execute(
            "INSERT INTO grants VALUES (?,?,?,?)",
            ("grn-1", cost.SID, "toolu-used", 9_999_999_999),
        )
        conn.execute(
            "INSERT INTO grants VALUES (?,?,?,?)",
            ("grn-2", cost.SID, None, 1),
        )
        conn.execute("INSERT INTO agent_runs VALUES (?,?,?)", ("child", cost.SID, "judge"))
        conn.execute("INSERT INTO agent_runs VALUES (?,?,?)", ("leaf", cost.SID, "escalated"))
        conn.commit()
        conn.close()
        present = dict(missing)
        present["ledger_path"] = str(ledger)
        report = json.loads(cost.run([cost.SID, "--json"], present, env).stdout)
        human = cost.run([cost.SID], present, env)
        arb = report.get("arbitration") or {}
        child = cost.agent_by_id(report, "child")
        leaf = cost.agent_by_id(report, "leaf")
        main = cost.agent_by_id(report, "main")
        builtin = cost.agent_by_id(report, "builtin")
        suite.check(
            "U40",
            "fixture totals are unchanged when arbitration is added",
            bare["totals"] == report["totals"]
            and bare.get("arbitration") == {"available": False}
            and "available: false" in human_bare.stdout
            and "unarbitrated_opus_agent" not in human_bare.stdout,
            "bare=%s present=%s" % (bare.get("totals"), report.get("totals")),
        )
        costs = arb.get("costs") or {}
        suite.check(
            "U40",
            "arbitration categories match per-agent costs",
            arb.get("available") is True
            and costs.get("judge") == child["executor"]["cost"]
            and costs.get("escalated_opus") == leaf["executor"]["cost"]
            and costs.get("main") == main["executor"]["cost"]
            and arb.get("candidates") == 3
            and arb.get("judge_runs") == 1
            and arb.get("decisions") == {"CONTINUE": 1, "RETRY": 0, "ESCALATE": 1, "STOP": 1}
            and arb.get("grants") == {"issued": 2, "consumed": 1, "expired": 1}
            and arb.get("failed_closed") == 1
            and "coverage_warning: unarbitrated_opus_agent builtin" in arb.get("coverage_warnings", [])
            and "Arbitration" in human.stdout
            and "FAILED_CLOSED: 1" in human.stdout,
            "arb=%s" % arb,
        )
        unclassified = costs.get("unclassified")
        others = 0.0
        for agent in report["agents"]:
            if agent["id"] not in ("main", "child", "leaf"):
                value = agent["executor"]["cost"]
                if isinstance(value, (int, float)):
                    others += value
        suite.check(
            "U40",
            "unclassified cost is the remaining agents and is not double counted",
            unclassified == others and costs.get("judge") != costs.get("main"),
            "unclassified=%s others=%s" % (unclassified, others),
        )
    finally:
        import shutil
        shutil.rmtree(root, ignore_errors=True)


def _observed(world, request_id):
    path = world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl"
    if not path.exists():
        return []
    found = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if "updated_input_observed" not in line or request_id not in line:
            continue
        try:
            found.append(json.loads(line).get("value"))
        except json.JSONDecodeError:
            continue
    return found


def test_updated_input_observed(suite):
    world = base.World()
    try:
        expanded_call = base.agent_payload(
            world, model="opus", session_id="sess-obs-exp", description="expanded", prompt="expanded body",
        )
        launched = launch_judge(world, expanded_call)
        posted = run_post(world, {
            **base.judge_result(
                world, launched["request_id"], launched["tool_use_id"], "CONTINUE",
                session_id="sess-obs-exp",
            ),
            "tool_input": {
                "subagent_type": "opus-judge",
                "model": "opus",
                "description": "Judge",
                "prompt": launched["packet"],
            },
        })
        text = context_of(posted)
        suite.check(
            "REF",
            "expanded judge prompt is observed and still correlates",
            posted.returncode == 0
            and "decision=CONTINUE" in text
            and _observed(world, launched["request_id"]) == ["expanded"],
            "text=%r events=%s" % (text[:180], _observed(world, launched["request_id"])),
        )
        reference_call = base.agent_payload(
            world, model="opus", session_id="sess-obs-ref", description="reference", prompt="reference body",
        )
        denied = base.run_gate(world, reference_call)
        kind, reason = base.verdict(denied)
        request_id, packet = base.pending_from_deny(reason)
        tool_use = "judge-" + request_id
        opened = base.run_gate(world, base.agent_payload(
            world, subagent_type="opus-judge", model="opus", session_id="sess-obs-ref",
            description="Judge %s" % request_id,
            prompt="ARBITRATION-PACKET request_id=%s" % request_id,
            tool_use_id=tool_use, transcript=world.opus_transcript,
        ))
        hook = base.hook_body(opened)
        updated = hook.get("updatedInput") if isinstance(hook, dict) else None
        posted = run_post(world, {
            **base.judge_result(
                world, request_id, tool_use, "STOP", session_id="sess-obs-ref",
            ),
            "tool_input": {
                "subagent_type": "opus-judge",
                "model": "opus",
                "description": "Judge %s" % request_id,
                "prompt": "ARBITRATION-PACKET request_id=%s" % request_id,
            },
        })
        text = context_of(posted)
        suite.check(
            "REF",
            "reference judge prompt is observed and still correlates",
            kind == "deny"
            and isinstance(updated, dict)
            and updated.get("prompt") == packet
            and posted.returncode == 0
            and "decision=STOP" in text
            and _observed(world, request_id) == ["reference"],
            "text=%r events=%s stdout=%s" % (text[:180], _observed(world, request_id), opened.stdout[:180]),
        )
    finally:
        world.close()


def test_unarbitrated_alert(suite):
    world = base.World()
    try:
        agent_id = "a" + "3" * 16
        payload = base.judge_result(
            world, "req-alert", "tu-alert", "CONTINUE",
            session_id="sess-alert", agent_id=agent_id,
        )
        payload["tool_response"]["agentType"] = "general-purpose"
        payload["tool_response"]["status"] = "completed"
        payload["tool_response"]["resolvedModel"] = "claude-opus-5-5"
        posted = run_post(world, payload)
        text = context_of(posted)
        events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        expected = "ARBITRATION_ALERT unarbitrated Opus run agent=%s; report this to the user." % agent_id
        ledger = world.home / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
        summary = cost.MOD.load_arbitration("sess-alert", {}, {"ledger_path": str(ledger)})
        suite.check(
            "H8",
            "completed unarbitrated opus alerts and is counted",
            posted.returncode == 0
            and text == expected
            and "unarbitrated_opus_run" in events
            and agent_id in events
            and summary.get("unarbitrated_opus_runs") == 1,
            "text=%r count=%s" % (text[:240], summary.get("unarbitrated_opus_runs")),
        )
        async_id = "a" + "4" * 16
        async_payload = base.judge_result(
            world, "req-async", "tu-async", "CONTINUE",
            session_id="sess-alert", agent_id=async_id, async_launched=True,
        )
        async_payload["tool_response"]["agentType"] = "general-purpose"
        async_payload["tool_response"]["resolvedModel"] = "claude-opus-4"
        async_text = context_of(run_post(world, async_payload))
        suite.check(
            "H8",
            "async launched opus alerts",
            async_text == "ARBITRATION_ALERT unarbitrated Opus run agent=%s; report this to the user." % async_id,
            async_text[:240],
        )
        sonnet_id = "a" + "5" * 16
        sonnet_payload = base.judge_result(
            world, "req-sonnet", "tu-sonnet", "CONTINUE",
            session_id="sess-alert", agent_id=sonnet_id, resolved_model="claude-sonnet-5-5",
        )
        sonnet_payload["tool_response"]["agentType"] = "file-reader"
        sonnet_text = context_of(run_post(world, sonnet_payload))
        suite.check("H8", "sonnet result does not alert", sonnet_text == "", sonnet_text[:160])
    finally:
        world.close()


def test_failed_names_and_deadline(suite):
    world = base.World()
    try:
        base.arb.record_event("seed-fail-name", session_id="sess-fail-name")
        db = world.home / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
        now = time.time()
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO requests (request_id, session_id, state, created, updated) VALUES (?,?,?,?,?)",
            ("req-fail-name", "sess-fail-name", "GRANT_CONSUMED", now, now),
        )
        conn.execute(
            "INSERT INTO grants (grant_id, request_id, session_id, consumed_tool_use_id, uses_left) VALUES (?,?,?,?,?)",
            ("grant-fail-name", "req-fail-name", "sess-fail-name", "tu-fail-name", 0),
        )
        conn.commit()
        conn.close()
        failed = run_post(world, {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Agent",
            "session_id": "sess-fail-name",
            "cwd": str(world.project),
            "tool_use_id": "tu-fail-name",
            "tool_input": {"name": "esc-fail", "subagent_type": "general-purpose", "prompt": "x"},
            "error": "worker crashed",
        })
        runs = [row for row in base.rows(world, "agent_runs") if row.get("name") == "esc-fail"]
        state = {row["request_id"]: row["state"] for row in base.rows(world, "requests")}
        suite.check(
            "K3",
            "failed escalated worker is stored by name",
            failed.returncode == 0 and failed.stdout == ""
            and len(runs) == 1
            and runs[0]["kind"] == "escalated"
            and runs[0]["status"] == "failed"
            and runs[0]["agent_id"] == "failure:tu-fail-name"
            and state.get("req-fail-name") == "WORKER_FAILED",
            "runs=%s state=%s out=%r" % (runs, state.get("req-fail-name"), failed.stdout[:80]),
        )
        safe_id = "a" + "6" * 16
        base.arb.record_agent_result({
            "session_id": "sess-fail-name",
            "cwd": str(world.project),
            "tool_use_id": "tu-safe-name",
            "tool_input": {"name": "esc-fail"},
            "tool_response": {
                "status": "completed",
                "agentId": safe_id,
                "agentType": "file-reader",
                "resolvedModel": "claude-sonnet-5-5",
            },
        })
        kind, reason = base.verdict(base.run_gate(
            world, base.send_payload(world, "esc-fail", session_id="sess-fail-name"),
        ))
        suite.check(
            "K3",
            "one blocked name row denies resume",
            kind == "deny" and "OPUS_RESUME_DENIED" in reason,
            "kind=%s reason=%s" % (kind, reason[:160]),
        )
        judge_id = "a" + "2" * 16
        judged = run_post(world, {
            "hook_event_name": "PostToolUseFailure",
            "tool_name": "Agent",
            "session_id": "sess-fail-name",
            "cwd": str(world.project),
            "tool_use_id": "tu-judge-fail-name",
            "tool_input": {"name": "judge-fail", "subagent_type": "opus-judge"},
            "tool_response": {"agentId": judge_id},
            "error": "judge crashed",
        })
        judge_runs = [row for row in base.rows(world, "agent_runs") if row.get("name") == "judge-fail"]
        judge_kind, judge_reason = base.verdict(base.run_gate(
            world, base.send_payload(world, "judge-fail", session_id="sess-fail-name"),
        ))
        suite.check(
            "K3",
            "failed judge keeps agentId and blocks its name",
            judged.returncode == 0 and judged.stdout == ""
            and len(judge_runs) == 1
            and judge_runs[0]["agent_id"] == judge_id
            and judge_runs[0]["kind"] == "judge"
            and judge_runs[0]["status"] == "failed"
            and judge_kind == "deny" and "OPUS_RESUME_DENIED" in judge_reason,
            "runs=%s reason=%s" % (judge_runs, judge_reason[:160]),
        )

        source = POST.read_text(encoding="utf-8")
        before = len(base.rows(world, "events"))
        import importlib.util
        spec = importlib.util.spec_from_file_location("opus_arbitration_post_deadline", POST)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        origin = time.monotonic()
        calls = {"n": 0}

        def fake_monotonic():
            calls["n"] += 1
            if calls["n"] == 1:
                return origin
            return origin + 7

        saved_clock = base.arb.time.monotonic
        base.arb.time.monotonic = fake_monotonic
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Agent",
            "session_id": "sess-deadline",
            "cwd": str(world.project),
            "tool_use_id": "tu-deadline",
            "tool_input": {"subagent_type": "file-reader", "prompt": "x", "description": "d"},
            "tool_response": {
                "status": "completed",
                "agentId": "a" + "7" * 16,
                "agentType": "file-reader",
                "resolvedModel": "claude-haiku-4-5",
                "content": [{"type": "text", "text": "done"}],
            },
        }
        saved_in, saved_out = sys.stdin, sys.stdout
        sys.stdin = io.StringIO(json.dumps(payload))
        sys.stdout = io.StringIO()
        try:
            code = mod.main()
            output = sys.stdout.getvalue()
        finally:
            sys.stdin = saved_in
            sys.stdout = saved_out
            base.arb.time.monotonic = saved_clock
        after = base.rows(world, "events")
        names = " ".join(row.get("event") or "" for row in after)
        suite.check(
            "K6",
            "post deadline is 6s and records nothing once exceeded",
            "invocation(deadline=6.0)" in source
            and code == 0 and output == ""
            and len(after) == before and "post_hook_error" not in names,
            "code=%s out=%r before=%s after=%s calls=%s" % (code, output[:80], before, len(after), calls["n"]),
        )
    finally:
        world.close()


def test_auto_escalate(suite):
    world = base.World()
    try:
        registered = base.arb.register_candidate(
            session_id="sess-auto-esc",
            task_id="task-auto-esc",
            trigger="T03",
            reason_code="CONFLICTING_REQUIREMENTS",
            requester_agent_type="file-reader",
            summary="resolve",
            task_summary="resolve the conflict",
            project=str(world.project),
        )
        request = base.arb.promote_pending(registered["request"]["request_id"]) if registered.get("ok") else None
        request_id = request["request_id"] if isinstance(request, dict) else ""
        launch_kind, launch_reason = base.verdict(base.run_gate(world, base.judge_payload(
            world, request.get("packet_text") if isinstance(request, dict) else "",
            "sess-auto-esc", "judge-auto-esc", wrapped=False,
        )))
        posted = run_post(world, {
            **base.judge_result(world, request_id, "judge-auto-esc", "ESCALATE", session_id="sess-auto-esc"),
            "permission_mode": "auto",
        })
        decision = context_of(posted)
        grants = [row for row in base.rows(world, "grants") if row.get("request_id") == request_id]
        raw = grants[0].get("invocation_json") if grants else None
        suite.check(
            "AUTO",
            "auto mode escalate gives the invocation verbatim",
            launch_kind == "allow"
            and isinstance(raw, str)
            and raw in decision
            and "copy this invocation exactly" in decision
            and "ARBITRATION-GRANT request_id=" not in decision,
            "launch=%s %s text=%r" % (launch_kind, launch_reason[:80], decision[:300]),
        )
    finally:
        world.close()


def _planner_transcript(world, session_id, agent_id, model):
    path = world.sonnet_transcript.parent / session_id / "subagents" / ("agent-%s.jsonl" % agent_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    row = {"type": "assistant", "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": "ok"}]}}
    path.write_text(json.dumps(row) + "\n", encoding="utf-8")
    return path


def _finish_planner(world, session_id, tool_use_id, text, resolved, agent_id, transcript_model=None):
    payload = base._planner_call(
        world, session_id=session_id, tool_use_id="open-" + tool_use_id,
        prompt="ROUTER-TASK " + session_id + "\nPlan " + session_id,
        description="Plan " + session_id,
    )
    payload, request_id, result = base.escalate(world, payload)
    kind, reason = base.verdict(base.run_gate(world, {**payload, "tool_use_id": tool_use_id}))
    if kind != "allow":
        raise AssertionError("planner grant %s %s" % (kind, reason[:200]))
    _planner_transcript(world, session_id, agent_id, transcript_model or "claude-opus-5-5")
    posted = base.judge_result(
        world, request_id, tool_use_id, "CONTINUE",
        session_id=session_id, agent_id=agent_id, text=text, resolved_model=resolved,
        transcript=world.sonnet_transcript,
    )
    posted["tool_response"]["agentType"] = "opus-planner"
    return request_id, result, run_post(world, posted)


def test_planner_result(suite):
    import _router_plans as plan_store

    world = base.World()
    try:
        base._enable_planning(world)
        base._planner_file(world)
        plan = {
            "schema_version": 1,
            "task_id": "post-task",
            "base_plan_version": 0,
            "objective": "Ship the plan store",
            "assumptions": ["The ledger is local"],
            "invariants": ["Plans are not permissions"],
            "steps": [{
                "id": "draft",
                "depends_on": [],
                "executor_role": "main",
                "allowed_model": "main",
                "instructions": "Write the plan file",
                "acceptance_checks": ["The file parses"],
                "requires_user_approval": False,
            }],
            "risks": ["A stale write"],
            "handoff_notes": "Hand off to the next work package",
        }
        sha = plan_store.content_sha256(plan)
        before = len(base.rows(world, "grants"))
        _request, _result, posted = _finish_planner(
            world, "sess-valid", "tu-valid", json.dumps(plan), "claude-opus-5-5", "a" + "8" * 16,
        )
        text = context_of(posted)
        events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        runs = [row for row in base.rows(world, "agent_runs") if row.get("agent_id") == "a" + "8" * 16]
        expected = (
            "PLANNER_PLAN_VALID task=post-task sha256=%s. Review it, save it to "
            "~/.claude/plans/router/drafts/post-task.json and run "
            "~/.claude/hooks/bin/router-plan promote post-task <file>."
            % sha
        )
        suite.check(
            "P10",
            "a valid planner result is recorded and not promoted",
            posted.returncode == 0 and text == expected
            and "planner_output_valid" in events
            and runs and runs[-1].get("kind") == "planner"
            and not (world.home / ".claude" / "plans" / "router" / "post-task").exists()
            and len(base.rows(world, "grants")) == before + 1,
            text[:300],
        )
        suite.check(
            "P12",
            "a granted planner run is not an unarbitrated Opus run",
            "ARBITRATION_ALERT" not in text
            and "unarbitrated_opus_run" not in events
            and not any(row.get("unarbitrated") for row in runs),
            text[:200],
        )
        _request, _result, invalid = _finish_planner(
            world, "sess-invalid", "tu-invalid", "not a plan", "claude-opus-5-5", "a" + "6" * 16,
        )
        invalid_text = context_of(invalid)
        invalid_events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        suite.check(
            "P10",
            "a non-object planner result is invalid",
            invalid_text == "PLANNER_PLAN_INVALID: PLAN_NOT_OBJECT. No new planner grant; plan at Sonnet level or stop."
            and "planner_output_invalid" in invalid_events
            and len(base.rows(world, "grants")) == before + 2,
            invalid_text[:240],
        )
        _request, _result, wrong = _finish_planner(
            world, "sess-wrong", "tu-wrong", json.dumps(plan), "claude-sonnet-5-5", "a" + "4" * 16,
        )
        wrong_text = context_of(wrong)
        wrong_events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        suite.check(
            "P10",
            "the wrong planner model is rejected",
            wrong_text == "PLANNER_RESULT_REJECTED reason=wrong_model"
            and "planner_wrong_model" in wrong_events
            and len(base.rows(world, "grants")) == before + 3,
            wrong_text[:240],
        )
        _request, _result, mixed = _finish_planner(
            world, "sess-mixed", "tu-mixed", json.dumps(plan), "claude-opus-5-5", "a" + "3" * 16,
            transcript_model="claude-sonnet-5-5",
        )
        mixed_text = context_of(mixed)
        mixed_events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        suite.check(
            "P10b",
            "an accepted resolved model with a foreign transcript model is rejected",
            mixed_text == "PLANNER_RESULT_REJECTED reason=wrong_model"
            and "planner_wrong_model" in mixed_events
            and len(base.rows(world, "grants")) == before + 4,
            mixed_text[:240],
        )
    finally:
        world.close()


def _workflow_agent_post(world, session_id, agent_id, transcript, tool_use_id, **response_extra):
    posted = base.judge_result(
        world, "req-unused", tool_use_id, "CONTINUE",
        session_id=session_id, agent_id=agent_id, text="{}",
        resolved_model="claude-opus-5-5", transcript=transcript,
    )
    posted["tool_response"]["agentType"] = "opus-planner"
    posted["tool_response"].update(response_extra)
    return posted


def test_workflow_control_lineage(suite):
    """A workflow planner is skipped without a ledger row. A main-session planner is not."""
    import _router_plans as plan_store

    world = base.World()
    try:
        base._enable_planning(world)
        base._planner_file(world)
        plan = {
            "schema_version": 1,
            "task_id": "lineage-task",
            "base_plan_version": 0,
            "objective": "Ship the plan store",
            "assumptions": ["The ledger is local"],
            "invariants": ["Plans are not permissions"],
            "steps": [{
                "id": "draft",
                "depends_on": [],
                "executor_role": "main",
                "allowed_model": "main",
                "instructions": "Write the plan file",
                "acceptance_checks": ["The file parses"],
                "requires_user_approval": False,
            }],
            "risks": ["A stale write"],
            "handoff_notes": "Hand off to the next work package",
        }
        sha = plan_store.content_sha256(plan)
        _request, _result, posted = _finish_planner(
            world, "sess-main-plan", "tu-main-plan", json.dumps(plan),
            "claude-opus-5-5", "a" + "7" * 16,
        )
        text = context_of(posted)
        suite.check(
            "P13",
            "a main-session planner result is still ingested",
            posted.returncode == 0 and text.startswith("PLANNER_PLAN_VALID task=lineage-task sha256=%s" % sha),
            text[:300],
        )

        session_id = "sess-missing-row"
        agent_id = "a" + "9" * 16
        transcript = world.home / ".claude" / "projects" / "demo" / "main.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        if not transcript.exists():
            transcript.write_text("{}\n", encoding="utf-8")
        worker = (
            transcript.parent / session_id / "subagents" / "workflows" / "wf_lineage"
            / ("agent-%s.jsonl" % agent_id)
        )
        worker.parent.mkdir(parents=True, exist_ok=True)
        worker.write_text("{}\n", encoding="utf-8")
        missing = run_post(world, _workflow_agent_post(
            world, session_id, agent_id, transcript, "tu-missing-row",
        ))
        parent_id = "a" + "2" * 16
        parent = run_post(world, _workflow_agent_post(
            world, session_id, parent_id, world.sonnet_transcript, "tu-workflow-parent",
            workflow={"runId": "wf_parent"},
        ))
        events = [
            json.loads(line)
            for line in (
                world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl"
            ).read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        denied = [
            row.get("agent_id") for row in events
            if row.get("event") == "workflow_control_agent_denied"
        ]
        skipped = {agent_id, parent_id}
        opus = [
            row for row in events
            if row.get("event") == "unarbitrated_opus_run"
            and (row.get("agent_id") in skipped or row.get("agentId") in skipped)
        ]
        runs = [
            row for row in base.rows(world, "agent_runs")
            if row.get("agent_id") in (agent_id, parent_id)
        ]
        suite.check(
            "P13",
            "a workflow planner with no ledger row is skipped",
            missing.returncode == 0 and missing.stdout == ""
            and parent.returncode == 0 and parent.stdout == ""
            and denied.count(agent_id) == 1
            and denied.count(parent_id) == 1
            and opus == []
            and runs == [],
            "missing=%r parent=%r denied=%s opus=%s runs=%s" % (
                missing.stdout[:160], parent.stdout[:160], denied, opus, runs,
            ),
        )
    finally:
        world.close()


def test_stage_result(suite):
    world = base.World()
    try:
        task_id = "stage-task"
        session_id = "sess-stage"
        version = base._publish_plan(session_id, task_id)["version"]
        agent_id = "a" + "5" * 16
        ready = base._reserve_worker(
            world, session_id, task_id, version, "draft", "wf-stage", "prompt-stage", agent_id,
        )
        posted = run_post(world, {
            "hook_event_name": "PostToolUse",
            "tool_name": "Workflow",
            "session_id": session_id,
            "cwd": str(world.project),
            "tool_use_id": "wf-stage",
            "tool_response": {"runId": "run-77", "taskId": "remote", "workflowName": "stage"},
        })
        import _opus_arbitration as arb

        completed = {
            "schema_version": 1,
            "task_id": task_id,
            "status": "COMPLETED",
            "reason_code": "WORKER_REQUEST",
        }
        registered = arb.register_workflow_candidate({
            "session_id": session_id,
            "agent_id": agent_id,
            "cwd": str(world.project),
            "last_assistant_message": json.dumps(completed),
        }, "claude-sonnet-5-5")
        during = base._stage_rows(world, task_id, "draft")
        finished = arb.stage_finish(task_id, version, "draft", "completed")
        after = base._stage_rows(world, task_id, "draft")
        suite.check(
            "R10",
            "a workflow result records the run and only stage finish completes it",
            ready and posted.returncode == 0 and registered is None
            and during and during[0]["status"] == "started" and during[0]["run_id"] == "run-77"
            and finished is True and after[0]["status"] == "completed",
            "during=%s after=%s" % (during, after),
        )
    finally:
        world.close()


def test_background_judge_handoff(suite):
    world = base.World()
    try:
        payload = base.agent_payload(
            world, model="opus", session_id="sess-stop-cont",
            description="stop continue", prompt="background continue",
        )
        launched = launch_judge(world, payload)
        agent_id = "a" + "a" * 16
        run_post(world, base.judge_result(
            world, launched["request_id"], launched["tool_use_id"], "CONTINUE",
            session_id="sess-stop-cont", agent_id=agent_id, async_launched=True,
        ))
        records, _text = base.handback_records(launched["request_id"], "CONTINUE")
        path = base.write_subagent_transcript(world, "sess-stop-cont", agent_id, records)
        posted = run_post(world, base.subagent_stop(
            world, "sess-stop-cont", agent_id, agent_transcript_path=path,
        ))
        text = context_of(posted)
        state = base.arb.show_request(launched["request_id"])["state"]
        grants = [row for row in base.rows(world, "grants") if row.get("request_id") == launched["request_id"]]
        suite.check(
            "BG",
            "SubagentStop handback CONTINUE emits the decision and no grant",
            posted.returncode == 0
            and "decision=CONTINUE" in text
            and state == "JUDGED_CONTINUE"
            and grants == [],
            "state=%s text=%r grants=%s" % (state, text[:240], grants),
        )

        esc_payload = base.agent_payload(
            world, model="opus", session_id="sess-stop-esc",
            description="stop escalate", prompt="background escalate",
        )
        esc_launched = launch_judge(world, esc_payload)
        esc_agent = "a" + "b" * 16
        run_post(world, base.judge_result(
            world, esc_launched["request_id"], esc_launched["tool_use_id"], "ESCALATE",
            session_id="sess-stop-esc", agent_id=esc_agent, async_launched=True,
        ))
        esc_records, _esc_text = base.handback_records(esc_launched["request_id"], "ESCALATE")
        esc_path = base.write_subagent_transcript(world, "sess-stop-esc", esc_agent, esc_records)
        esc_posted = run_post(world, base.subagent_stop(
            world, "sess-stop-esc", esc_agent, agent_transcript_path=esc_path,
        ))
        esc_text = context_of(esc_posted)
        allowed = base.run_gate(world, {**esc_payload, "tool_use_id": "stop-reissue-1"})
        kind, reason = base.verdict(allowed)
        again = base.run_gate(world, {**esc_payload, "tool_use_id": "stop-reissue-2"})
        again_kind, again_reason = base.verdict(again)
        suite.check(
            "BG",
            "SubagentStop ESCALATE grants once and allows the re-issued original call",
            esc_posted.returncode == 0
            and "decision=ESCALATE" in esc_text
            and kind == "allow" and allowed.stdout == ""
            and again_kind == "deny",
            "text=%r first=%s second=%s %s" % (esc_text[:200], kind, again_kind, again_reason[:120]),
        )

        fall_payload = base.agent_payload(
            world, model="opus", session_id="sess-stop-fall",
            description="stop fallback", prompt="background fallback",
        )
        fall_launched = launch_judge(world, fall_payload)
        fall_agent = "a" + "c" * 16
        run_post(world, base.judge_result(
            world, fall_launched["request_id"], fall_launched["tool_use_id"], "CONTINUE",
            session_id="sess-stop-fall", agent_id=fall_agent, async_launched=True,
        ))
        fall_records, fall_text = base.last_message_records(fall_launched["request_id"], "CONTINUE")
        fall_path = base.write_subagent_transcript(world, "sess-stop-fall", fall_agent, fall_records)
        fall_posted = run_post(world, base.subagent_stop(
            world, "sess-stop-fall", fall_agent,
            last_assistant_message=fall_text,
            agent_transcript_path=fall_path,
        ))
        suite.check(
            "BG",
            "SubagentStop last-message fallback parses CONTINUE",
            fall_posted.returncode == 0
            and "decision=CONTINUE" in context_of(fall_posted)
            and base.arb.show_request(fall_launched["request_id"])["state"] == "JUDGED_CONTINUE",
            context_of(fall_posted)[:240],
        )

        mis_payload = base.agent_payload(
            world, model="opus", session_id="sess-stop-mis",
            description="stop mismatch", prompt="background mismatch",
        )
        mis_launched = launch_judge(world, mis_payload)
        mis_agent = "a" + "d" * 16
        run_post(world, base.judge_result(
            world, mis_launched["request_id"], mis_launched["tool_use_id"], "CONTINUE",
            session_id="sess-stop-mis", agent_id=mis_agent, async_launched=True,
        ))
        wrong = json.dumps(base.decision_body("esc-wrongwrongwrong", "CONTINUE"), separators=(",", ":"))
        mis_posted = run_post(world, base.subagent_stop(
            world, "sess-stop-mis", mis_agent, last_assistant_message=wrong,
        ))
        mis_text = context_of(mis_posted)
        mis_state = base.arb.show_request(mis_launched["request_id"])["state"]
        suite.check(
            "BG",
            "SubagentStop request_id mismatch fail-closes",
            mis_posted.returncode == 0
            and "ARBITRATION_FAILED" in mis_text
            and "reason=judge_incomplete" in mis_text
            and mis_state == "FAILED_CLOSED",
            "state=%s text=%r" % (mis_state, mis_text[:240]),
        )

        to_payload = base.agent_payload(
            world, model="opus", session_id="sess-stop-to",
            description="stop timeout", prompt="background timeout",
        )
        to_launched = launch_judge(world, to_payload)
        to_agent = "a" + "e" * 16
        run_post(world, base.judge_result(
            world, to_launched["request_id"], to_launched["tool_use_id"], "CONTINUE",
            session_id="sess-stop-to", agent_id=to_agent, async_launched=True,
        ))
        db = world.home / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
        conn = sqlite3.connect(db)
        aged = time.time() - (base.arb.JUDGE_BACKGROUND_TIMEOUT_S + 30)
        conn.execute(
            "UPDATE requests SET created=?, updated=? WHERE request_id=?",
            (aged, aged, to_launched["request_id"]),
        )
        conn.commit()
        conn.close()
        to_posted = run_post(world, base.subagent_stop(
            world, "sess-stop-to", to_agent, last_assistant_message="still running",
        ))
        to_text = context_of(to_posted)
        to_state = base.arb.show_request(to_launched["request_id"])["state"]
        suite.check(
            "BG",
            "SubagentStop sweep times out a stale background judge",
            to_posted.returncode == 0
            and to_state == "FAILED_CLOSED"
            and base.arb.show_request(to_launched["request_id"])["decision"] == "judge_incomplete"
            and "ARBITRATION_FAILED" in to_text
            and "reason=judge_incomplete" in to_text,
            "state=%s text=%r" % (to_state, to_text[:240]),
        )
    finally:
        world.close()


def test_replay_esc_aac2f8b8_background_judge(suite):
    world = base.World()
    try:
        payload = base.agent_payload(
            world, model="opus", session_id="sess-replay-esc",
            description="Review PR #2 read-only", prompt="Review PR #2 read-only",
        )
        launched = launch_judge(world, payload)
        agent_id = base.REPLAY_FIXTURE_AGENT_ID
        pending_posted = run_post(world, base.judge_result(
            world, launched["request_id"], launched["tool_use_id"], "CONTINUE",
            session_id="sess-replay-esc", agent_id=agent_id, async_launched=True,
        ))
        pending_text = context_of(pending_posted)
        pending_state = base.arb.show_request(launched["request_id"])["state"]
        pending_events = base.events_blob(world)
        suite.check(
            "BG",
            "replay PostToolUse async_launched emits ARBITRATION_PENDING",
            pending_posted.returncode == 0
            and pending_state == "JUDGE_RUNNING"
            and base.arb.show_request(launched["request_id"]).get("judge_agent_id") == agent_id
            and "ARBITRATION_PENDING" in pending_text
            and launched["request_id"] in pending_text
            and "Wait for its completion notification" in pending_text
            and "judge_backgrounded" in pending_events
            and "judge_incomplete" not in pending_events
            and "ARBITRATION_FAILED" not in pending_text,
            "state=%s text=%r" % (pending_state, pending_text[:240]),
        )

        denied = []
        for index in range(3):
            records, _text = base.handback_records(
                launched["request_id"], "CONTINUE", delivered=False,
                tool_use_id="hb-den-%s" % index,
            )
            denied.extend(records)
        path = base.write_subagent_transcript(world, "sess-replay-esc", agent_id, denied)
        posted = run_post(world, base.subagent_stop(
            world, "sess-replay-esc", agent_id,
            last_assistant_message=base.replay_decision_text(launched["request_id"]),
            agent_transcript_path=path,
        ))
        text = context_of(posted)
        state = base.arb.show_request(launched["request_id"])["state"]
        grants = [row for row in base.rows(world, "grants") if row.get("request_id") == launched["request_id"]]
        events = base.events_blob(world)
        suite.check(
            "BG",
            "replay SubagentStop CONTINUE tells the main session not to use Opus",
            posted.returncode == 0
            and state == "JUDGED_CONTINUE"
            and grants == []
            and "ARBITRATION_DECISION" in text
            and "decision=CONTINUE" in text
            and "Do not use Opus" in text
            and "judge_decided" in events
            and "judge_incomplete" not in events,
            "state=%s text=%r grants=%s" % (state, text[:240], grants),
        )

        fall_payload = base.agent_payload(
            world, model="opus", session_id="sess-replay-fall",
            description="Review PR #2 read-only", prompt="Review PR #2 read-only",
        )
        fall_launched = launch_judge(world, fall_payload)
        fall_agent = "a" + "c" * 16
        run_post(world, base.judge_result(
            world, fall_launched["request_id"], fall_launched["tool_use_id"], "CONTINUE",
            session_id="sess-replay-fall", agent_id=fall_agent, async_launched=True,
        ))
        fall_path = (
            world.home / ".claude" / "projects" / "demo" / "sess-replay-fall" / "subagents"
            / ("agent-%s.jsonl" % fall_agent)
        )
        fall_path.parent.mkdir(parents=True, exist_ok=True)
        fall_path.write_text(
            base.replay_fallback_transcript(fall_launched["request_id"]), encoding="utf-8",
        )
        fall_posted = run_post(world, base.subagent_stop(
            world, "sess-replay-fall", fall_agent, agent_transcript_path=fall_path,
        ))
        suite.check(
            "BG",
            "replay agent_transcript_path fallback emits CONTINUE",
            fall_posted.returncode == 0
            and "decision=CONTINUE" in context_of(fall_posted)
            and "Do not use Opus" in context_of(fall_posted)
            and base.arb.show_request(fall_launched["request_id"])["state"] == "JUDGED_CONTINUE",
            context_of(fall_posted)[:240],
        )
    finally:
        world.close()


def test_handback_ingest_race(suite):
    world = base.World()
    try:
        payload = base.agent_payload(
            world, model="opus", session_id="sess-hb-cont",
            description="handback continue", prompt="handback continue work",
        )
        launched = launch_judge(world, payload)
        agent_id = "a" + "a" * 16
        run_post(world, base.judge_result(
            world, launched["request_id"], launched["tool_use_id"], "CONTINUE",
            session_id="sess-hb-cont", agent_id=agent_id, async_launched=True,
        ))
        posted = run_post(world, base.handback_post(
            world, "sess-hb-cont", agent_id, launched["request_id"], "CONTINUE",
        ))
        text = context_of(posted)
        state = base.arb.show_request(launched["request_id"])["state"]
        grants = [row for row in base.rows(world, "grants") if row.get("request_id") == launched["request_id"]]
        events = base.events_blob(world)
        suite.check(
            "HB",
            "PostToolUse SubagentHandback CONTINUE emits the decision and no grant",
            posted.returncode == 0
            and "decision=CONTINUE" in text
            and state == "JUDGED_CONTINUE"
            and grants == []
            and "judge_decided" in events,
            "state=%s text=%r grants=%s" % (state, text[:240], grants),
        )
        stop_posted = run_post(world, base.subagent_stop(
            world, "sess-hb-cont", agent_id,
        ))
        suite.check(
            "HB",
            "SubagentStop after handback CONTINUE emits nothing and does not fail-close",
            stop_posted.returncode == 0
            and context_of(stop_posted) == ""
            and base.arb.show_request(launched["request_id"])["state"] == "JUDGED_CONTINUE"
            and "judge_incomplete" not in base.events_blob(world),
            "state=%s text=%r" % (
                base.arb.show_request(launched["request_id"])["state"],
                context_of(stop_posted)[:200],
            ),
        )

        esc_payload = base.agent_payload(
            world, model="opus", session_id="sess-hb-esc",
            description="handback escalate", prompt="handback escalate work",
        )
        esc_launched = launch_judge(world, esc_payload)
        esc_agent = "a" + "b" * 16
        run_post(world, base.judge_result(
            world, esc_launched["request_id"], esc_launched["tool_use_id"], "ESCALATE",
            session_id="sess-hb-esc", agent_id=esc_agent, async_launched=True,
        ))
        esc_posted = run_post(world, base.handback_post(
            world, "sess-hb-esc", esc_agent, esc_launched["request_id"], "ESCALATE",
        ))
        allowed = base.run_gate(world, {**esc_payload, "tool_use_id": "hb-reissue-1"})
        kind, reason = base.verdict(allowed)
        again = base.run_gate(world, {**esc_payload, "tool_use_id": "hb-reissue-2"})
        again_kind, again_reason = base.verdict(again)
        stop_esc = run_post(world, base.subagent_stop(world, "sess-hb-esc", esc_agent))
        suite.check(
            "HB",
            "PostToolUse SubagentHandback ESCALATE grants once; SubagentStop is a no-op",
            esc_posted.returncode == 0
            and "decision=ESCALATE" in context_of(esc_posted)
            and kind == "allow" and allowed.stdout == ""
            and again_kind == "deny"
            and stop_esc.returncode == 0
            and context_of(stop_esc) == ""
            and "judge_incomplete" not in base.events_blob(world),
            "text=%r first=%s second=%s stop=%r" % (
                context_of(esc_posted)[:200], kind, again_kind, context_of(stop_esc)[:120],
            ),
        )

        delay_payload = base.agent_payload(
            world, model="opus", session_id="sess-hb-delay",
            description="handback delay", prompt="handback delayed result",
        )
        delay_launched = launch_judge(world, delay_payload)
        delay_agent = "a" + "c" * 16
        run_post(world, base.judge_result(
            world, delay_launched["request_id"], delay_launched["tool_use_id"], "CONTINUE",
            session_id="sess-hb-delay", agent_id=delay_agent, async_launched=True,
        ))
        records, _text = base.handback_records(delay_launched["request_id"], "CONTINUE")
        base.write_subagent_transcript(world, "sess-hb-delay", delay_agent, records[:1])

        def write_result():
            time.sleep(0.3)
            base.write_subagent_transcript(world, "sess-hb-delay", delay_agent, records)

        writer = threading.Thread(target=write_result)
        writer.start()
        delay_posted = run_post(world, base.subagent_stop(
            world, "sess-hb-delay", delay_agent,
        ))
        writer.join(2)
        suite.check(
            "HB",
            "SubagentStop waits for a late-flushed handback tool_result",
            delay_posted.returncode == 0
            and "decision=CONTINUE" in context_of(delay_posted)
            and base.arb.show_request(delay_launched["request_id"])["state"] == "JUDGED_CONTINUE"
            and "judge_incomplete" not in base.events_blob(world),
            context_of(delay_posted)[:240],
        )

        shape_payload = base.agent_payload(
            world, model="opus", session_id="sess-hb-shape",
            description="handback shape", prompt="handback real shape",
        )
        shape_launched = launch_judge(world, shape_payload)
        shape_agent = "a" + "d" * 16
        run_post(world, base.judge_result(
            world, shape_launched["request_id"], shape_launched["tool_use_id"], "CONTINUE",
            session_id="sess-hb-shape", agent_id=shape_agent, async_launched=True,
        ))
        shape_path = (
            world.home / ".claude" / "projects" / "demo" / "sess-hb-shape" / "subagents"
            / ("agent-%s.jsonl" % shape_agent)
        )
        shape_path.parent.mkdir(parents=True, exist_ok=True)
        shape_path.write_text(
            base.replay_handback_transcript(shape_launched["request_id"]), encoding="utf-8",
        )
        shape_posted = run_post(world, base.subagent_stop(
            world, "sess-hb-shape", shape_agent, agent_transcript_path=shape_path,
        ))
        suite.check(
            "HB",
            "real tool_use-only handback with list tool_result content emits CONTINUE",
            shape_posted.returncode == 0
            and "decision=CONTINUE" in context_of(shape_posted)
            and base.arb.show_request(shape_launched["request_id"])["state"] == "JUDGED_CONTINUE",
            context_of(shape_posted)[:240],
        )

        mis_payload = base.agent_payload(
            world, model="opus", session_id="sess-hb-mis",
            description="handback mismatch", prompt="handback mismatch work",
        )
        mis_launched = launch_judge(world, mis_payload)
        mis_agent = "a" + "e" * 16
        run_post(world, base.judge_result(
            world, mis_launched["request_id"], mis_launched["tool_use_id"], "CONTINUE",
            session_id="sess-hb-mis", agent_id=mis_agent, async_launched=True,
        ))
        wrong = json.dumps(base.decision_body("esc-wrongwrongwrong", "CONTINUE"), separators=(",", ":"))
        mis_posted = run_post(world, base.handback_post(
            world, "sess-hb-mis", mis_agent, mis_launched["request_id"], "CONTINUE",
            message=wrong,
        ))
        mis_text = context_of(mis_posted)
        mis_state = base.arb.show_request(mis_launched["request_id"])["state"]
        mis_events = base.events_blob(world)
        suite.check(
            "HB",
            "handback request_id mismatch fail-closes with background_ingest_detail",
            mis_posted.returncode == 0
            and "ARBITRATION_FAILED" in mis_text
            and "reason=judge_incomplete" in mis_text
            and mis_state == "FAILED_CLOSED"
            and "background_ingest_detail" in mis_events
            and '"source":"handback_posttool"' in mis_events
            and '"request_id_match":false' in mis_events,
            "state=%s text=%r" % (mis_state, mis_text[:240]),
        )
    finally:
        world.close()

    ordinary_world = base.World()
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "opus_post_ordinary_handback", POST,
        )
        post = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(post)
        post.arb = base.arb
        saved = base.arb.load_policy

        def boom():
            raise RuntimeError("broken policy loader")

        base.arb.load_policy = boom
        try:
            payload = base.handback_post(
                ordinary_world, "sess-hb-ord", "a" + "1" * 16, "esc-ordinaryordinary",
                "CONTINUE", agent_type="general-purpose",
            )
            buf = io.StringIO()
            import contextlib
            with contextlib.redirect_stdout(buf):
                code = post._handle(payload)
        finally:
            base.arb.load_policy = saved
        db = ordinary_world.home / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
        events = ordinary_world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl"
        suite.check(
            "HB",
            "ordinary SubagentHandback with broken policy loader is a no-op",
            code == 0
            and buf.getvalue() == ""
            and not db.exists()
            and not events.exists(),
            "exit=%s stdout=%r db=%s events=%s" % (
                code, buf.getvalue()[:200], db.exists(), events.exists(),
            ),
        )
    finally:
        ordinary_world.close()


def test_ordinary_subagent_stop_broken_policy(suite):
    world = base.World()
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "opus_post_ordinary_stop", POST,
        )
        post = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(post)
        post.arb = base.arb
        saved = base.arb.load_policy

        def boom():
            raise RuntimeError("broken policy loader")

        base.arb.load_policy = boom
        try:
            payload = base.subagent_stop(
                world, "sess-ordinary-stop", "a" + "1" * 16, agent_type="general-purpose",
            )
            buf = io.StringIO()
            import contextlib
            with contextlib.redirect_stdout(buf):
                code = post._handle(payload)
        finally:
            base.arb.load_policy = saved
        db = world.home / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
        events = world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl"
        suite.check(
            "BG",
            "ordinary SubagentStop with broken policy loader is a no-op",
            code == 0
            and buf.getvalue() == ""
            and not db.exists()
            and not events.exists(),
            "exit=%s stdout=%r db=%s events=%s" % (
                code, buf.getvalue()[:200], db.exists(), events.exists(),
            ),
        )
    finally:
        world.close()


def main():
    suite = base.Suite()
    test_decisions(suite)
    test_background_judge_handoff(suite)
    test_replay_esc_aac2f8b8_background_judge(suite)
    test_handback_ingest_race(suite)
    test_ordinary_subagent_stop_broken_policy(suite)
    test_retry_wording(suite)
    test_general_purpose_footer(suite)
    test_import_failure(suite)
    test_composed(suite)
    test_cursor_run(suite)
    test_judge_file(suite)
    test_worker_writes(suite)
    test_failure_and_bash(suite)
    test_session_cost(suite)
    test_updated_input_observed(suite)
    test_unarbitrated_alert(suite)
    test_failed_names_and_deadline(suite)
    test_auto_escalate(suite)
    test_planner_result(suite)
    test_workflow_control_lineage(suite)
    test_stage_result(suite)
    suite.check(
        "REF",
        "gate output never contains permissionDecision allow",
        not any(base._records_allow(text) for text in base.GATE_STDOUTS),
        "outputs=%s" % len(base.GATE_STDOUTS),
    )
    print("Tally: %s passed, %s failed" % (suite.passed, suite.failed))
    return 0 if suite.failed == 0 and suite.passed > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
