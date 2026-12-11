#!/usr/bin/env python3
"""Subprocess tests for the workflow worker guard."""

import json
import stat
import subprocess
import sys
import time
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import test_opus_arbitration as base

GUARD = ROOT / "opus-workflow-guard.py"
POST = ROOT / "opus-arbitration-post.py"
WF = base.FIXTURES / "workflow"
DELEGATION = (
    "WORKFLOW_WORKER_NO_DELEGATION; report NEEDS_JUDGMENT in your status footer instead, "
    "and the main session will arbitrate. When a checkpoint shows the plan is wrong, "
    "report NEEDS_JUDGMENT with reason_code PLAN_REVISION_REQUIRED, the stage_id, a narrow "
    "unresolved_question and evidence_refs, then stop. Do not delegate."
)


def _control_reason(agent_type):
    return (
        "WORKFLOW_CONTROL_AGENT_DENIED agent_type=%s: "
        "planner and judge run only through arbitration from the main session."
        % agent_type
    )


def _events(world):
    path = world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl"
    if not path.exists():
        return []
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def run_guard(world, payload, extra=None):
    return subprocess.run(
        [sys.executable, str(GUARD)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        text=True,
        capture_output=True,
        env=world.env(extra),
        cwd=str(world.project),
        timeout=30,
        check=False,
    )


def run_post(world, payload):
    return subprocess.run(
        [sys.executable, str(POST)],
        input=payload if isinstance(payload, str) else json.dumps(payload),
        text=True,
        capture_output=True,
        env=world.env(),
        cwd=str(world.project),
        timeout=30,
        check=False,
    )


def load_workflow(name):
    return json.loads((WF / name).read_text(encoding="utf-8"))


def write_transcript(world, session_id, agent_id, model_id=None, fallback=None, query_source=None):
    folder = world.home / ".claude" / "projects" / "demo" / session_id / "subagents" / "workflows" / "wf_1"
    folder.mkdir(parents=True, exist_ok=True)
    lines = [json.dumps({"type": "system", "content": "boot"})]
    if query_source:
        lines.append(json.dumps({
            "type": "api-request",
            "querySource": "agent:custom:%s" % query_source,
        }))
    if model_id:
        lines.append(json.dumps({
            "type": "attachment",
            "attachment": {
                "type": "model",
                "identity": {"modelId": model_id, "marketingName": model_id},
            },
        }))
    if fallback:
        lines.append(json.dumps({
            "type": "system",
            "content": "The exact model ID is %s" % fallback,
        }))
    lines.append("{" + ("x" * 4000))
    path = folder / ("agent-%s.jsonl" % agent_id)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    transcript = world.home / ".claude" / "projects" / "demo" / "main.jsonl"
    transcript.parent.mkdir(parents=True, exist_ok=True)
    if not transcript.exists():
        transcript.write_text("{}\n", encoding="utf-8")
    return transcript, path


def worker_read(world, session_id, agent_id, transcript, prompt_id):
    payload = load_workflow("20261105T043809.971209Z-PreToolUse-Read.json")
    payload["session_id"] = session_id
    payload["cwd"] = str(world.project)
    payload["transcript_path"] = str(transcript)
    payload["agent_id"] = agent_id
    payload["prompt_id"] = prompt_id
    payload["tool_use_id"] = "read-" + agent_id
    return payload


def write_spawn(world, session_id, agent_id):
    folder = world.home / ".claude" / "logs" / "opus-arbitration" / "mod"
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / ("spawns-%s.jsonl" % session_id)
    line = json.dumps({
        "session_id": session_id,
        "runId": "wf_1",
        "agentIndex": 1,
        "agentId": agent_id,
        "model_requested": None,
        "model_forced": "sonnet",
        "ts": "2026-11-05T00:00:00Z",
    })
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def launch_workflow(world, session_id, prompt_id):
    payload = load_workflow("20261105T043808.278093Z-PreToolUse-Workflow.json")
    payload["cwd"] = str(world.project)
    payload["transcript_path"] = str(world.sonnet_transcript)
    payload["session_id"] = session_id
    payload["prompt_id"] = prompt_id
    payload["tool_use_id"] = "launch-" + session_id
    base._plant_guard_attest(world, session_id, payload["tool_use_id"])
    proc = base.run_gate(world, payload)
    kind, reason = base.verdict(proc)
    if kind != "allow":
        raise AssertionError("workflow launch %s %s" % (kind, reason[:200]))


def start_worker(world, session_id, agent_id, prompt_id, transcript, extra=None, log=True, agent_type=None):
    if log:
        write_spawn(world, session_id, agent_id)
    payload = load_workflow("20261105T043808.357244Z-SubagentStart-none.json")
    payload["session_id"] = session_id
    payload["cwd"] = str(world.project)
    payload["transcript_path"] = str(transcript)
    payload["agent_id"] = agent_id
    payload["prompt_id"] = prompt_id
    if agent_type:
        payload["agent_type"] = agent_type
    return run_guard(world, payload, extra)


def test_guard(suite):
    world = base.World()
    try:
        ordinary = run_guard(world, {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "session_id": "sess-ordinary",
            "tool_use_id": "ordinary",
        })
        suite.check(
            "WG",
            "non-worker payload prints nothing",
            ordinary.returncode == 0 and ordinary.stdout == "",
            "code=%s stdout=%r" % (ordinary.returncode, ordinary.stdout[:120]),
        )
        started = time.perf_counter()
        runs = 200
        for index in range(runs):
            proc = run_guard(world, {
                "hook_event_name": "PreToolUse",
                "tool_name": "Bash",
                "session_id": "sess-fast",
                "tool_use_id": "fast-%s" % index,
            })
            if proc.returncode != 0 or proc.stdout != "":
                suite.check("WG", "fast path stays quiet", False, proc.stdout[:80])
                break
        else:
            mean_ms = (time.perf_counter() - started) * 1000.0 / runs
            suite.check(
                "WG",
                "fast path mean stays under 30 ms",
                mean_ms < 30,
                "mean_ms=%.2f" % mean_ms,
            )
        attest_call = load_workflow("20261105T043808.278093Z-PreToolUse-Workflow.json")
        attest_call["cwd"] = str(world.project)
        attest_call["transcript_path"] = str(world.sonnet_transcript)
        attest_call["session_id"] = "sess-attest"
        attest_call["tool_use_id"] = "tu-attest"
        attest_written = run_guard(world, attest_call)
        attest_path = world.home / ".claude" / "logs" / "opus-arbitration" / "guard" / "attest-sess-attest-tu-attest"
        attest_mode = stat.S_IMODE(attest_path.stat().st_mode) if attest_path.exists() else None
        suite.check(
            "WG",
            "main-thread Workflow writes the guard attestation",
            attest_written.returncode == 0
            and attest_path.is_file()
            and not attest_path.is_symlink()
            and attest_mode == 0o600,
            "code=%s mode=%s" % (attest_written.returncode, attest_mode),
        )
        broken = run_guard(world, "{not-json workflow-subagent")
        suite.check(
            "WG",
            "malformed workflow-subagent json exits 2",
            broken.returncode == 2,
            "code=%s" % broken.returncode,
        )

        session_id = "sess-guard"
        prompt_id = "prompt-guard"
        launch_workflow(world, session_id, prompt_id)
        sonnet_id = "a6e7c6dc16ef9330e"
        transcript, sonnet_path = write_transcript(world, session_id, sonnet_id, "claude-sonnet-5-5")
        started_worker = start_worker(world, session_id, sonnet_id, prompt_id, transcript)
        read = run_guard(world, worker_read(world, session_id, sonnet_id, transcript, prompt_id))
        suite.check(
            "WG",
            "sonnet worker read allows",
            started_worker.returncode == 0 and started_worker.stdout == ""
            and read.returncode == 0 and read.stdout == "",
            "start=%s read=%s %s" % (started_worker.returncode, read.returncode, read.stdout[:160]),
        )
        sonnet_path.write_text(
            json.dumps({
                "type": "attachment",
                "attachment": {"type": "model", "identity": {"modelId": "claude-opus-5-5"}},
            }) + "\n",
            encoding="utf-8",
        )
        cached = run_guard(world, worker_read(world, session_id, sonnet_id, transcript, prompt_id))
        suite.check(
            "WG",
            "cached sonnet family skips a later opus transcript",
            cached.returncode == 0 and cached.stdout == "",
            cached.stdout[:160],
        )

        opus_id = "a2cde9c0a464df578"
        _opus_transcript, _opus_path = write_transcript(world, session_id, opus_id, "claude-opus-5-5")
        start_worker(world, session_id, opus_id, prompt_id, transcript)
        denied = run_guard(world, worker_read(world, session_id, opus_id, transcript, prompt_id))
        events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        kind, reason = base.verdict(denied)
        suite.check(
            "WG",
            "opus worker read denies and records the event",
            kind == "deny" and reason == "WORKFLOW_WORKER_MODEL_DENIED model=claude-opus-5-5"
            and "unarbitrated_opus_run" in events,
            reason[:200],
        )
        missing_id = "a1234567890abcde1"
        start_worker(world, session_id, missing_id, prompt_id, transcript)
        missing = run_guard(world, worker_read(world, session_id, missing_id, transcript, prompt_id))
        kind, reason = base.verdict(missing)
        suite.check(
            "WG",
            "missing worker transcript denies",
            kind == "deny" and reason == "WORKFLOW_WORKER_MODEL_DENIED model=unknown",
            reason[:200],
        )
        haiku_id = "a1234567890abcde2"
        write_transcript(world, session_id, haiku_id, fallback="claude-haiku-5-5")
        start_worker(world, session_id, haiku_id, prompt_id, transcript)
        haiku = run_guard(world, worker_read(world, session_id, haiku_id, transcript, prompt_id))
        suite.check(
            "WG",
            "system model-id fallback allows haiku",
            haiku.returncode == 0 and haiku.stdout == "",
            haiku.stdout[:160],
        )

        agent_call = worker_read(world, session_id, sonnet_id, transcript, prompt_id)
        agent_call["tool_name"] = "Agent"
        agent_call["tool_input"] = {"prompt": "go", "description": "go", "subagent_type": "general-purpose"}
        kind, reason = base.verdict(run_guard(world, agent_call))
        suite.check(
            "WG",
            "worker agent call denies",
            kind == "deny" and reason == DELEGATION,
            reason[:200],
        )

        tight = {"CLAUDE_ROUTING_WORKFLOW_MAX_WORKERS": "1"}
        cap_session = "sess-cap-workers"
        launch_workflow(world, cap_session, prompt_id)
        first_id = "a1234567890abcde3"
        second_id = "a1234567890abcde4"
        write_transcript(world, cap_session, first_id, "claude-sonnet-5-5")
        write_transcript(world, cap_session, second_id, "claude-sonnet-5-5")
        start_worker(world, cap_session, first_id, prompt_id, transcript, tight)
        start_worker(world, cap_session, second_id, prompt_id, transcript, tight)
        over = run_guard(
            world,
            worker_read(world, cap_session, second_id, transcript, prompt_id),
            tight,
        )
        kind, reason = base.verdict(over)
        suite.check(
            "WG",
            "over-cap worker denies",
            kind == "deny" and reason == "WORKFLOW_FANOUT_CAP",
            reason[:200],
        )

        stray_id = "a1234567890abcde5"
        stray_session = "sess-untracked"
        write_transcript(world, stray_session, stray_id, "claude-sonnet-5-5")
        start_worker(world, stray_session, stray_id, "no-such-prompt", transcript)
        stray = run_guard(world, worker_read(world, stray_session, stray_id, transcript, "no-such-prompt"))
        kind, reason = base.verdict(stray)
        suite.check(
            "WG",
            "untracked worker denies",
            kind == "deny" and reason == "WORKFLOW_UNTRACKED",
            reason[:200],
        )

        bypass_session = "sess-bypass"
        bypass_id = "a1234567890abcde7"
        launch_workflow(world, bypass_session, prompt_id)
        write_transcript(world, bypass_session, bypass_id, "claude-sonnet-5-5")
        start_worker(world, bypass_session, bypass_id, prompt_id, transcript, log=False)
        bypass = run_guard(world, worker_read(world, bypass_session, bypass_id, transcript, prompt_id))
        kind, reason = base.verdict(bypass)
        bypass_events = (world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl").read_text(encoding="utf-8")
        suite.check(
            "WG",
            "worker missing from the spawn log denies and records the event",
            kind == "deny" and reason == "WORKFLOW_WORKER_NOT_MOD_SPAWNED"
            and "unarbitrated_workflow_spawn" in bypass_events,
            reason[:200],
        )

        footer = {
            "schema_version": 1,
            "task_id": "wf-task",
            "status": "NEEDS_JUDGMENT",
            "reason_code": "NEEDS_OPUS",
            "unresolved": ["the hard part"],
            "attempts": [{"strategy_digest": "abc", "outcome": "failed"}],
        }
        stop = load_workflow("20261105T043812.562702Z-SubagentStop-none.json")
        stop["session_id"] = session_id
        stop["cwd"] = str(world.project)
        stop["transcript_path"] = str(transcript)
        stop["agent_id"] = sonnet_id
        stop["prompt_id"] = prompt_id
        stop["agent_transcript_path"] = str(sonnet_path)
        stop["last_assistant_message"] = json.dumps(footer)
        stopped = run_guard(world, stop)
        pending = [
            row for row in base.rows(world, "requests")
            if row.get("session_id") == session_id and row.get("trigger") == "WORKFLOW_WORKER_REQUEST"
        ]
        flag = world.home / ".claude" / "logs" / "opus-arbitration" / "surface" / session_id
        mode = stat.S_IMODE(flag.stat().st_mode) if flag.exists() else None
        suite.check(
            "WG",
            "needs-judgment stop records a pending candidate and the flag",
            stopped.returncode == 0 and stopped.stdout == ""
            and len(pending) == 1 and pending[0]["state"] == "JUDGE_PENDING"
            and flag.is_file() and mode == 0o600,
            "code=%s rows=%s mode=%s" % (stopped.returncode, pending, mode),
        )
        main_call = {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "session_id": session_id,
            "cwd": str(world.project),
            "permission_mode": "default",
            "tool_use_id": "main-1",
            "tool_input": {"file_path": "/tmp/readme"},
        }
        first = run_guard(world, main_call)
        body = base.hook_body(first) or {}
        text = body.get("additionalContext") or ""
        second = run_guard(world, dict(main_call, tool_use_id="main-2"))
        suite.check(
            "WG",
            "main pretool emits the candidate once",
            first.returncode == 0
            and "ARBITRATION_CANDIDATE" in text
            and "trigger=WORKFLOW_WORKER_REQUEST" in text
            and "permissionDecision" not in body
            and "<<<PACKET" not in text
            and second.returncode == 0 and second.stdout == ""
            and not flag.exists(),
            "text=%s second=%r" % (text[:240], second.stdout[:80]),
        )

        auto_session = "sess-auto-surface"
        launch_workflow(world, auto_session, prompt_id)
        auto_id = "a1234567890abcde6"
        _auto_transcript, auto_path = write_transcript(world, auto_session, auto_id, "claude-sonnet-5-5")
        start_worker(world, auto_session, auto_id, prompt_id, transcript)
        auto_stop = dict(stop)
        auto_stop["session_id"] = auto_session
        auto_stop["agent_id"] = auto_id
        auto_stop["agent_transcript_path"] = str(auto_path)
        run_guard(world, auto_stop)
        auto_main = dict(main_call)
        auto_main["session_id"] = auto_session
        auto_main["permission_mode"] = "auto"
        auto_main["tool_use_id"] = "main-auto"
        emitted = run_guard(world, auto_main)
        auto_text = (base.hook_body(emitted) or {}).get("additionalContext") or ""
        suite.check(
            "WG",
            "auto mode surface candidate contains the packet",
            "<<<PACKET" in auto_text and "PACKET>>>" in auto_text and "copy this prompt exactly" in auto_text,
            auto_text[:240],
        )
        fragment = json.loads((ROOT / "data" / "opus-arbitration-settings-fragment.json").read_text(encoding="utf-8"))
        pre = fragment["PreToolUse"]
        guard_pre = [item for item in pre if "matcher" not in item]
        suite.check(
            "WG",
            "fragment registers the guard and workflow post",
            guard_pre and guard_pre[0]["hooks"][0]["onFailure"] == "block"
            and guard_pre[0]["hooks"][0]["timeout"] == 5
            and "opus-workflow-guard.py" in guard_pre[0]["hooks"][0]["command"]
            and fragment["PostToolUse"][0]["matcher"] == "Agent|SendMessage|Bash|Workflow|SubagentHandback"
            and fragment["SubagentStart"][0]["hooks"][0]["onFailure"] == "continue"
            and fragment["SubagentStop"][0]["hooks"][0]["onFailure"] == "continue",
            json.dumps(fragment)[:300],
        )
    finally:
        world.close()


def _role_payload(world, agent_type, tool, tool_use_id, agent_id=None):
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": tool,
        "agent_type": agent_type,
        "session_id": "sess-role",
        "cwd": str(world.project),
        "tool_use_id": tool_use_id,
        "tool_input": {},
    }
    if agent_id:
        payload["agent_id"] = agent_id
    return payload


def test_role_tools(suite):
    denied_tools = (
        "Bash",
        "Write",
        "Edit",
        "Grep",
        "Glob",
        "Agent",
        "Workflow",
    )
    world = base.World()
    try:
        for agent_type in ("opus-judge", "opus-planner"):
            for tool in denied_tools:
                kind, reason = base.verdict(run_guard(
                    world, _role_payload(world, agent_type, tool, "%s-%s" % (agent_type, tool)),
                ))
                suite.check(
                    "RT",
                    "%s %s is denied" % (agent_type, tool),
                    kind == "deny" and reason == "OPUS_ROLE_TOOL_DENIED %s" % tool,
                    reason[:200],
                )
            allowed = run_guard(world, _role_payload(world, agent_type, "Read", agent_type + "-read"))
            suite.check(
                "RT",
                "%s Read is allowed" % agent_type,
                allowed.returncode == 0 and allowed.stdout == "",
                "code=%s stdout=%r" % (allowed.returncode, allowed.stdout[:120]),
            )
            handback = run_guard(
                world, _role_payload(world, agent_type, "SubagentHandback", agent_type + "-handback"),
            )
            suite.check(
                "RT",
                "%s SubagentHandback is allowed" % agent_type,
                handback.returncode == 0 and handback.stdout == "",
                "code=%s stdout=%r" % (handback.returncode, handback.stdout[:120]),
            )
        inside = _role_payload(
            world, "opus-judge", "Bash", "judge-inside", agent_id="a" + "1" * 16,
        )
        kind, reason = base.verdict(run_guard(world, inside))
        suite.check(
            "RT",
            "a judge tool call inside a workflow is still denied",
            kind == "deny" and reason == "OPUS_ROLE_TOOL_DENIED Bash",
            reason[:200],
        )
        other = run_guard(world, _role_payload(world, "file-reader", "Bash", "other-bash"))
        suite.check(
            "RT",
            "another agent type is unaffected",
            other.returncode == 0 and other.stdout == "",
            "code=%s stdout=%r" % (other.returncode, other.stdout[:120]),
        )
        policy = world.home / ".claude" / "hooks" / "data" / "opus-arbitration-policy.json"
        saved = policy.read_text(encoding="utf-8")
        renamed = json.loads(saved)
        renamed["judge_agent_type"] = "custom-judge"
        renamed["planning"]["planner_agent_type"] = "custom-planner"
        policy.write_text(json.dumps(renamed), encoding="utf-8")
        custom_kind, custom_reason = base.verdict(run_guard(
            world, _role_payload(world, "custom-judge", "Write", "custom-judge-write"),
        ))
        old_kind, old_reason = base.verdict(run_guard(
            world, _role_payload(world, "opus-judge", "Bash", "renamed-old-judge"),
        ))
        suite.check(
            "RT",
            "policy names replace the defaults",
            custom_kind == "deny" and custom_reason == "OPUS_ROLE_TOOL_DENIED Write"
            and old_kind == "allow",
            "custom=%s %s old=%s %s" % (custom_kind, custom_reason[:80], old_kind, old_reason[:80]),
        )
        policy.write_text("{", encoding="utf-8")
        for agent_type, tool in (("opus-judge", "Bash"), ("opus-planner", "Edit")):
            kind, reason = base.verdict(run_guard(
                world, _role_payload(world, agent_type, tool, "bad-policy-" + agent_type),
            ))
            suite.check(
                "RT",
                "a malformed policy still denies %s" % agent_type,
                kind == "deny" and reason == "OPUS_ROLE_TOOL_DENIED %s" % tool,
                reason[:200],
            )
    finally:
        world.close()


def test_replan_surface(suite):
    world = base.World()
    try:
        base._enable_planning(world)
        task_id = "guard-replan"
        session_id = "sess-guard-replan"
        version = base._publish_plan(session_id, task_id)["version"]
        agent_id = "a" + "8" * 16
        ready = base._reserve_worker(
            world, session_id, task_id, version, "draft", "wf-guard", "prompt-guard", agent_id,
        )
        footer = base._replan_footer(task_id, "draft", version)
        stop = json.loads(
            (WF / "20261105T043812.562702Z-SubagentStop-none.json").read_text(encoding="utf-8")
        )
        stop["session_id"] = session_id
        stop["cwd"] = str(world.project)
        stop["transcript_path"] = str(world.opus_transcript)
        stop["agent_id"] = agent_id
        stop["last_assistant_message"] = json.dumps(footer)
        stop.pop("agent_transcript_path", None)
        stopped = run_guard(world, stop)
        surfaced = run_guard(world, {
            "hook_event_name": "PreToolUse",
            "tool_name": "Read",
            "session_id": session_id,
            "cwd": str(world.project),
            "tool_use_id": "guard-main",
            "tool_input": {"file_path": "/tmp/readme"},
        })
        text = ""
        try:
            text = json.loads(surfaced.stdout)["hookSpecificOutput"]["additionalContext"]
        except (json.JSONDecodeError, KeyError, TypeError):
            text = surfaced.stdout
        suite.check(
            "R2",
            "the guard surfaces one REPLAN_REQUIRED line",
            ready and stopped.returncode == 0
            and text.startswith("REPLAN_REQUIRED ")
            and "drafts/%s-v%s.json" % (task_id, version + 1) in text
            and "base_plan_version=%s" % version in text
            and "drafts/%s.json" % task_id not in text
            and "drafts/%s-v1.json" % task_id not in text
            and "router-plan promote %s" % task_id in text,
            text[:300],
        )
    finally:
        world.close()


def test_custom_workers(suite):
    """Workers started as opus-planner or file-writer still take the worker rules.

    The transcript shape matches the live session
    subagents/workflows/<runId>/agent-<id>.jsonl, and the spawn row matches the
    mod log (runId plus agentId). No live file is copied whole.
    """
    world = base.World()
    try:
        session_id = "sess-custom"
        prompt_id = "prompt-custom"
        launch_workflow(world, session_id, prompt_id)
        planner_id = "a1f3c99f510efd946"
        writer_id = "a8bf97572725c7685"
        transcript, _planner_path = write_transcript(world, session_id, planner_id, "claude-sonnet-5-5")
        write_transcript(world, session_id, writer_id, "claude-sonnet-5-5")
        started_planner = start_worker(
            world, session_id, planner_id, prompt_id, transcript, agent_type="opus-planner",
        )
        started_writer = start_worker(
            world, session_id, writer_id, prompt_id, transcript, agent_type="file-writer",
        )
        runs = [
            row for row in base.rows(world, "agent_runs")
            if row.get("agent_id") in (planner_id, writer_id)
        ]
        suite.check(
            "CW",
            "custom-type workers are linked and counted",
            started_planner.returncode == 0 and started_writer.returncode == 0
            and len(runs) == 2
            and all(row.get("kind") == "workflow_worker" and row.get("workflow_id") for row in runs),
            "runs=%s" % [(row.get("agent_id"), row.get("kind"), row.get("workflow_id")) for row in runs],
        )
        denied = []
        for agent_type, agent_id in (("opus-planner", planner_id), ("file-writer", writer_id)):
            for tool in ("Agent", "Task", "Workflow", "Skill", "SendMessage"):
                payload = worker_read(world, session_id, agent_id, transcript, prompt_id)
                payload["agent_type"] = agent_type
                payload["tool_name"] = tool
                payload["tool_use_id"] = "%s-%s" % (agent_type, tool)
                kind, reason = base.verdict(run_guard(world, payload))
                if kind != "deny" or reason != DELEGATION:
                    denied.append("%s %s %s %s" % (agent_type, tool, kind, reason[:80]))
        suite.check(
            "CW",
            "custom-type workers cannot delegate",
            denied == [],
            "; ".join(denied),
        )
        sonnet_read = worker_read(world, session_id, planner_id, transcript, prompt_id)
        sonnet_read["agent_type"] = "opus-planner"
        sonnet_kind, sonnet_reason = base.verdict(run_guard(world, sonnet_read))
        bash = worker_read(world, session_id, planner_id, transcript, prompt_id)
        bash["agent_type"] = "opus-planner"
        bash["tool_name"] = "Bash"
        bash["tool_use_id"] = "planner-bash"
        bash_kind, bash_reason = base.verdict(run_guard(world, bash))
        suite.check(
            "CW",
            "an opus-planner worker read is denied and bash stays a role deny",
            sonnet_kind == "deny"
            and sonnet_reason == _control_reason("opus-planner")
            and bash_kind == "deny" and bash_reason == "OPUS_ROLE_TOOL_DENIED Bash",
            "read=%s %s bash=%s %s" % (sonnet_kind, sonnet_reason[:80], bash_kind, bash_reason[:80]),
        )
        opus_id = "a38ac8d2ba2cf33e8"
        write_transcript(world, session_id, opus_id, "claude-opus-5-5")
        start_worker(world, session_id, opus_id, prompt_id, transcript, agent_type="file-writer")
        opus_read = worker_read(world, session_id, opus_id, transcript, prompt_id)
        opus_read["agent_type"] = "file-writer"
        opus_kind, opus_reason = base.verdict(run_guard(world, opus_read))
        suite.check(
            "CW",
            "a file-writer worker model is checked",
            opus_kind == "deny" and opus_reason == "WORKFLOW_WORKER_MODEL_DENIED model=claude-opus-5-5",
            opus_reason[:200],
        )
        plain = _role_payload(world, "opus-planner", "Agent", "plain-planner", agent_id="a" + "9" * 16)
        plain_kind, plain_reason = base.verdict(run_guard(world, plain))
        suite.check(
            "CW",
            "an opus-planner outside a workflow stays a role deny",
            plain_kind == "deny" and plain_reason == "OPUS_ROLE_TOOL_DENIED Agent",
            plain_reason[:200],
        )

        cap_session = "sess-custom-cap"
        launch_workflow(world, cap_session, prompt_id)
        first_id = "a1234567890abcde8"
        second_id = "a1234567890abcde9"
        write_transcript(world, cap_session, first_id, "claude-sonnet-5-5")
        write_transcript(world, cap_session, second_id, "claude-sonnet-5-5")
        tight = {"CLAUDE_ROUTING_WORKFLOW_MAX_WORKERS": "1"}
        start_worker(world, cap_session, first_id, prompt_id, transcript, tight, agent_type="file-writer")
        start_worker(world, cap_session, second_id, prompt_id, transcript, tight, agent_type="opus-planner")
        over_payload = worker_read(world, cap_session, second_id, transcript, prompt_id)
        over_payload["agent_type"] = "opus-planner"
        over = run_guard(world, over_payload, tight)
        over_kind, over_reason = base.verdict(over)
        suite.check(
            "CW",
            "a custom-type worker counts against the fan-out cap",
            over_kind == "deny" and over_reason == "WORKFLOW_FANOUT_CAP",
            over_reason[:200],
        )

        spawn_session = "sess-spawn-only"
        spawn_id = "aeb15a49df5475d8d"
        launch_workflow(world, spawn_session, prompt_id)
        write_spawn(world, spawn_session, spawn_id)
        spawn_call = worker_read(world, spawn_session, spawn_id, world.sonnet_transcript, prompt_id)
        spawn_call["agent_type"] = "file-writer"
        spawn_call["tool_name"] = "Agent"
        spawn_call["tool_use_id"] = "spawn-only-agent"
        spawn_kind, spawn_reason = base.verdict(run_guard(world, spawn_call))
        suite.check(
            "CW",
            "a spawn-log workflow run is a worker",
            spawn_kind == "deny" and spawn_reason == DELEGATION,
            spawn_reason[:200],
        )

        path_session = "sess-path-only"
        path_id = "a1234567890abcdf0"
        _path_transcript, worker_path = write_transcript(world, path_session, path_id, "claude-sonnet-5-5")
        other = world.home / ".claude" / "projects" / "demo" / "other" / "main.jsonl"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("{}\n", encoding="utf-8")
        path_call = worker_read(world, path_session, path_id, other, prompt_id)
        path_call["agent_type"] = "file-writer"
        path_call["tool_name"] = "Task"
        path_call["tool_use_id"] = "path-only-task"
        path_call["agent_transcript_path"] = str(worker_path)
        path_kind, path_reason = base.verdict(run_guard(world, path_call))
        suite.check(
            "CW",
            "agent_transcript_path under workflows is a worker",
            path_kind == "deny" and path_reason == DELEGATION,
            path_reason[:200],
        )
    finally:
        world.close()


def test_control_agent_workers(suite):
    """Planner and judge workers are denied. Other worker types stay on the old rules."""
    world = base.World()
    try:
        session_id = "sess-control"
        prompt_id = "prompt-control"
        launch_workflow(world, session_id, prompt_id)
        planner_id = "a03f0a6a7e367f269"
        judge_id = "a1111111111111111"
        general_id = "a2222222222222222"
        writer_id = "a80787e3ee8867093"
        transcript, planner_path = write_transcript(
            world, session_id, planner_id, "claude-sonnet-5-5",
        )
        write_transcript(world, session_id, judge_id, "claude-sonnet-5-5", query_source="opus-judge")
        write_transcript(world, session_id, general_id, "claude-sonnet-5-5")
        write_transcript(world, session_id, writer_id, "claude-sonnet-5-5")
        start_worker(world, session_id, planner_id, prompt_id, transcript, agent_type="opus-planner")
        start_worker(world, session_id, judge_id, prompt_id, transcript, agent_type="workflow-subagent")
        start_worker(world, session_id, general_id, prompt_id, transcript, agent_type="general-purpose")
        start_worker(world, session_id, writer_id, prompt_id, transcript, agent_type="file-writer")
        started = [
            row for row in _events(world)
            if row.get("event") == "workflow_worker_started" and row.get("session_id") == session_id
        ]
        by_agent = {row.get("agent_id"): row for row in started}
        suite.check(
            "CA",
            "workflow_worker_started carries agent_type and the resolved model",
            by_agent.get(planner_id, {}).get("agent_type") == "opus-planner"
            and by_agent.get(planner_id, {}).get("resolved_model") == "claude-sonnet-5-5"
            and by_agent.get(judge_id, {}).get("agent_type") == "opus-judge"
            and by_agent.get(general_id, {}).get("agent_type") == "general-purpose"
            and by_agent.get(writer_id, {}).get("agent_type") == "file-writer",
            "events=%s" % [
                (row.get("agent_id"), row.get("agent_type"), row.get("resolved_model"))
                for row in started
            ],
        )
        denied = []
        for agent_type, agent_id, expected in (
            ("opus-planner", planner_id, _control_reason("opus-planner")),
            ("opus-judge", judge_id, _control_reason("opus-judge")),
        ):
            payload = worker_read(world, session_id, agent_id, transcript, prompt_id)
            payload["agent_type"] = agent_type
            kind, reason = base.verdict(run_guard(world, payload))
            if kind != "deny" or reason != expected:
                denied.append("%s %s %s" % (agent_type, kind, reason[:80]))
        suite.check(
            "CA",
            "opus-planner and opus-judge workers are denied",
            denied == [],
            "; ".join(denied),
        )
        # The judge payload above names the type. A workflow-subagent whose
        # transcript querySource is agent:custom:opus-judge is the same deny.
        hidden = worker_read(world, session_id, judge_id, transcript, prompt_id)
        hidden["agent_type"] = "workflow-subagent"
        hidden["tool_use_id"] = "judge-hidden"
        hidden_kind, hidden_reason = base.verdict(run_guard(world, hidden))
        suite.check(
            "CA",
            "querySource agent:custom:opus-judge denies a generic worker",
            hidden_kind == "deny" and hidden_reason == _control_reason("opus-judge"),
            "%s %s" % (hidden_kind, hidden_reason[:120]),
        )
        allowed = []
        for agent_type, agent_id in (("general-purpose", general_id), ("file-writer", writer_id)):
            payload = worker_read(world, session_id, agent_id, transcript, prompt_id)
            payload["agent_type"] = agent_type
            payload["tool_use_id"] = "read-" + agent_type
            proc = run_guard(world, payload)
            if proc.returncode != 0 or proc.stdout != "":
                allowed.append("%s %s %r" % (agent_type, proc.returncode, proc.stdout[:80]))
        suite.check(
            "CA",
            "general-purpose and file-writer workers still read",
            allowed == [],
            "; ".join(allowed),
        )
        footer = {
            "schema_version": 1,
            "task_id": "wf-task",
            "status": "NEEDS_JUDGMENT",
            "reason_code": "NEEDS_OPUS",
            "unresolved": ["the hard part"],
            "attempts": [{"strategy_digest": "abc", "outcome": "failed"}],
        }
        stop = load_workflow("20261105T043812.562702Z-SubagentStop-none.json")
        stop["session_id"] = session_id
        stop["cwd"] = str(world.project)
        stop["transcript_path"] = str(transcript)
        stop["agent_id"] = planner_id
        stop["agent_type"] = "opus-planner"
        stop["prompt_id"] = prompt_id
        stop["agent_transcript_path"] = str(planner_path)
        stop["last_assistant_message"] = json.dumps(footer)
        stopped = run_guard(world, stop)
        pending = [
            row for row in base.rows(world, "requests")
            if row.get("session_id") == session_id
        ]
        denied_events = [
            row for row in _events(world)
            if row.get("event") == "workflow_control_agent_denied"
            and row.get("agent_id") == planner_id
        ]
        suite.check(
            "CA",
            "planner worker stop records the deny and is not a plan",
            stopped.returncode == 0 and stopped.stdout == ""
            and pending == []
            and len(denied_events) == 1
            and denied_events[0].get("agent_type") == "opus-planner",
            "code=%s pending=%s events=%s" % (stopped.returncode, pending, denied_events),
        )
        posted = run_post(world, {
            "hook_event_name": "PostToolUse",
            "tool_name": "Agent",
            "session_id": session_id,
            "cwd": str(world.project),
            "transcript_path": str(transcript),
            "tool_use_id": "post-planner",
            "tool_response": {
                "status": "completed",
                "agentId": planner_id,
                "agentType": "opus-planner",
                "resolvedModel": "claude-sonnet-5-5",
                "content": [{"type": "text", "text": "{}"}],
            },
        })
        denied_again = [
            row for row in _events(world)
            if row.get("event") == "workflow_control_agent_denied"
            and row.get("agent_id") == planner_id
        ]
        suite.check(
            "CA",
            "guard stop and the post hook record one denial",
            posted.returncode == 0 and posted.stdout == "" and len(denied_again) == 1,
            "code=%s stdout=%r events=%s" % (posted.returncode, posted.stdout[:160], denied_again),
        )

        opus_id = "a4444444444444444"
        _opus_main, opus_path = write_transcript(
            world, session_id, opus_id, "claude-opus-5-5", query_source="opus-planner",
        )
        start_worker(world, session_id, opus_id, prompt_id, transcript, agent_type="opus-planner")
        opus_stop = load_workflow("20261105T043812.562702Z-SubagentStop-none.json")
        opus_stop["session_id"] = session_id
        opus_stop["cwd"] = str(world.project)
        opus_stop["transcript_path"] = str(transcript)
        opus_stop["agent_id"] = opus_id
        opus_stop["agent_type"] = "opus-planner"
        opus_stop["prompt_id"] = prompt_id
        opus_stop["agent_transcript_path"] = str(opus_path)
        opus_stop["last_assistant_message"] = json.dumps(footer)
        opus_stopped = run_guard(world, opus_stop)
        opus_denied = [
            row for row in _events(world)
            if row.get("event") == "workflow_control_agent_denied"
            and row.get("agent_id") == opus_id
        ]
        opus_events = [
            row for row in _events(world)
            if row.get("event") == "unarbitrated_opus_run"
            and row.get("agent_id") == opus_id
        ]
        opus_pending = [
            row for row in base.rows(world, "requests")
            if row.get("session_id") == session_id
        ]
        suite.check(
            "CA",
            "an opus control-agent stop is not an Opus event",
            opus_stopped.returncode == 0 and opus_stopped.stdout == ""
            and len(opus_denied) == 1
            and opus_events == []
            and opus_pending == [],
            "code=%s denied=%s opus=%s pending=%s" % (
                opus_stopped.returncode, opus_denied, opus_events, opus_pending,
            ),
        )

        masked_id = "a3333333333333333"
        write_transcript(
            world, session_id, masked_id, "claude-sonnet-5-5", query_source="opus-planner",
        )
        start_worker(world, session_id, masked_id, prompt_id, transcript, agent_type="file-writer")
        masked = worker_read(world, session_id, masked_id, transcript, prompt_id)
        masked["agent_type"] = "file-writer"
        masked["tool_use_id"] = "masked-planner"
        masked_kind, masked_reason = base.verdict(run_guard(world, masked))
        suite.check(
            "CA",
            "querySource opus-planner denies a file-writer hook name",
            masked_kind == "deny" and masked_reason == _control_reason("opus-planner"),
            "%s %s" % (masked_kind, masked_reason[:160]),
        )
    finally:
        world.close()


REVIEWER_ALLOWED = ("Read", "Grep", "Glob", "SubagentHandback")
REVIEWER_DENIED = (
    "Bash",
    "Edit",
    "Write",
    "MultiEdit",
    "NotebookEdit",
    "Agent",
    "Task",
    "Skill",
    "Workflow",
    "SendMessage",
    "WebFetch",
)
LANE_POLICY = ROOT / "data" / "opus-pr-review-policy.json"


def _deny_code(agent_type, tool):
    if agent_type == "opus-pr-reviewer":
        return "OPUS_ROLE_TOOL_DENIED %s" % tool
    return "REVIEWER_TOOL_DENIED %s" % tool


def _write_lane_policy(world, **overrides):
    data = json.loads(LANE_POLICY.read_text(encoding="utf-8"))
    data.update(overrides)
    path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def test_reviewer_role_tools(suite):
    world = base.World()
    try:
        for agent_type in ("opus-pr-reviewer", "sonnet-pr-reviewer"):
            for tool in REVIEWER_ALLOWED:
                proc = run_guard(
                    world, _role_payload(world, agent_type, tool, "%s-%s" % (agent_type, tool)),
                )
                suite.check(
                    "R09",
                    "%s %s is allowed" % (agent_type, tool),
                    proc.returncode == 0 and proc.stdout == "",
                    "code=%s stdout=%r" % (proc.returncode, proc.stdout[:120]),
                )
            for tool in REVIEWER_DENIED:
                kind, reason = base.verdict(run_guard(
                    world, _role_payload(world, agent_type, tool, "%s-%s" % (agent_type, tool)),
                ))
                suite.check(
                    "R09",
                    "%s %s is denied" % (agent_type, tool),
                    kind == "deny" and reason == _deny_code(agent_type, tool),
                    reason[:200],
                )
        _write_lane_policy(world)
        path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
        path.write_text("{", encoding="utf-8")
        kind, reason = base.verdict(run_guard(
            world, _role_payload(world, "opus-pr-reviewer", "Bash", "corrupt-opus-bash"),
        ))
        sonnet_kind, sonnet_reason = base.verdict(run_guard(
            world, _role_payload(world, "sonnet-pr-reviewer", "Edit", "corrupt-sonnet-edit"),
        ))
        suite.check(
            "R09",
            "a corrupt lane policy still restricts the default reviewer names",
            kind == "deny" and reason == "OPUS_ROLE_TOOL_DENIED Bash"
            and sonnet_kind == "deny" and sonnet_reason == "REVIEWER_TOOL_DENIED Edit",
            "opus=%s %s sonnet=%s %s" % (kind, reason[:80], sonnet_kind, sonnet_reason[:80]),
        )
        path.unlink()
        missing_kind, missing_reason = base.verdict(run_guard(
            world, _role_payload(world, "opus-pr-reviewer", "Write", "missing-opus-write"),
        ))
        suite.check(
            "R09",
            "a missing lane policy still restricts the default reviewer names",
            missing_kind == "deny" and missing_reason == "OPUS_ROLE_TOOL_DENIED Write",
            missing_reason[:200],
        )
        _write_lane_policy(
            world,
            reviewer_agent_type="custom-opus-pr-reviewer",
            sonnet_reviewer_agent_type="custom-sonnet-pr-reviewer",
        )
        custom_kind, custom_reason = base.verdict(run_guard(
            world, _role_payload(world, "custom-opus-pr-reviewer", "Bash", "custom-opus-bash"),
        ))
        custom_sonnet_kind, custom_sonnet_reason = base.verdict(run_guard(
            world, _role_payload(
                world, "custom-sonnet-pr-reviewer", "Edit", "custom-sonnet-edit",
            ),
        ))
        old_kind, old_reason = base.verdict(run_guard(
            world, _role_payload(world, "opus-pr-reviewer", "Bash", "renamed-old-opus"),
        ))
        suite.check(
            "R09",
            "lane policy names replace the default reviewer types",
            custom_kind == "deny" and custom_reason == "OPUS_ROLE_TOOL_DENIED Bash"
            and custom_sonnet_kind == "deny"
            and custom_sonnet_reason == "REVIEWER_TOOL_DENIED Edit"
            and old_kind == "allow",
            "custom=%s %s sonnet=%s %s old=%s %s" % (
                custom_kind, custom_reason[:80],
                custom_sonnet_kind, custom_sonnet_reason[:80],
                old_kind, old_reason[:80],
            ),
        )
    finally:
        world.close()


def test_reviewer_workflow_workers(suite):
    world = base.World()
    try:
        session_id = "sess-reviewer-wf"
        prompt_id = "prompt-reviewer-wf"
        launch_workflow(world, session_id, prompt_id)
        opus_id = "a3333333333333333"
        sonnet_id = "a4444444444444444"
        transcript, _path = write_transcript(
            world, session_id, opus_id, "claude-sonnet-5-5",
        )
        write_transcript(world, session_id, sonnet_id, "claude-sonnet-5-5")
        start_worker(
            world, session_id, opus_id, prompt_id, transcript, agent_type="opus-pr-reviewer",
        )
        start_worker(
            world, session_id, sonnet_id, prompt_id, transcript, agent_type="sonnet-pr-reviewer",
        )
        opus_read = worker_read(world, session_id, opus_id, transcript, prompt_id)
        opus_read["agent_type"] = "opus-pr-reviewer"
        opus_kind, opus_reason = base.verdict(run_guard(world, opus_read))
        sonnet_read = worker_read(world, session_id, sonnet_id, transcript, prompt_id)
        sonnet_read["agent_type"] = "sonnet-pr-reviewer"
        sonnet_read["tool_use_id"] = "read-sonnet-pr-reviewer"
        sonnet_proc = run_guard(world, sonnet_read)
        suite.check(
            "R10",
            "opus-pr-reviewer is denied as a Workflow worker; sonnet-pr-reviewer is allowed",
            opus_kind == "deny" and opus_reason == _control_reason("opus-pr-reviewer")
            and sonnet_proc.returncode == 0 and sonnet_proc.stdout == "",
            "opus=%s %s sonnet code=%s stdout=%r" % (
                opus_kind, opus_reason[:120], sonnet_proc.returncode, sonnet_proc.stdout[:80],
            ),
        )
    finally:
        world.close()


def _load_guard_mod():
    import importlib.util
    spec = importlib.util.spec_from_file_location("opus_workflow_guard_names", GUARD)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    return guard


def _load_gate_mod():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "opus_gate_reviewer_names", ROOT / "opus-arbitration-gate.py",
    )
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    return gate


def _caller_names(gate, lane, guard):
    return (
        gate._cached_lane_reviewer_type(),
        lane._cached_lane_reviewer_type(),
        guard._reviewer_role_names(),
    )


def test_reviewer_name_helper(suite):
    import _review_lane as lane
    import _review_lane_names as names

    defaults = (names.DEFAULT_OPUS_REVIEWER, names.DEFAULT_SONNET_REVIEWER)
    gate = _load_gate_mod()
    guard = _load_guard_mod()
    world = base.World()
    try:
        _write_lane_policy(
            world,
            reviewer_agent_type="custom-opus-pr-reviewer",
            sonnet_reviewer_agent_type="custom-sonnet-pr-reviewer",
        )
        expected = ("custom-opus-pr-reviewer", "custom-sonnet-pr-reviewer")
        gate_name, lane_name, guard_pair = _caller_names(gate, lane, guard)
        suite.check(
            "A0",
            "gate, lane and guard agree on a valid policy's reviewer names",
            names.reviewer_names() == expected
            and gate_name == expected[0]
            and lane_name == expected[0]
            and guard_pair == expected,
            "names=%s gate=%s lane=%s guard=%s" % (
                names.reviewer_names(), gate_name, lane_name, guard_pair,
            ),
        )
        _write_lane_policy(world, reviewer_agent_type="general-purpose")
        gate_name, lane_name, guard_pair = _caller_names(gate, lane, guard)
        suite.check(
            "A0",
            "an invalid reviewer name falls back to the defaults for all three callers",
            names.reviewer_names() == defaults
            and gate_name == defaults[0]
            and lane_name == defaults[0]
            and guard_pair == defaults,
            "names=%s gate=%s lane=%s guard=%s" % (
                names.reviewer_names(), gate_name, lane_name, guard_pair,
            ),
        )
        path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
        path.write_text("{", encoding="utf-8")
        gate_name, lane_name, guard_pair = _caller_names(gate, lane, guard)
        suite.check(
            "A0",
            "a corrupt policy falls back to the defaults for all three callers",
            names.reviewer_names() == defaults
            and gate_name == defaults[0]
            and lane_name == defaults[0]
            and guard_pair == defaults,
            "names=%s gate=%s lane=%s guard=%s" % (
                names.reviewer_names(), gate_name, lane_name, guard_pair,
            ),
        )
        path.unlink()
        gate_name, lane_name, guard_pair = _caller_names(gate, lane, guard)
        suite.check(
            "A0",
            "a missing policy falls back to the defaults for all three callers",
            names.reviewer_names() == defaults
            and gate_name == defaults[0]
            and lane_name == defaults[0]
            and guard_pair == defaults,
            "names=%s gate=%s lane=%s guard=%s" % (
                names.reviewer_names(), gate_name, lane_name, guard_pair,
            ),
        )
    finally:
        world.close()


def test_query_source_cache(suite):
    """The transcript querySource is read once per worker."""
    import importlib.util

    spec = importlib.util.spec_from_file_location("opus_workflow_guard_cache", GUARD)
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    calls = {"n": 0}
    answers = {}

    def read_worker_query_agent(path):
        calls["n"] += 1
        return answers.get(path, "")

    agent_model = type("AgentModel", (), {
        "read_worker_query_agent": staticmethod(read_worker_query_agent),
        "find_workflow_transcript": staticmethod(lambda *_args: None),
    })()
    first = {"agent_id": "worker-a", "agent_type": "file-writer", "agent_transcript_path": "/tmp/a.jsonl"}
    second = {"agent_id": "worker-b", "agent_type": "general-purpose", "agent_transcript_path": "/tmp/b.jsonl"}
    answers["/tmp/a.jsonl"] = "opus-planner"
    answers["/tmp/b.jsonl"] = "opus-judge"
    seen = [
        guard._control_agent_name(agent_model, first),
        guard._control_agent_name(agent_model, first),
        guard._control_agent_name(agent_model, second),
        guard._control_agent_name(agent_model, first),
    ]
    suite.check(
        "CA",
        "querySource is cached per worker and the stricter name wins",
        seen == ["opus-planner", "opus-planner", "opus-judge", "opus-planner"]
        and calls["n"] == 2,
        "seen=%s reads=%s" % (seen, calls["n"]),
    )


def main():
    suite = base.Suite()
    test_guard(suite)
    test_role_tools(suite)
    test_reviewer_role_tools(suite)
    test_reviewer_workflow_workers(suite)
    test_reviewer_name_helper(suite)
    test_replan_surface(suite)
    test_custom_workers(suite)
    test_control_agent_workers(suite)
    test_query_source_cache(suite)
    print("Tally: %s passed, %s failed" % (suite.passed, suite.failed))
    if suite.failures:
        print("\n".join(suite.failures))
    return 0 if suite.failed == 0 and suite.passed > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
