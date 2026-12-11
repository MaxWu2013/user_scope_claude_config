#!/usr/bin/env python3
"""Tests for the PR-review lane policy, schema and budget accounting.

Prints a table and `Tally: N passed, M failed`. Exits non-zero on failure.
HOME and the ledger are temp paths, so the live switch and ledger are never written.
"""

import datetime
import hashlib
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import _agent_model
import _opus_arbitration as arb
import _review_lane as lane
import _review_lane_names as lane_names

POLICY = ROOT / "data" / "opus-arbitration-policy.json"
LANE_POLICY = ROOT / "data" / "opus-pr-review-policy.json"
GATE = ROOT / "opus-arbitration-gate.py"
POST = ROOT / "opus-arbitration-post.py"
GLOBAL_POLICY_SHA = "4aece413f9b41b3e89bf94a643422c48b4514dd3ea8a46c8b82b53bcd6514c74"
ENV_KEYS = (
    "CLAUDE_ROUTING",
    "CLAUDE_ROUTING_MODE",
    "CLAUDE_ROUTING_UNATTENDED",
    "CLAUDE_SESSION_ID",
)
CLI = ROOT / "bin" / "review-batch"


class Suite:
    def __init__(self):
        self.passed = 0
        self.failed = 0
        self.failures = []

    def check(self, number, name, ok, detail=""):
        status = "PASS" if ok else "FAIL"
        print("%4s  %-78s %s" % (number, name, status))
        if ok:
            self.passed += 1
        else:
            self.failed += 1
            self.failures.append("%s %s: %s" % (number, name, detail))
            if detail:
                print("      %s" % detail)


class World:
    def __init__(self):
        self.root = Path(os.path.realpath(tempfile.mkdtemp(prefix="review-lane-")))
        self.home = self.root / "home"
        self.home.mkdir()
        data = self.home / ".claude" / "hooks" / "data"
        data.mkdir(parents=True)
        shutil.copy(POLICY, data / "opus-arbitration-policy.json")
        shutil.copy(LANE_POLICY, data / "opus-pr-review-policy.json")
        self._home = os.environ.get("HOME")
        self._env = {key: os.environ.get(key) for key in ENV_KEYS}
        os.environ["HOME"] = str(self.home)
        for key in ENV_KEYS:
            os.environ.pop(key, None)

    def close(self):
        if self._home is None:
            os.environ.pop("HOME", None)
        else:
            os.environ["HOME"] = self._home
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        shutil.rmtree(self.root, ignore_errors=True)


def shipped_dict():
    return json.loads(LANE_POLICY.read_text(encoding="utf-8"))


def enabled_policy():
    data = shipped_dict()
    data["enabled"] = True
    return data


def utc_ts(year, month, day, hour=0, minute=0, second=0):
    moment = datetime.datetime(
        year, month, day, hour, minute, second, tzinfo=datetime.timezone.utc
    )
    return moment.timestamp()


def table_info(conn, name):
    return [tuple(row) for row in conn.execute("PRAGMA table_info(%s)" % name)]


def table_names(conn):
    return {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }


def insert_batch(conn, batch_id, session_id, state, now, expires):
    conn.execute(
        """INSERT INTO review_batches (
               batch_id, session_id, request_id, state, manifest_digest,
               manifest_json, item_count, created, expires, closed
           ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (batch_id, session_id, "req-" + batch_id, state, "d" * 64, "{}", 1, now, expires, None),
    )


def insert_item(conn, batch_id, item_no, state, now, lease_expires=None, grant_expires=None):
    launched = now if state == "LAUNCHED" else None
    conn.execute(
        """INSERT INTO review_items (
               batch_id, item_no, repo, pr, base_sha, head_sha, input_dir,
               input_digest, state, grant_id, tool_use_id, agent_id,
               resolved_model, launched, lease_expires, finished, outcome,
               grant_expires, grant_uses_left, binding_digest
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            batch_id, item_no, "owner/name", 1, "a" * 40, "b" * 40, "/tmp/in",
            "c" * 64, state, "grn-" + str(item_no), None, None, None,
            launched, lease_expires, None, None, grant_expires,
            1 if state == "GRANTED" else None, None,
        ),
    )


def count_state(conn, table, state):
    return conn.execute(
        "SELECT COUNT(*) FROM %s WHERE state=?" % table, (state,)
    ).fetchone()[0]


def test_policy(suite):
    loaded = lane.load_lane_policy(str(LANE_POLICY))
    suite.check(
        "P1",
        "valid shipped file loads",
        loaded is not None and loaded.get("schema_version") == 1,
        "loaded=%s" % type(loaded).__name__,
    )
    suite.check(
        "P1",
        "shipped file has enabled false",
        loaded is not None and loaded.get("enabled") is False,
        "enabled=%s" % (None if loaded is None else loaded.get("enabled")),
    )
    suite.check(
        "P1",
        "shipped reviewer_tools is Read, Grep, Glob",
        loaded is not None and set(loaded.get("reviewer_tools") or []) == {"Read", "Grep", "Glob"},
        str(None if loaded is None else loaded.get("reviewer_tools")),
    )

    world = World()
    try:
        data = shipped_dict()
        data["extra"] = True
        path = world.root / "unknown.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P2", "unknown top-level key returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["limits"]["extra_limit"] = 1
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P2", "unknown limits key returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["unattended"]["bonus"] = 1
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P2", "unknown unattended key returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["reviewer_tools"] = ["Read"]
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P3", "wrong tool set (Read only) returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["reviewer_tools"] = ["Read", "Grep", "Glob", "Bash"]
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P3", "wrong tool set (extra Bash) returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["reviewer_tools"] = []
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P3", "empty reviewer_tools returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["reviewer_tools"] = ["Glob", "Read", "Grep"]
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check(
            "P3",
            "permuted reviewer_tools still loads",
            lane.load_lane_policy(str(path)) is not None,
            "",
        )

        data = shipped_dict()
        data["day_boundary"] = "local"
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P4", "non-UTC day_boundary returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["unattended"]["max_reviews_per_session"] = 99
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check(
            "P5",
            "unattended larger than attended returns None",
            lane.load_lane_policy(str(path)) is None,
            "",
        )

        real = world.root / "real-policy.json"
        real.write_text(json.dumps(shipped_dict()), encoding="utf-8")
        link = world.root / "policy-link.json"
        os.symlink(str(real), str(link))
        suite.check("P6", "symlink policy returns None", lane.load_lane_policy(str(link)) is None, "")

        huge = world.root / "huge.json"
        huge.write_bytes(b"{" + b"x" * 65536 + b"}")
        suite.check(
            "P7",
            "oversize file returns None",
            huge.stat().st_size > 65536 and lane.load_lane_policy(str(huge)) is None,
            "size=%s" % huge.stat().st_size,
        )

        missing = world.root / "no-such-policy.json"
        suite.check("P8", "missing file returns None", lane.load_lane_policy(str(missing)) is None, "")

        directory = world.root / "policy-dir"
        directory.mkdir()
        suite.check("P8", "directory path returns None", lane.load_lane_policy(str(directory)) is None, "")

        data = shipped_dict()
        data["enabled"] = 1
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P9", "non-bool enabled returns None", lane.load_lane_policy(str(path)) is None, "")

        data = shipped_dict()
        data["schema_version"] = 2
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check("P9", "schema_version != 1 returns None", lane.load_lane_policy(str(path)) is None, "")

        for label, value in (("zero", 0), ("negative", -1), ("bool", True), ("string", "4")):
            data = shipped_dict()
            data["limits"]["max_reviews_per_session"] = value
            path.write_text(json.dumps(data), encoding="utf-8")
            suite.check(
                "P11",
                "limits %s returns None" % label,
                lane.load_lane_policy(str(path)) is None,
                "value=%r" % (value,),
            )

        data = shipped_dict()
        data["reviewer_tools"] = ["Read", "Read", "Grep"]
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check(
            "P12",
            "duplicate reviewer_tools missing Glob returns None",
            lane.load_lane_policy(str(path)) is None,
            "",
        )

        path.write_text("{", encoding="utf-8")
        suite.check("P9", "invalid JSON returns None", lane.load_lane_policy(str(path)) is None, "")

        p10_missing = world.root / "p10-missing.json"
        suite.check(
            "P10",
            "load_lane_policy missing path is None",
            lane.load_lane_policy(str(p10_missing)) is None,
            "",
        )
        garbage = world.root / "p10-garbage.bin"
        garbage.write_bytes(b"\xff\xfe\x00\x01 not json")
        suite.check(
            "P10",
            "load_lane_policy garbage bytes file is None",
            lane.load_lane_policy(str(garbage)) is None,
            "",
        )
        shipped = lane.load_lane_policy(str(LANE_POLICY))
        suite.check(
            "P10",
            "shipped policy loads to a dict with enabled false",
            isinstance(shipped, dict) and shipped.get("enabled") is False,
            "type=%s enabled=%s" % (
                type(shipped).__name__,
                None if not isinstance(shipped, dict) else shipped.get("enabled"),
            ),
        )
        defaulted = lane.load_lane_policy()
        suite.check(
            "P10",
            "default path loads the HOME copy",
            defaulted is not None and defaulted.get("enabled") is False,
            "enabled=%s" % (None if defaulted is None else defaulted.get("enabled")),
        )

        data = shipped_dict()
        data["reviewer_agent_type"] = "general-purpose"
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check(
            "K7",
            "reviewer_agent_type general-purpose returns None",
            lane.load_lane_policy(str(path)) is None,
            "",
        )

        data = shipped_dict()
        data["sonnet_reviewer_agent_type"] = "general-purpose"
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check(
            "K7",
            "sonnet_reviewer_agent_type general-purpose returns None",
            lane.load_lane_policy(str(path)) is None,
            "",
        )

        for label, value in (
            ("no-pr-suffix", "custom-opus-reviewer"),
            ("uppercase", "Opus-pr-reviewer"),
            ("leading-hyphen", "-opus-pr-reviewer"),
            ("too-long", "a" + "b" * 63 + "-pr-reviewer"),
            ("reserved-plan", "Plan"),
            ("reserved-opus-judge", "opus-judge"),
        ):
            data = shipped_dict()
            data["reviewer_agent_type"] = value
            path.write_text(json.dumps(data), encoding="utf-8")
            suite.check(
                "K7",
                "reviewer_agent_type %s returns None" % label,
                lane.load_lane_policy(str(path)) is None,
                "value=%r" % (value,),
            )

        data = shipped_dict()
        data["reviewer_agent_type"] = "opus-pr-reviewer"
        data["sonnet_reviewer_agent_type"] = "opus-pr-reviewer"
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check(
            "K7",
            "equal reviewer and sonnet reviewer names return None",
            lane.load_lane_policy(str(path)) is None,
            "",
        )

        data = shipped_dict()
        data["reviewer_agent_type"] = "custom-opus-pr-reviewer"
        data["sonnet_reviewer_agent_type"] = "custom-sonnet-pr-reviewer"
        path.write_text(json.dumps(data), encoding="utf-8")
        suite.check(
            "K7",
            "matching custom *-pr-reviewer names still load",
            lane.load_lane_policy(str(path)) is not None,
            "",
        )

        data = shipped_dict()
        data["reviewer_agent_type"] = "opus-pr-reviewer\n"
        path.write_text(json.dumps(data), encoding="utf-8")
        home_policy = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
        home_policy.write_text(json.dumps(data), encoding="utf-8")
        lane_names._cache = None
        suite.check(
            "L1",
            "reviewer_agent_type with trailing newline is rejected by load_lane_policy",
            lane.load_lane_policy(str(path)) is None,
            "value=%r" % (data["reviewer_agent_type"],),
        )
        suite.check(
            "L1",
            "reviewer_agent_type with trailing newline falls back to defaults in reviewer_names",
            lane_names.reviewer_names() == (
                lane_names.DEFAULT_OPUS_REVIEWER,
                lane_names.DEFAULT_SONNET_REVIEWER,
            ),
            "names=%s" % (lane_names.reviewer_names(),),
        )
        lane_names._cache = None
    finally:
        world.close()


def test_effective_limits(suite):
    policy = shipped_dict()
    attended = lane.effective_lane_limits(policy)
    suite.check(
        "E1",
        "attended limits keep shipped session and concurrency values",
        attended["max_reviews_per_session"] == 4
        and attended["max_concurrent_reviewers_per_session"] == 2
        and attended["max_batches_per_session"] == 2
        and attended["max_reviews_per_day"] == 12,
        str(attended),
    )
    old = os.environ.get("CLAUDE_ROUTING_UNATTENDED")
    os.environ["CLAUDE_ROUTING_UNATTENDED"] = "1"
    try:
        tight = lane.effective_lane_limits(policy)
    finally:
        if old is None:
            os.environ.pop("CLAUDE_ROUTING_UNATTENDED", None)
        else:
            os.environ["CLAUDE_ROUTING_UNATTENDED"] = old
    suite.check(
        "E1",
        "unattended lowers only the named limits",
        tight["max_reviews_per_session"] == 2
        and tight["max_concurrent_reviewers_per_session"] == 1
        and tight["max_batches_per_session"] == 1
        and tight["max_reviews_per_day"] == 12
        and tight["review_lease_seconds"] == 1800,
        str(tight),
    )
    os.environ["CLAUDE_ROUTING_UNATTENDED"] = "0"
    try:
        ignored = lane.effective_lane_limits(policy)
    finally:
        os.environ.pop("CLAUDE_ROUTING_UNATTENDED", None)
    suite.check(
        "E1",
        "unattended env other than 1 does not lower",
        ignored["max_reviews_per_session"] == 4,
        str(ignored),
    )


def test_lane_active(suite):
    world = World()
    try:
        global_policy = arb.load_policy()
        lane_off = shipped_dict()
        ok, reason = lane.lane_active(lane_off, global_policy)
        suite.check(
            "A1",
            "lane_active false when lane disabled",
            ok is False and reason == "lane_disabled",
            "ok=%s reason=%s" % (ok, reason),
        )

        old_load = arb.load_policy
        arb.load_policy = lambda: None
        try:
            ok, reason = lane.lane_active(enabled_policy(), None)
        finally:
            arb.load_policy = old_load
        suite.check(
            "A1",
            "lane_active false when global policy missing",
            ok is False and reason == "global_policy_missing",
            "ok=%s reason=%s" % (ok, reason),
        )

        disabled_global = dict(global_policy)
        disabled_global["enabled"] = False
        ok, reason = lane.lane_active(enabled_policy(), disabled_global)
        suite.check(
            "A1",
            "lane_active false when global disabled",
            ok is False and reason == "global_disabled",
            "ok=%s reason=%s" % (ok, reason),
        )

        os.environ["CLAUDE_ROUTING_MODE"] = "strict"
        try:
            ok, reason = lane.lane_active(enabled_policy(), global_policy)
        finally:
            os.environ.pop("CLAUDE_ROUTING_MODE", None)
        suite.check(
            "A1",
            "lane_active false in strict mode",
            ok is False and reason == "strict_mode",
            "ok=%s reason=%s" % (ok, reason),
        )

        arb.write_switch("disabled")
        ok, reason = lane.lane_active(enabled_policy(), global_policy)
        arb.write_switch("active")
        suite.check(
            "A1",
            "lane_active false when switch disabled",
            ok is False and reason == "switch_disabled",
            "ok=%s reason=%s" % (ok, reason),
        )

        ok, reason = lane.lane_active(enabled_policy(), global_policy)
        suite.check(
            "A1",
            "lane_active true only when all on",
            ok is True and reason == "active",
            "ok=%s reason=%s global_enabled=%s switch=%s" % (
                ok, reason, global_policy.get("enabled") if global_policy else None, arb.read_switch(),
            ),
        )

        ok, reason = lane.lane_active(enabled_policy(), None)
        suite.check(
            "A1",
            "lane_active loads global policy when global_policy is None",
            ok is True and reason == "active",
            "ok=%s reason=%s" % (ok, reason),
        )

        old_switch = arb.read_switch
        def boom_switch():
            raise RuntimeError("switch exploded")
        arb.read_switch = boom_switch
        try:
            ok, reason = lane.lane_active(enabled_policy(), global_policy)
        finally:
            arb.read_switch = old_switch
        suite.check(
            "A2",
            "lane_active fail-closed when switch reader raises",
            ok is False and reason == "lane_check_error",
            "ok=%s reason=%s" % (ok, reason),
        )

        old_mode = lane.resolve_routing_mode
        def boom_mode(*_a, **_k):
            raise RuntimeError("mode exploded")
        lane.resolve_routing_mode = boom_mode
        try:
            ok, reason = lane.lane_active(enabled_policy(), global_policy)
        finally:
            lane.resolve_routing_mode = old_mode
        suite.check(
            "A2",
            "lane_active fail-closed when mode resolver raises",
            ok is False and reason == "lane_check_error",
            "ok=%s reason=%s" % (ok, reason),
        )
    finally:
        world.close()


def test_schema(suite):
    world = World()
    try:
        v2 = None
        lane_tables = {
            "review_batches",
            "review_items",
            "review_budget",
            "review_pending_stop",
        }
        with arb._db() as conn:
            before_names = table_names(conn)
            before_info = {name: table_info(conn, name) for name in before_names}
            v2 = set(before_names)
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
            after_first = table_names(conn)
            after_info = {name: table_info(conn, name) for name in before_names}
            first_info = {name: table_info(conn, name) for name in after_first}
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
            after_second = table_names(conn)
            second_info = {name: table_info(conn, name) for name in after_second}
            indexes = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name LIKE 'review_%'"
                )
            }
            batch_cols = [row[1] for row in table_info(conn, "review_batches")]
            item_cols = [row[1] for row in table_info(conn, "review_items")]
            budget_cols = [row[1] for row in table_info(conn, "review_budget")]
            stop_cols = [row[1] for row in table_info(conn, "review_pending_stop")]
            stop_pk = [
                row[1]
                for row in sorted(table_info(conn, "review_pending_stop"), key=lambda r: r[5])
                if row[5]
            ]

        suite.check(
            "S1",
            "existing v2 tables were present before lane schema",
            {"requests", "grants", "events", "plans", "stages"}.issubset(v2),
            "tables=%s" % sorted(v2),
        )
        suite.check(
            "S1",
            "existing tables untouched (PRAGMA table_info)",
            before_info == after_info,
            "",
        )
        suite.check(
            "S1",
            "lane tables created",
            lane_tables.issubset(after_first),
            "have=%s" % sorted(after_first),
        )
        suite.check(
            "S1",
            "ensure_lane_schema is idempotent",
            after_first == after_second
            and first_info == second_info
            and lane_tables.issubset(first_info)
            and v2.issubset(first_info),
            "first=%s second=%s" % (sorted(first_info), sorted(second_info)),
        )
        suite.check(
            "S1",
            "lane indexes exist",
            indexes >= {
                "review_budget_utc_day_state",
                "review_budget_session_state",
                "review_items_agent_id",
                "review_items_tool_use_id",
                "review_pending_stop_session_agent",
            },
            "indexes=%s" % sorted(indexes),
        )
        suite.check(
            "S1",
            "review_batches columns match the spec",
            batch_cols == [
                "batch_id", "session_id", "request_id", "state", "manifest_digest",
                "manifest_json", "item_count", "created", "expires", "closed",
            ],
            str(batch_cols),
        )
        suite.check(
            "S1",
            "review_items columns match the spec",
            item_cols == [
                "batch_id", "item_no", "repo", "pr", "base_sha", "head_sha",
                "input_dir", "input_digest", "state", "grant_id", "tool_use_id",
                "agent_id", "resolved_model", "launched", "lease_expires",
                "finished", "outcome", "grant_expires", "grant_uses_left",
                "binding_digest",
            ],
            str(item_cols),
        )
        suite.check(
            "S1",
            "review_budget and pending_stop columns match the spec",
            budget_cols == [
                "reservation_id", "utc_day", "session_id", "batch_id", "item_no",
                "state", "created", "updated",
            ]
            and stop_cols == ["agent_id", "session_id", "agent_type", "ts", "payload_digest"],
            "budget=%s stop=%s" % (budget_cols, stop_cols),
        )
        suite.check(
            "S1",
            "review_pending_stop primary key is (session_id, agent_id)",
            stop_pk == ["session_id", "agent_id"],
            "pk=%s" % stop_pk,
        )
        with arb._db() as conn:
            with arb._Tx(conn):
                conn.execute(
                    """INSERT INTO review_pending_stop (
                           agent_id, session_id, agent_type, ts, payload_digest
                       ) VALUES (?,?,?,?,?)""",
                    ("agent-dup", "sess-one", "opus-pr-reviewer", 1.0, "d1"),
                )
                conn.execute(
                    """INSERT INTO review_pending_stop (
                           agent_id, session_id, agent_type, ts, payload_digest
                       ) VALUES (?,?,?,?,?)""",
                    ("agent-dup", "sess-two", "opus-pr-reviewer", 2.0, "d2"),
                )
                n_dup = conn.execute(
                    "SELECT COUNT(*) FROM review_pending_stop WHERE agent_id=?",
                    ("agent-dup",),
                ).fetchone()[0]
        suite.check(
            "S1",
            "same agent_id can be pending in two sessions",
            n_dup == 2,
            "n=%s" % n_dup,
        )
    finally:
        world.close()

    world = World()
    try:
        with arb._db() as conn:
            with arb._Tx(conn):
                conn.execute("DROP TABLE IF EXISTS review_pending_stop")
                conn.execute(
                    """CREATE TABLE review_pending_stop (
                           agent_id TEXT PRIMARY KEY,
                           session_id TEXT,
                           agent_type TEXT,
                           ts REAL,
                           payload_digest TEXT
                       )"""
                )
                conn.execute(
                    """INSERT INTO review_pending_stop (
                           agent_id, session_id, agent_type, ts, payload_digest
                       ) VALUES (?,?,?,?,?)""",
                    ("agent-old", "sess-old", "opus-pr-reviewer", 1.0, "old-digest"),
                )
                lane.ensure_lane_schema(conn)
                migrated_pk = [
                    row[1]
                    for row in sorted(
                        conn.execute("PRAGMA table_info(review_pending_stop)"),
                        key=lambda r: r[5],
                    )
                    if row[5]
                ]
                migrated_idx = {
                    row[1]
                    for row in conn.execute("PRAGMA index_list(review_pending_stop)")
                }
                kept = conn.execute(
                    "SELECT session_id, payload_digest FROM review_pending_stop WHERE agent_id=?",
                    ("agent-old",),
                ).fetchone()
                conn.execute(
                    """INSERT INTO review_pending_stop (
                           agent_id, session_id, agent_type, ts, payload_digest
                       ) VALUES (?,?,?,?,?)""",
                    ("agent-old", "sess-new", "opus-pr-reviewer", 2.0, "new-digest"),
                )
                after_n = conn.execute(
                    "SELECT COUNT(*) FROM review_pending_stop WHERE agent_id=?",
                    ("agent-old",),
                ).fetchone()[0]
        suite.check(
            "S1",
            "legacy agent_id primary key migrates to (session_id, agent_id)",
            migrated_pk == ["session_id", "agent_id"]
            and "review_pending_stop_session_agent" in migrated_idx
            and kept is not None
            and kept["session_id"] == "sess-old"
            and kept["payload_digest"] == "old-digest"
            and after_n == 2,
            "pk=%s idx=%s kept=%s n=%s" % (
                migrated_pk, sorted(migrated_idx),
                None if kept is None else (kept["session_id"], kept["payload_digest"]),
                after_n,
            ),
        )
    finally:
        world.close()


def test_accounting(suite):
    policy = shipped_dict()
    limits = lane.effective_lane_limits(policy)

    world = World()
    try:
        now = utc_ts(2026, 12, 10, 12, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                tight = dict(limits)
                tight["max_reviews_per_session"] = 2
                reserved, rejected = lane.reserve(
                    conn, tight, "sess-a", "batch-a", [1, 2, 3, 4], now
                )
                remaining = lane.budget_remaining(conn, tight, "sess-a", now)
        suite.check(
            "R27",
            "session remainder 2 of a batch of 4 reserves 2 and rejects 2",
            reserved == [1, 2] and rejected == [3, 4]
            and remaining["session"] == 0,
            "reserved=%s rejected=%s remaining=%s" % (reserved, rejected, remaining),
        )
    finally:
        world.close()

    world = World()
    try:
        day_now = utc_ts(2026, 12, 10, 15, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                cap = dict(limits)
                cap["max_reviews_per_day"] = 3
                cap["max_reviews_per_session"] = 10
                reserved_b, rejected_b = lane.reserve(
                    conn, cap, "sess-b", "batch-b", [1, 2], day_now
                )
                remaining_c = lane.budget_remaining(conn, cap, "sess-c", day_now)
                reserved_c, rejected_c = lane.reserve(
                    conn, cap, "sess-c", "batch-c", [1, 2], day_now
                )
                remaining_after = lane.budget_remaining(conn, cap, "sess-c", day_now)
        suite.check(
            "R27",
            "daily cap is shared across two session ids",
            reserved_b == [1, 2] and rejected_b == []
            and remaining_c["day"] == 1
            and reserved_c == [1] and rejected_c == [2]
            and remaining_after["day"] == 0,
            "b=%s/%s c_rem=%s c=%s/%s after=%s" % (
                reserved_b, rejected_b, remaining_c, reserved_c, rejected_c, remaining_after,
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        t_n = utc_ts(2026, 12, 10, 23, 59, 59)
        t_next = utc_ts(2026, 12, 11, 0, 0, 1)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                roll = dict(limits)
                roll["max_reviews_per_session"] = 10
                reserved_n, _rejected_n = lane.reserve(
                    conn, roll, "sess-roll", "batch-roll", [1, 2], t_n
                )
                remaining_n = lane.budget_remaining(conn, roll, "sess-roll", t_n)
                remaining_next = lane.budget_remaining(conn, roll, "sess-other", t_next)
                remaining_session_next = lane.budget_remaining(conn, roll, "sess-roll", t_next)
        suite.check(
            "R27",
            "UTC rollover: day N 23:59:59Z reservations do not count on day N+1",
            reserved_n == [1, 2]
            and remaining_n["day"] == limits["max_reviews_per_day"] - 2
            and remaining_next["day"] == limits["max_reviews_per_day"]
            and remaining_session_next["session"] == roll["max_reviews_per_session"] - 2
            and lane.utc_day(t_n) == "2026-12-10"
            and lane.utc_day(t_next) == "2026-12-11",
            "n=%s next_day=%s sess_next=%s" % (remaining_n, remaining_next, remaining_session_next),
        )
    finally:
        world.close()

    world = World()
    try:
        grant_now = utc_ts(2026, 12, 10, 10, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                insert_batch(conn, "batch-grant", "sess-grant", "APPROVED", grant_now, grant_now + 600)
                insert_item(conn, "batch-grant", 1, "GRANTED", grant_now, grant_expires=grant_now + 10)
                reserved_g, _ = lane.reserve(
                    conn, limits, "sess-grant", "batch-grant", [1], grant_now
                )
                lane.sweep_lane(conn, policy, grant_now + 11)
                item = conn.execute(
                    "SELECT state FROM review_items WHERE batch_id=? AND item_no=?",
                    ("batch-grant", 1),
                ).fetchone()
                budget = conn.execute(
                    "SELECT state FROM review_budget WHERE batch_id=? AND item_no=?",
                    ("batch-grant", 1),
                ).fetchone()
        suite.check(
            "R27",
            "expired unused grant releases its reservation",
            reserved_g == [1]
            and item["state"] == "GRANT_EXPIRED"
            and budget["state"] == "RELEASED",
            "item=%s budget=%s" % (None if item is None else item["state"], None if budget is None else budget["state"]),
        )
    finally:
        world.close()

    world = World()
    try:
        consume_now = utc_ts(2026, 12, 10, 11, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                reserved_x, _ = lane.reserve(
                    conn, limits, "sess-x", "batch-x", [7], consume_now
                )
                consumed = lane.consume(conn, ("batch-x", 7), consume_now)
                released = lane.release(conn, ("batch-x", 7), consume_now)
                by_id = conn.execute(
                    "SELECT reservation_id, state FROM review_budget WHERE batch_id=? AND item_no=?",
                    ("batch-x", 7),
                ).fetchone()
                released_id = lane.release(conn, by_id["reservation_id"], consume_now)
                consumed_again = lane.consume(conn, by_id["reservation_id"], consume_now)
                events = [
                    dict(row)
                    for row in conn.execute(
                        "SELECT event, detail_json FROM events WHERE event LIKE 'review_%' ORDER BY id"
                    )
                ]
        names = [row["event"] for row in events]
        details = [json.loads(row["detail_json"]) for row in events]
        suite.check(
            "R27",
            "consumed never releases (no refund)",
            reserved_x == [7]
            and consumed is True
            and released is False
            and released_id is False
            and consumed_again is False
            and by_id["state"] == "CONSUMED",
            "consumed=%s released=%s state=%s" % (consumed, released, None if by_id is None else by_id["state"]),
        )
        suite.check(
            "R27",
            "budget events carry lane pr-review and never prompt text",
            "review_budget_reserved" in names
            and "review_budget_consumed" in names
            and all(item.get("lane") == "pr-review" for item in details)
            and all("prompt" not in item for item in details),
            "names=%s" % names,
        )

        with arb._db() as conn:
            with arb._Tx(conn):
                before = conn.execute(
                    "SELECT COUNT(*) FROM review_budget WHERE session_id='sess-x' AND state='CONSUMED'"
                ).fetchone()[0]
        with arb._db() as conn:
            after = conn.execute(
                "SELECT COUNT(*) FROM review_budget WHERE session_id='sess-x' AND state='CONSUMED'"
            ).fetchone()[0]
            remaining_reopen = None
            with arb._Tx(conn):
                remaining_reopen = lane.budget_remaining(conn, limits, "sess-x", consume_now)
        suite.check(
            "R27",
            "counts survive closing and reopening the ledger",
            before == 1 and after == 1 and remaining_reopen["session"] == limits["max_reviews_per_session"] - 1,
            "before=%s after=%s remaining=%s" % (before, after, remaining_reopen),
        )
    finally:
        world.close()

    world = World()
    try:
        release_now = utc_ts(2026, 12, 10, 13, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                reserved_r, _ = lane.reserve(
                    conn, limits, "sess-rel", "batch-rel", [1], release_now
                )
                released_r = lane.release(conn, ("batch-rel", 1), release_now)
                reserved_state = conn.execute(
                    "SELECT state FROM review_budget WHERE batch_id=? AND item_no=?",
                    ("batch-rel", 1),
                ).fetchone()
                reserved_c, _ = lane.reserve(
                    conn, limits, "sess-rel", "batch-rel", [2], release_now
                )
                consumed_c = lane.consume(conn, ("batch-rel", 2), release_now)
                released_c = lane.release(conn, ("batch-rel", 2), release_now)
                consumed_state = conn.execute(
                    "SELECT state FROM review_budget WHERE batch_id=? AND item_no=?",
                    ("batch-rel", 2),
                ).fetchone()
        suite.check(
            "R27",
            "direct release of a RESERVED row becomes RELEASED",
            reserved_r == [1] and released_r is True
            and reserved_state["state"] == "RELEASED",
            "released=%s state=%s" % (
                released_r, None if reserved_state is None else reserved_state["state"],
            ),
        )
        suite.check(
            "R27",
            "release of a CONSUMED row returns False and leaves state unchanged",
            reserved_c == [2] and consumed_c is True and released_c is False
            and consumed_state["state"] == "CONSUMED",
            "released=%s state=%s" % (
                released_c, None if consumed_state is None else consumed_state["state"],
            ),
        )
    finally:
        world.close()


def test_concurrency(suite):
    world = World()
    try:
        policy = shipped_dict()
        limits = dict(lane.effective_lane_limits(policy))
        limits["max_reviews_per_session"] = 4
        limits["max_reviews_per_day"] = 100
        now = utc_ts(2026, 12, 10, 8, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)

        def worker(thread_id):
            reserved_items = []
            rejected_items = []
            with arb._db() as conn:
                for step in range(3):
                    item_no = thread_id * 10 + step + 1
                    with arb._Tx(conn):
                        reserved, rejected = lane.reserve(
                            conn, limits, "sess-conc", "batch-conc", [item_no], now
                        )
                    reserved_items.extend(reserved)
                    rejected_items.extend(rejected)
            return reserved_items, rejected_items

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(worker, (0, 1)))
        reserved_items = results[0][0] + results[1][0]
        rejected_items = results[0][1] + results[1][1]
        attempted = {1, 2, 3, 11, 12, 13}
        with arb._db() as conn:
            rows = list(conn.execute(
                "SELECT reservation_id, item_no, state FROM review_budget WHERE session_id='sess-conc'"
            ))
            reservation_ids = [row["reservation_id"] for row in rows]
            item_nos = [row["item_no"] for row in rows]
            states = [row["state"] for row in rows]
        suite.check(
            "C1",
            "two threads x 3 reserve calls against session limit 4 yield exactly 4 RESERVED",
            len(reserved_items) == 4
            and len(rejected_items) == 2
            and states.count("RESERVED") == 4
            and len(rows) == 4
            and len(set(reservation_ids)) == 4
            and len(set(item_nos)) == 4
            and set(reserved_items).isdisjoint(rejected_items)
            and set(reserved_items) | set(rejected_items) == attempted
            and set(item_nos) == set(reserved_items),
            "reserved=%s rejected=%s rows=%s ids=%s items=%s states=%s" % (
                reserved_items, rejected_items, len(rows), reservation_ids, item_nos, states,
            ),
        )
    finally:
        world.close()


def test_tx_guard(suite):
    world = World()
    try:
        policy = shipped_dict()
        limits = lane.effective_lane_limits(policy)
        now = utc_ts(2026, 12, 10, 9, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
            before_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
            before_events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            raised = {}
            calls = (
                ("reserve", lambda: lane.reserve(conn, limits, "sess-tx", "batch-tx", [1], now)),
                ("consume", lambda: lane.consume(conn, "rsv-missing", now)),
                ("release", lambda: lane.release(conn, "rsv-missing", now)),
                ("budget_remaining", lambda: lane.budget_remaining(conn, limits, "sess-tx", now)),
                ("sweep_lane", lambda: lane.sweep_lane(conn, policy, now)),
            )
            for name, fn in calls:
                try:
                    fn()
                    raised[name] = None
                except lane.LaneTxRequired:
                    raised[name] = True
                except Exception as exc:
                    raised[name] = type(exc).__name__
            after_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
            after_events = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
        suite.check(
            "T1",
            "reserve/consume/release/budget_remaining/sweep_lane raise LaneTxRequired outside _Tx",
            all(value is True for value in raised.values()),
            str(raised),
        )
        suite.check(
            "T1",
            "outside-tx accounting calls write nothing",
            before_budget == 0 and after_budget == 0
            and before_events == 0 and after_events == 0,
            "budget=%s/%s events=%s/%s" % (before_budget, after_budget, before_events, after_events),
        )
    finally:
        world.close()


AGENTS = ROOT.parent / "agents"
REVIEWER_TOOLS = frozenset({"Read", "Grep", "Glob"})
REVIEWER_NAME = "opus-pr-reviewer"
SONNET_REVIEWER_NAME = "sonnet-pr-reviewer"


def _write_agent(path, name, model, tools=None, extra=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", "name: %s" % name, "model: %s" % model]
    if tools is not None:
        lines.append("tools: %s" % tools)
    if extra:
        lines.append(extra.rstrip("\n"))
    lines.extend(["---", "body", ""])
    path.write_text("\n".join(lines), encoding="utf-8")


def _write_reviewer(path, name=REVIEWER_NAME, model="opus", tools="Read, Grep, Glob", extra=""):
    _write_agent(path, name, model, tools=tools, extra=extra)


def _install_plugin_agent(world, name, tools="Read, Grep, Glob", model="opus"):
    plug = world.home / ".claude" / "plugins" / "reviewplug"
    _write_reviewer(plug / "agents" / ("%s.md" % name), name=name, model=model, tools=tools)
    catalog = {
        "version": 2,
        "plugins": {
            "reviewplug@test": [{"scope": "user", "installPath": str(plug), "version": "1"}],
        },
    }
    plugins = world.home / ".claude" / "plugins"
    plugins.mkdir(parents=True, exist_ok=True)
    (plugins / "installed_plugins.json").write_text(json.dumps(catalog), encoding="utf-8")


def test_reviewer_identity(suite):
    world = World()
    try:
        project = world.root / "project"
        project.mkdir()
        user_file = world.home / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME)
        _write_reviewer(user_file)
        payload = {"cwd": str(project)}
        project_file = project / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME)
        _write_reviewer(project_file, tools="Read")
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R04",
            "distinct project opus-pr-reviewer.md is shadowed",
            status == "shadowed",
            "status=%s" % status,
        )
        project_file.unlink()
        _install_plugin_agent(world, REVIEWER_NAME)
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R04",
            "plugin opus-pr-reviewer.md is shadowed",
            status == "shadowed",
            "status=%s" % status,
        )
        plugin_agent = world.home / ".claude" / "plugins" / "reviewplug" / "agents" / (
            "%s.md" % REVIEWER_NAME
        )
        plugin_agent.unlink()
        home_payload = {"cwd": str(world.home)}
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, home_payload,
        )
        suite.check(
            "R04",
            "home-directory project is not a reviewer shadow",
            status == "ok",
            "status=%s" % status,
        )
        home_link = world.root / "home-link"
        home_link.symlink_to(world.home)
        link_payload = {"cwd": str(home_link)}
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, link_payload,
        )
        suite.check(
            "R04",
            "symlinked home project is not a reviewer shadow",
            status == "ok",
            "status=%s" % status,
        )
    finally:
        world.close()

    world = World()
    try:
        project = world.root / "project"
        project.mkdir()
        payload = {"cwd": str(project)}
        user_file = world.home / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME)
        cases = (
            ("Read only", "Read"),
            ("extra Bash", "Read, Grep, Glob, Bash"),
            ("empty list", "[]"),
            ("duplicates collapsing", "Read, Read, Grep, Glob"),
        )
        for label, tools in cases:
            _write_reviewer(user_file, tools=tools)
            status = _agent_model.reviewer_definition_status(
                REVIEWER_NAME, REVIEWER_TOOLS, payload,
            )
            suite.check(
                "R05",
                "tools %s is invalid" % label,
                status == "invalid",
                "status=%s tools=%s" % (status, tools),
            )
        _write_reviewer(user_file, tools="[Read, Read]")
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, frozenset({"Read"}), payload,
        )
        suite.check(
            "R05",
            "reviewer flow duplicates [Read, Read] are invalid",
            status == "invalid",
            "status=%s" % status,
        )
        _write_reviewer(user_file, tools=None)
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "omitted tools is invalid",
            status == "invalid",
            "status=%s" % status,
        )
        _write_reviewer(user_file, extra="disallowedTools: Bash")
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "disallowedTools is invalid",
            status == "invalid",
            "status=%s" % status,
        )
        _write_reviewer(user_file, model="sonnet")
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "model sonnet is invalid for opus reviewer",
            status == "invalid",
            "status=%s" % status,
        )
        _write_reviewer(user_file, name="other-reviewer")
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "name mismatch is invalid",
            status == "invalid",
            "status=%s" % status,
        )
        real = world.home / ".claude" / "agents" / "reviewer-real.md"
        _write_reviewer(real)
        if user_file.exists() or user_file.is_symlink():
            user_file.unlink()
        user_file.symlink_to(real)
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "symlinked user file is invalid",
            status == "invalid",
            "status=%s" % status,
        )
        user_file.unlink()
        user_file.parent.mkdir(parents=True, exist_ok=True)
        user_file.write_text(
            "---\nname: %s\nmodel: opus\ntools: Read, Grep, Glob\n" % REVIEWER_NAME,
            encoding="utf-8",
        )
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "malformed frontmatter is invalid",
            status == "invalid",
            "status=%s" % status,
        )
        user_file.unlink()
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "missing user file is missing",
            status == "missing",
            "status=%s" % status,
        )
        for label, tools in (
            ("csv Glob, Read, Grep", "Glob, Read, Grep"),
            ("flow [Grep, Glob, Read]", "[Grep, Glob, Read]"),
        ):
            _write_reviewer(user_file, tools=tools)
            status = _agent_model.reviewer_definition_status(
                REVIEWER_NAME, REVIEWER_TOOLS, payload,
            )
            suite.check(
                "R05",
                "correct tools %s is ok" % label,
                status == "ok",
                "status=%s tools=%s" % (status, tools),
            )
        sonnet_file = world.home / ".claude" / "agents" / ("%s.md" % SONNET_REVIEWER_NAME)
        _write_reviewer(sonnet_file, name=SONNET_REVIEWER_NAME, model="sonnet")
        status = _agent_model.sonnet_reviewer_definition_status(
            SONNET_REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "correct sonnet reviewer is ok",
            status == "ok",
            "status=%s" % status,
        )
        _write_reviewer(sonnet_file, name=SONNET_REVIEWER_NAME, model="opus")
        status = _agent_model.sonnet_reviewer_definition_status(
            SONNET_REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R05",
            "sonnet reviewer with model opus is invalid",
            status == "invalid",
            "status=%s" % status,
        )
        _write_reviewer(sonnet_file, name=SONNET_REVIEWER_NAME, model="sonnet")
        status = _agent_model.reviewer_definition_status(
            SONNET_REVIEWER_NAME, REVIEWER_TOOLS, payload, model="opus",
        )
        suite.check(
            "R05",
            "opus check rejects a sonnet reviewer file",
            status == "invalid",
            "status=%s" % status,
        )
    finally:
        world.close()

    world = World()
    try:
        project = world.root / "project"
        project.mkdir()
        payload = {"cwd": str(project)}
        judge = world.home / ".claude" / "agents" / "opus-judge.md"
        planner = world.home / ".claude" / "agents" / "opus-planner.md"
        _write_agent(judge, "opus-judge", "opus", tools="Read")
        _write_agent(planner, "opus-planner", "opus", tools="Read")
        judge_ok = _agent_model.judge_definition_status(payload, "opus-judge")
        planner_ok = _agent_model.planner_definition_status(payload, "opus-planner")
        suite.check(
            "REG",
            "valid judge and planner stay ok",
            judge_ok == "ok" and planner_ok == "ok",
            "judge=%s planner=%s" % (judge_ok, planner_ok),
        )
        # Pinned against 1ec2395: flow duplicates collapse; csv "Read, Read" is not {Read}.
        tool_cases = (
            ("flow [Read, Read]", "[Read, Read]", "ok", "ok"),
            ("csv Read, Read", "Read, Read", "invalid", "PLANNER_DEFINITION_INVALID"),
            ("scalar Read", "Read", "ok", "ok"),
            ("csv Read, Bash", "Read, Bash", "invalid", "PLANNER_DEFINITION_INVALID"),
        )
        for label, tools, expect_judge, expect_planner in tool_cases:
            _write_agent(judge, "opus-judge", "opus", tools=tools)
            _write_agent(planner, "opus-planner", "opus", tools=tools)
            judge_status = _agent_model.judge_definition_status(payload, "opus-judge")
            planner_status = _agent_model.planner_definition_status(payload, "opus-planner")
            suite.check(
                "REG",
                "judge/planner tools %s stay %s/%s" % (label, expect_judge, expect_planner),
                judge_status == expect_judge and planner_status == expect_planner,
                "judge=%s planner=%s tools=%s" % (judge_status, planner_status, tools),
            )
        _write_agent(judge, "opus-judge", "opus", tools="Read")
        _write_agent(planner, "opus-planner", "opus", tools="Read")
        project_judge = project / ".claude" / "agents" / "opus-judge.md"
        project_planner = project / ".claude" / "agents" / "opus-planner.md"
        _write_agent(project_judge, "opus-judge", "opus", tools="Read")
        _write_agent(project_planner, "opus-planner", "opus", tools="Read")
        judge_shadow = _agent_model.judge_definition_status(payload, "opus-judge")
        planner_shadow = _agent_model.planner_definition_status(payload, "opus-planner")
        suite.check(
            "REG",
            "project judge and planner stay shadowed",
            judge_shadow == "shadowed" and planner_shadow == "PLANNER_SHADOWED",
            "judge=%s planner=%s" % (judge_shadow, planner_shadow),
        )
        project_judge.unlink()
        project_planner.unlink()
        _write_agent(judge, "opus-judge", "sonnet", tools="Read")
        _write_agent(planner, "opus-planner", "opus", tools="Read, Bash")
        judge_bad = _agent_model.judge_definition_status(payload, "opus-judge")
        planner_bad = _agent_model.planner_definition_status(payload, "opus-planner")
        suite.check(
            "REG",
            "invalid judge and planner stay invalid",
            judge_bad == "invalid" and planner_bad == "PLANNER_DEFINITION_INVALID",
            "judge=%s planner=%s" % (judge_bad, planner_bad),
        )
        _write_agent(judge, "opus-judge", "opus", tools="Read")
        home_payload = {"cwd": str(world.home)}
        judge_home = _agent_model.judge_definition_status(home_payload, "opus-judge")
        suite.check(
            "REG",
            "home-directory project is still not a judge shadow",
            judge_home == "ok",
            "status=%s" % judge_home,
        )
        _write_agent(planner, "opus-planner", "opus", tools="Read")
        _install_plugin_agent(world, "opus-planner", tools="Read")
        planner_plugin = _agent_model.planner_definition_status(payload, "opus-planner")
        suite.check(
            "REG",
            "plugin planner stays PLANNER_SHADOWED",
            planner_plugin == "PLANNER_SHADOWED",
            "status=%s" % planner_plugin,
        )
    finally:
        world.close()

    world = World()
    try:
        project = world.root / "project"
        project.mkdir()
        payload = {"cwd": str(project)}
        sonnet_user = world.home / ".claude" / "agents" / ("%s.md" % SONNET_REVIEWER_NAME)
        _write_reviewer(sonnet_user, name=SONNET_REVIEWER_NAME, model="sonnet")
        sonnet_project = project / ".claude" / "agents" / ("%s.md" % SONNET_REVIEWER_NAME)
        _write_reviewer(sonnet_project, name=SONNET_REVIEWER_NAME, model="sonnet", tools="Read")
        status = _agent_model.sonnet_reviewer_definition_status(
            SONNET_REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R04",
            "sonnet reviewer shadowed by a project file is shadowed",
            status == "shadowed",
            "status=%s" % status,
        )
        sonnet_project.unlink()
        _install_plugin_agent(world, SONNET_REVIEWER_NAME, model="sonnet")
        status = _agent_model.sonnet_reviewer_definition_status(
            SONNET_REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        suite.check(
            "R04",
            "sonnet reviewer shadowed by a plugin is shadowed",
            status == "shadowed",
            "status=%s" % status,
        )
        plugin_agent = world.home / ".claude" / "plugins" / "reviewplug" / "agents" / (
            "%s.md" % SONNET_REVIEWER_NAME
        )
        plugin_agent.unlink()
        user_file = world.home / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME)
        _write_reviewer(user_file)
        status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, str(project),
        )
        suite.check(
            "R04",
            "absolute string-path payload with no project file is ok",
            status == "ok",
            "status=%s" % status,
        )
        _write_reviewer(project / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME), tools="Read")
        old_cwd = os.getcwd()
        saved_project_dir = os.environ.get("CLAUDE_PROJECT_DIR")
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        try:
            os.chdir(str(world.root))
            status = _agent_model.reviewer_definition_status(
                REVIEWER_NAME, REVIEWER_TOOLS, "project",
            )
        finally:
            os.chdir(old_cwd)
            if saved_project_dir is None:
                os.environ.pop("CLAUDE_PROJECT_DIR", None)
            else:
                os.environ["CLAUDE_PROJECT_DIR"] = saved_project_dir
        suite.check(
            "R04",
            "relative string-path payload with a distinct project file is shadowed",
            status == "shadowed",
            "status=%s" % status,
        )
        gone = Path(os.path.realpath(tempfile.mkdtemp(prefix="gone-cwd-")))
        saved_project_dir = os.environ.get("CLAUDE_PROJECT_DIR")
        os.environ.pop("CLAUDE_PROJECT_DIR", None)
        raised = None
        status = None
        try:
            os.chdir(str(gone))
            os.rmdir(str(gone))
            status = _agent_model.reviewer_definition_status(
                REVIEWER_NAME, REVIEWER_TOOLS, "rel-project",
            )
        except Exception as exc:
            raised = type(exc).__name__
            status = raised
        finally:
            os.chdir(old_cwd)
            if saved_project_dir is None:
                os.environ.pop("CLAUDE_PROJECT_DIR", None)
            else:
                os.environ["CLAUDE_PROJECT_DIR"] = saved_project_dir
        suite.check(
            "R04",
            "deleted cwd with a relative project string does not raise",
            raised is None and status in ("ok", "invalid"),
            "raised=%s status=%s" % (raised, status),
        )
    finally:
        world.close()


def test_real_reviewer_definitions(suite):
    world = World()
    try:
        dest = world.home / ".claude" / "agents"
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("opus-pr-reviewer.md", "sonnet-pr-reviewer.md", "opus-judge.md"):
            shutil.copy(AGENTS / name, dest / name)
        payload = {"cwd": str(world.root / "project")}
        (world.root / "project").mkdir()
        opus_status = _agent_model.reviewer_definition_status(
            REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        sonnet_status = _agent_model.sonnet_reviewer_definition_status(
            SONNET_REVIEWER_NAME, REVIEWER_TOOLS, payload,
        )
        judge_status = _agent_model.judge_definition_status(payload, "opus-judge")
        suite.check(
            "REAL",
            "real agents/opus-pr-reviewer.md passes reviewer_definition_status",
            opus_status == "ok",
            "status=%s" % opus_status,
        )
        suite.check(
            "REAL",
            "real agents/sonnet-pr-reviewer.md passes sonnet_reviewer_definition_status",
            sonnet_status == "ok",
            "status=%s" % sonnet_status,
        )
        suite.check(
            "REAL",
            "real agents/opus-judge.md still passes judge_definition_status",
            judge_status == "ok",
            "status=%s" % judge_status,
        )
    finally:
        world.close()


def test_sweep(suite):
    world = World()
    try:
        policy = shipped_dict()
        limits = lane.effective_lane_limits(policy)
        now = utc_ts(2026, 12, 10, 16, 0, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                insert_batch(conn, "b-req", "sess-sw", "REQUESTED", now - 1000, now - 1)
                insert_batch(conn, "b-pend", "sess-sw", "JUDGE_PENDING", now - 1000, now - 1)
                insert_batch(conn, "b-run", "sess-sw", "JUDGE_RUNNING", now - 1000, now - 1)
                insert_batch(conn, "b-ok", "sess-sw", "APPROVED", now - 100, now + 600)
                insert_item(conn, "b-ok", 1, "GRANTED", now, grant_expires=now - 1)
                insert_item(conn, "b-ok", 2, "GRANTED", now, grant_expires=now + 60)
                insert_item(conn, "b-ok", 3, "LAUNCHED", now, lease_expires=now - 1)
                insert_item(conn, "b-ok", 4, "LAUNCHED", now, lease_expires=now + 60)
                lane.reserve(conn, limits, "sess-sw", "b-ok", [1, 2, 3, 4], now)
                lane.consume(conn, ("b-ok", 3), now)
                lane.consume(conn, ("b-ok", 4), now)
                conn.execute(
                    """INSERT INTO review_pending_stop (agent_id, session_id, agent_type, ts, payload_digest)
                       VALUES (?,?,?,?,?)""",
                    ("a" + "1" * 16, "sess-sw", "opus-pr-reviewer", now - 2000, "old"),
                )
                conn.execute(
                    """INSERT INTO review_pending_stop (agent_id, session_id, agent_type, ts, payload_digest)
                       VALUES (?,?,?,?,?)""",
                    ("a" + "2" * 16, "sess-sw", "opus-pr-reviewer", now - 10, "fresh"),
                )
                leases_before = lane.active_leases(conn, "sess-sw", now)
                lane.sweep_lane(conn, policy, now)
                leases_after = lane.active_leases(conn, "sess-sw", now)
                batches = {
                    row["batch_id"]: row["state"]
                    for row in conn.execute("SELECT batch_id, state FROM review_batches")
                }
                items = {
                    row["item_no"]: row["state"]
                    for row in conn.execute(
                        "SELECT item_no, state FROM review_items WHERE batch_id='b-ok'"
                    )
                }
                budget = {
                    row["item_no"]: row["state"]
                    for row in conn.execute(
                        "SELECT item_no, state FROM review_budget WHERE batch_id='b-ok'"
                    )
                }
                stops = {
                    row["agent_id"]: row["payload_digest"]
                    for row in conn.execute("SELECT agent_id, payload_digest FROM review_pending_stop")
                }
                expired_events = [
                    row["event"]
                    for row in conn.execute(
                        "SELECT event FROM events WHERE event IN ('review_grant_expired','review_lease_expired','review_batch_expired')"
                    )
                ]
        suite.check(
            "SW",
            "REQUESTED and JUDGE_PENDING batches past expires become EXPIRED",
            batches.get("b-req") == "EXPIRED" and batches.get("b-pend") == "EXPIRED",
            str(batches),
        )
        suite.check(
            "SW",
            "JUDGE_RUNNING and live APPROVED batches are not expired",
            batches.get("b-run") == "JUDGE_RUNNING" and batches.get("b-ok") == "APPROVED",
            str(batches),
        )
        suite.check(
            "SW",
            "GRANTED past grant TTL becomes GRANT_EXPIRED; live grant stays",
            items.get(1) == "GRANT_EXPIRED" and items.get(2) == "GRANTED",
            str(items),
        )
        suite.check(
            "SW",
            "LAUNCHED past lease_expires becomes LEASE_EXPIRED; live lease stays",
            items.get(3) == "LEASE_EXPIRED" and items.get(4) == "LAUNCHED",
            str(items),
        )
        suite.check(
            "SW",
            "expired unused grant releases; consumed leases are not refunded",
            budget.get(1) == "RELEASED"
            and budget.get(2) == "RESERVED"
            and budget.get(3) == "CONSUMED"
            and budget.get(4) == "CONSUMED",
            str(budget),
        )
        suite.check(
            "SW",
            "active_leases counts only live LAUNCHED rows",
            leases_before == 1 and leases_after == 1,
            "before=%s after=%s" % (leases_before, leases_after),
        )
        suite.check(
            "SW",
            "pending_stop older than review_lease_seconds is deleted",
            "a" + "1" * 16 not in stops and stops.get("a" + "2" * 16) == "fresh",
            str(stops),
        )
        suite.check(
            "SW",
            "sweep writes grant, lease and batch expiry events",
            "review_grant_expired" in expired_events
            and "review_lease_expired" in expired_events
            and "review_batch_expired" in expired_events,
            str(expired_events),
        )
    finally:
        world.close()

    world = World()
    try:
        policy = shipped_dict()
        limits = lane.effective_lane_limits(policy)
        ttl = int(limits["review_grant_ttl_seconds"])
        now = utc_ts(2026, 12, 10, 16, 30, 0)
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                insert_batch(conn, "g3-lease", "sess-g3", "APPROVED", now, now + 600)
                insert_item(conn, "g3-lease", 1, "GRANTED", now, lease_expires=now - 1)
                insert_batch(conn, "g3-created", "sess-g3", "APPROVED", now - ttl - 10, now + 600)
                insert_item(conn, "g3-created", 1, "GRANTED", now)
                insert_batch(conn, "g3-live-lease", "sess-g3", "APPROVED", now - ttl - 10, now + 600)
                insert_item(conn, "g3-live-lease", 1, "GRANTED", now, lease_expires=now + 60)
                insert_batch(conn, "g3-live-created", "sess-g3", "APPROVED", now, now + 600)
                insert_item(conn, "g3-live-created", 1, "GRANTED", now)
                lane.sweep_lane(conn, policy, now)
                states = {
                    row["batch_id"]: row["state"]
                    for row in conn.execute(
                        "SELECT batch_id, state FROM review_items"
                    )
                }
        suite.check(
            "G3",
            "NULL grant_expires falls back to lease_expires, then batch created + ttl",
            states.get("g3-lease") == "GRANT_EXPIRED"
            and states.get("g3-created") == "GRANT_EXPIRED"
            and states.get("g3-live-lease") == "GRANTED"
            and states.get("g3-live-created") == "GRANTED",
            str(states),
        )
    finally:
        world.close()


def enable_lane(world):
    path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["enabled"] = True
    path.write_text(json.dumps(data), encoding="utf-8")


def run_cli(argv, session=None):
    old = os.environ.get("CLAUDE_SESSION_ID")
    if session is not None:
        os.environ["CLAUDE_SESSION_ID"] = session
    buf = io.StringIO()
    try:
        with redirect_stdout(buf):
            code = lane.cli_main(["review-batch"] + list(argv))
    finally:
        if session is not None:
            if old is None:
                os.environ.pop("CLAUDE_SESSION_ID", None)
            else:
                os.environ["CLAUDE_SESSION_ID"] = old
    return code, buf.getvalue()


def last_json(text):
    lines = [line for line in text.splitlines() if line.strip()]
    if not lines:
        return None
    try:
        return json.loads(lines[-1])
    except json.JSONDecodeError:
        return None


def post_decision_text(result, payload=None):
    spec = importlib.util.spec_from_file_location(
        "opus_post_decision_text_lane", ROOT / "opus-arbitration-post.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod._decision_text(result, payload)


def open_request_ids():
    return {row["request_id"] for row in arb.requests_open()}


def sha256_text(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def write_bundle(root, repo, pr, base_sha, head_sha, files=None, mutate=None):
    name = "%s-%s" % (repo.replace("/", "-"), pr)
    input_dir = Path(root) / name
    input_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "meta.json": json.dumps(
            {
                "repo": repo,
                "pr": pr,
                "base_sha": base_sha,
                "head_sha": head_sha,
                "title": "sample",
            }
        ),
        "pr.diff": "diff --git a/sample.txt b/sample.txt\n+ok\n",
        "changed_files.txt": "M\tsample.txt\n",
    }
    if files:
        payload.update(files)
    lines = []
    for rel, content in payload.items():
        path = input_dir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        lines.append("%s  %s" % (sha256_text(content), rel))
    manifest = "\n".join(lines) + "\n"
    (input_dir / "MANIFEST.sha256").write_text(manifest, encoding="utf-8")
    if mutate == "change-diff":
        (input_dir / "pr.diff").write_text("diff --git a/sample.txt b/sample.txt\n+changed\n", encoding="utf-8")
    if mutate == "extra-file":
        (input_dir / "secret.diff").write_text("not listed\n", encoding="utf-8")
    digest = sha256_text(manifest)
    return str(input_dir), digest


def write_manifest(path, items, reason="batch"):
    body = {"schema_version": 1, "reason": reason, "items": items}
    Path(path).write_text(json.dumps(body), encoding="utf-8")
    return str(path)


def item_row(repo, pr, base_sha, head_sha, input_dir, digest, why="needs high-tier review"):
    return {
        "repo": repo,
        "pr": pr,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "input_dir": input_dir,
        "input_digest": digest,
        "why_opus": why,
    }


def ledger_counts():
    path = Path(os.path.expanduser("~")) / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
    if not path.exists():
        return {"batches": 0, "items": 0, "requests": 0, "events": 0}
    with arb._db() as conn:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        batches = 0
        items = 0
        events = 0
        if "review_batches" in names:
            batches = conn.execute("SELECT COUNT(*) FROM review_batches").fetchone()[0]
        if "review_items" in names:
            items = conn.execute("SELECT COUNT(*) FROM review_items").fetchone()[0]
        requests = conn.execute("SELECT COUNT(*) FROM requests").fetchone()[0]
        if "events" in names:
            events = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event='review_batch_requested'"
            ).fetchone()[0]
        return {
            "batches": int(batches),
            "items": int(items),
            "requests": int(requests),
            "events": int(events),
        }


def global_judgment_n(session_id):
    with arb._db() as conn:
        return conn.execute(
            "SELECT COUNT(*) AS n FROM requests WHERE session_id=? AND IFNULL(state,'')!='CANCELLED' "
            + arb._NOT_UNJUDGED_REPLAN + " " + arb._NOT_REVIEW_BATCH,
            (session_id,),
        ).fetchone()["n"]


def test_cli_manifest_and_quota(suite):
    world = World()
    try:
        enable_lane(world)
        base = "a" * 40
        head = "b" * 40
        bundles = []
        for pr in (1, 2, 3, 4, 5):
            input_dir, digest = write_bundle(world.root, "owner/name", pr, base, head)
            bundles.append((input_dir, digest, pr))
        five = [
            item_row("owner/name", pr, base, head, path, digest)
            for path, digest, pr in bundles
        ]
        five_path = write_manifest(world.root / "five.json", five)
        before = ledger_counts()
        code, out = run_cli(["request", "--manifest", five_path], session="sess-cli")
        body = last_json(out)
        after = ledger_counts()
        suite.check(
            "R13",
            "5 items are refused as REVIEW_MANIFEST_INVALID",
            code == 2
            and isinstance(body, dict)
            and body.get("ok") is False
            and body.get("code") == "REVIEW_MANIFEST_INVALID"
            and after == before,
            "code=%s body=%s before=%s after=%s" % (code, body, before, after),
        )

        first = write_manifest(
            world.root / "one.json",
            [item_row("owner/name", 1, base, head, bundles[0][0], bundles[0][1])],
        )
        second = write_manifest(
            world.root / "two.json",
            [item_row("owner/name", 2, base, head, bundles[1][0], bundles[1][1])],
        )
        third = write_manifest(
            world.root / "three.json",
            [item_row("owner/name", 3, base, head, bundles[2][0], bundles[2][1])],
        )
        code1, _out1 = run_cli(["request", "--manifest", first], session="sess-quota")
        code2, _out2 = run_cli(["request", "--manifest", second], session="sess-quota")
        before_third = ledger_counts()
        code3, out3 = run_cli(["request", "--manifest", third], session="sess-quota")
        after_third = ledger_counts()
        body3 = last_json(out3)
        suite.check(
            "R13",
            "a third batch in the session is REVIEW_BATCH_QUOTA",
            code1 == 0
            and code2 == 0
            and code3 == 3
            and isinstance(body3, dict)
            and body3.get("ok") is False
            and body3.get("code") == "REVIEW_BATCH_QUOTA"
            and after_third == before_third,
            "codes=%s/%s/%s body=%s before=%s after=%s"
            % (code1, code2, code3, body3, before_third, after_third),
        )
    finally:
        world.close()


def test_cli_invalid_manifests(suite):
    cases = []
    world = World()
    try:
        enable_lane(world)
        base = "a" * 40
        head = "b" * 40
        good_dir, good_digest = write_bundle(world.root, "owner/name", 10, base, head)
        good = item_row("owner/name", 10, base, head, good_dir, good_digest)

        missing_base = dict(good)
        missing_base.pop("base_sha")
        cases.append(("missing base_sha", [missing_base]))

        bad_sha = dict(good)
        bad_sha["base_sha"] = "z" * 40
        cases.append(("a bad sha", [bad_sha]))

        mismatch = dict(good)
        mismatch["input_digest"] = "c" * 64
        cases.append(("a digest mismatch", [mismatch]))

        changed_dir, changed_digest = write_bundle(
            world.root, "owner/name", 11, base, head, mutate="change-diff",
        )
        cases.append((
            "a bundle file changed after MANIFEST.sha256",
            [item_row("owner/name", 11, base, head, changed_dir, changed_digest)],
        ))

        real_dir, real_digest = write_bundle(world.root, "owner/name", 12, base, head)
        link = Path(world.root) / "input-link"
        os.symlink(real_dir, str(link))
        cases.append((
            "input_dir is a symlink",
            [item_row("owner/name", 12, base, head, str(link), real_digest)],
        ))

        extra_dir, extra_digest = write_bundle(
            world.root, "owner/name", 13, base, head, mutate="extra-file",
        )
        cases.append((
            "an extra file not in the manifest",
            [item_row("owner/name", 13, base, head, extra_dir, extra_digest)],
        ))

        meta_dir, meta_digest = write_bundle(world.root, "owner/name", 14, base, head)
        meta_path = Path(meta_dir) / "meta.json"
        meta_path.write_text(
            json.dumps({"repo": "owner/name", "pr": 99, "base_sha": base, "head_sha": head}),
            encoding="utf-8",
        )
        listed = (Path(meta_dir) / "MANIFEST.sha256").read_text(encoding="utf-8").splitlines()
        rebuilt = []
        for line in listed:
            name = line.split("  ", 1)[1]
            if name == "meta.json":
                rebuilt.append("%s  %s" % (sha256_text(meta_path.read_text(encoding="utf-8")), name))
            else:
                rebuilt.append(line)
        manifest_text = "\n".join(rebuilt) + "\n"
        (Path(meta_dir) / "MANIFEST.sha256").write_text(manifest_text, encoding="utf-8")
        cases.append((
            "meta.json mismatch",
            [item_row("owner/name", 14, base, head, meta_dir, sha256_text(manifest_text))],
        ))

        dup_dir, dup_digest = write_bundle(world.root, "owner/name", 15, base, head)
        dup = item_row("owner/name", 15, base, head, dup_dir, dup_digest)
        cases.append(("a duplicate item", [dup, dict(dup)]))

        nested_dir, nested_digest = write_bundle(
            world.root, "owner/name", 16, base, head,
            files={"nested/file.txt": "inside nested\n"},
        )
        nested_path = Path(nested_dir) / "nested"
        outside_nested = Path(world.root) / "outside-nested"
        shutil.move(str(nested_path), str(outside_nested))
        os.symlink(str(outside_nested), str(nested_path))
        cases.append((
            "a symlinked subdirectory that holds a manifest-listed file",
            [item_row("owner/name", 16, base, head, nested_dir, nested_digest)],
            "bundle_symlink",
        ))

        file_dir, file_digest = write_bundle(world.root, "owner/name", 17, base, head)
        real_diff = Path(file_dir) / "pr.diff"
        outside_diff = Path(world.root) / "pr.diff.real"
        shutil.move(str(real_diff), str(outside_diff))
        os.symlink(str(outside_diff), str(real_diff))
        cases.append((
            "a symlinked file",
            [item_row("owner/name", 17, base, head, file_dir, file_digest)],
            "bundle_symlink",
        ))

        dot_dir, _dot_digest = write_bundle(world.root, "owner/name", 18, base, head)
        original = (Path(dot_dir) / "MANIFEST.sha256").read_text(encoding="utf-8")
        bad_dot = original + ("%s  ../outside.txt\n" % ("d" * 64))
        (Path(dot_dir) / "MANIFEST.sha256").write_text(bad_dot, encoding="utf-8")
        cases.append((
            "a .. entry",
            [item_row("owner/name", 18, base, head, dot_dir, sha256_text(bad_dot))],
            "manifest path is not a relative file",
        ))

        abs_dir, _abs_digest = write_bundle(world.root, "owner/name", 19, base, head)
        original = (Path(abs_dir) / "MANIFEST.sha256").read_text(encoding="utf-8")
        bad_abs = original + ("%s  /tmp/abs.txt\n" % ("e" * 64))
        (Path(abs_dir) / "MANIFEST.sha256").write_text(bad_abs, encoding="utf-8")
        cases.append((
            "an absolute entry",
            [item_row("owner/name", 19, base, head, abs_dir, sha256_text(bad_abs))],
            "manifest path is not a relative file",
        ))

        before = ledger_counts()
        for entry in cases:
            label, items = entry[0], entry[1]
            expect_reason = entry[2] if len(entry) > 2 else None
            path = write_manifest(world.root / (label.replace(" ", "-") + ".json"), items)
            code, out = run_cli(["request", "--manifest", path], session="sess-r18")
            body = last_json(out)
            after = ledger_counts()
            reason_ok = expect_reason is None or (
                isinstance(body, dict) and body.get("reason") == expect_reason
            )
            suite.check(
                "R18",
                "%s is refused with no rows written" % label,
                code == 2
                and isinstance(body, dict)
                and body.get("ok") is False
                and body.get("code") == "REVIEW_MANIFEST_INVALID"
                and reason_ok
                and after == before,
                "code=%s body=%s after=%s" % (code, body, after),
            )
            before = after
    finally:
        world.close()


def test_cli_happy_path(suite):
    world = World()
    try:
        enable_lane(world)
        base = "a" * 40
        head = "b" * 40
        input_dir, digest = write_bundle(
            world.root, "owner/name", 20, base, head,
            files={"sonnet.txt": "Sonnet: concurrency looks risky\n"},
        )
        item = item_row("owner/name", 20, base, head, input_dir, digest, why="ledger writer race")
        item["sonnet_review"] = os.path.join(input_dir, "sonnet.txt")
        path = write_manifest(world.root / "happy.json", [item], reason="high-risk PR")
        session = "sess-happy"
        seeded = arb.register_candidate(
            session_id=session,
            task_id="prior-global",
            trigger="T04",
            reason_code="REPEATED_DISTINCT_FAILURE",
            summary="prior global judgment",
        )
        before = global_judgment_n(session)
        code, out = run_cli(["request", "--manifest", path], session=session)
        body = last_json(out)
        suite.check(
            "HP",
            "request prints ARBITRATION_REQUIRED and JSON ok",
            code == 0
            and isinstance(body, dict)
            and body.get("ok") is True
            and "ARBITRATION_REQUIRED request_id=%s batch=%s" % (body.get("request_id"), body.get("batch_id")) in out
            and "diff --git" not in out,
            "code=%s out=%s" % (code, out[:300]),
        )
        if not isinstance(body, dict):
            return
        request_id = body.get("request_id")
        batch_id = body.get("batch_id")
        with arb._db() as conn:
            lane.ensure_lane_schema(conn)
            batch = conn.execute(
                "SELECT * FROM review_batches WHERE batch_id=?", (batch_id,)
            ).fetchone()
            items = list(conn.execute(
                "SELECT * FROM review_items WHERE batch_id=? ORDER BY item_no",
                (batch_id,),
            ))
            request = conn.execute(
                "SELECT * FROM requests WHERE request_id=?", (request_id,)
            ).fetchone()
            event_n = conn.execute(
                "SELECT COUNT(*) FROM events WHERE event='review_batch_requested' AND request_id=?",
                (request_id,),
            ).fetchone()[0]
        suite.check(
            "HP",
            "batch is JUDGE_PENDING and items are PROPOSED",
            batch is not None
            and batch["state"] == "JUDGE_PENDING"
            and batch["request_id"] == request_id
            and batch["session_id"] == session
            and len(items) == 1
            and items[0]["state"] == "PROPOSED"
            and items[0]["repo"] == "owner/name"
            and int(items[0]["pr"]) == 20
            and event_n == 1,
            "batch=%s items=%s" % (None if batch is None else dict(batch), [dict(row) for row in items]),
        )
        suite.check(
            "HP",
            "requests row is JUDGE_PENDING REVIEW_BATCH with packet_text and packet_digest",
            request is not None
            and request["state"] == "JUDGE_PENDING"
            and request["candidate_type"] == "REVIEW_BATCH"
            and isinstance(request["packet_text"], str)
            and request["packet_text"]
            and isinstance(request["packet_digest"], str)
            and len(request["packet_digest"]) == 64
            and "candidate_type: REVIEW_BATCH" in request["packet_text"]
            and "requested_capability: EXECUTOR" in request["packet_text"]
            and "why_high_tier" in request["packet_text"]
            and "why_opus" not in request["packet_text"]
            and "ledger writer race" in request["packet_text"]
            and "Sonnet: concurrency looks risky" in request["packet_text"]
            and "diff --git" not in request["packet_text"],
            "state=%s type=%s packet=%s"
            % (
                None if request is None else request["state"],
                None if request is None else request["candidate_type"],
                None if request is None else (request["packet_text"] or "")[:240],
            ),
        )
        begun = arb.begin_judge_reference(session, request_id, "tu-happy-judge")
        suite.check(
            "HP",
            "begin_judge_reference accepts the lane request (gate call path)",
            isinstance(begun, dict)
            and begun.get("state") == "JUDGE_RUNNING"
            and begun.get("packet_text") == request["packet_text"],
            "begun=%s" % (None if begun is None else begun.get("state")),
        )
        after = global_judgment_n(session)
        suite.check(
            "HP",
            "global judgment count is unchanged after a lane request",
            isinstance(seeded, dict)
            and seeded.get("ok") is True
            and before >= 1
            and after == before,
            "seeded=%s before=%s after=%s" % (
                None if not isinstance(seeded, dict) else seeded.get("ok"),
                before,
                after,
            ),
        )
    finally:
        world.close()


def test_cli_lane_off(suite):
    world = World()
    try:
        base = "a" * 40
        head = "b" * 40
        input_dir, digest = write_bundle(world.root, "owner/name", 30, base, head)
        path = write_manifest(
            world.root / "off.json",
            [item_row("owner/name", 30, base, head, input_dir, digest)],
        )
        before = ledger_counts()
        code, out = run_cli(["request", "--manifest", path], session="sess-off")
        body = last_json(out)
        after = ledger_counts()
        suite.check(
            "OFF",
            "lane enabled:false is REVIEW_LANE_OFF and writes nothing",
            code == 3
            and isinstance(body, dict)
            and body.get("ok") is False
            and body.get("code") == "REVIEW_LANE_OFF"
            and after["batches"] == before["batches"]
            and after["items"] == before["items"]
            and after["requests"] == before["requests"]
            and after["events"] == before["events"],
            "code=%s body=%s before=%s after=%s" % (code, body, before, after),
        )
    finally:
        world.close()


def test_cli_status_list(suite):
    world = World()
    try:
        enable_lane(world)
        base = "a" * 40
        head = "b" * 40
        input_dir, digest = write_bundle(world.root, "owner/name", 40, base, head)
        path = write_manifest(
            world.root / "stat.json",
            [item_row("owner/name", 40, base, head, input_dir, digest)],
        )
        session = "sess-status"
        req_code, req_out = run_cli(["request", "--manifest", path], session=session)
        req = last_json(req_out)
        code, out = run_cli(["status", "--session", session])
        body = last_json(out)
        leaked = "diff --git" in out or "ARBITRATION-PACKET" in out or "ledger writer" in out
        suite.check(
            "ST",
            "status reports lane, limits, budget, leases and batch item states",
            req_code == 0
            and code == 0
            and isinstance(body, dict)
            and body.get("ok") is True
            and isinstance(body.get("lane"), dict)
            and body["lane"].get("active") is True
            and isinstance(body.get("limits"), dict)
            and body["limits"].get("max_items_per_batch") == 4
            and isinstance(body.get("budget"), dict)
            and "session" in body["budget"]
            and "day" in body["budget"]
            and body.get("active_leases") == 0
            and isinstance(body.get("batches"), list)
            and len(body["batches"]) == 1
            and body["batches"][0].get("batch_id") == (None if req is None else req.get("batch_id"))
            and body["batches"][0].get("state") == "JUDGE_PENDING"
            and body["batches"][0]["items"][0].get("state") == "PROPOSED"
            and not leaked,
            "code=%s body=%s leaked=%s" % (code, body, leaked),
        )
        today = lane.utc_day(datetime.datetime.now(datetime.timezone.utc).timestamp())
        list_code, list_out = run_cli(["list", "--day", today])
        listed = last_json(list_out)
        list_leaked = "diff --git" in list_out or "ARBITRATION-PACKET" in list_out
        suite.check(
            "ST",
            "list summarizes batches on a UTC day without prompt or diff text",
            list_code == 0
            and isinstance(listed, dict)
            and listed.get("ok") is True
            and listed.get("day") == today
            and isinstance(listed.get("batches"), list)
            and any(row.get("batch_id") == (None if req is None else req.get("batch_id")) for row in listed["batches"])
            and all(len(row.get("session_id") or "") <= 8 for row in listed["batches"])
            and any(
                row.get("batch_id") == (None if req is None else req.get("batch_id"))
                and row.get("session_id") == session[:8]
                for row in listed["batches"]
            )
            and "sweeps (writes)" in (lane.status_payload.__doc__ or "")
            and "sweeps (writes)" in (lane.list_payload.__doc__ or "")
            and not list_leaked,
            "code=%s body=%s leaked=%s" % (list_code, listed, list_leaked),
        )
    finally:
        world.close()


def test_cli_s4_fixes(suite):
    world = World()
    try:
        enable_lane(world)
        base = "a" * 40
        head = "b" * 40
        input_dir, digest = write_bundle(world.root, "owner/name", 50, base, head)
        path = write_manifest(
            world.root / "s4.json",
            [item_row("owner/name", 50, base, head, input_dir, digest)],
        )

        code, out = run_cli(
            ["request", "--manifest", path, "--session", "sess-other"],
            session="sess-env",
        )
        body = last_json(out)
        suite.check(
            "E2",
            "CLAUDE_SESSION_ID vs different --session is REVIEW_SESSION_MISMATCH",
            code == 2
            and isinstance(body, dict)
            and body.get("ok") is False
            and body.get("code") == "REVIEW_SESSION_MISMATCH",
            "code=%s body=%s" % (code, body),
        )

        old_sid = os.environ.pop("CLAUDE_SESSION_ID", None)
        try:
            code, out = run_cli(
                ["request", "--manifest", path, "--session", "sess-only"],
            )
        finally:
            if old_sid is None:
                os.environ.pop("CLAUDE_SESSION_ID", None)
            else:
                os.environ["CLAUDE_SESSION_ID"] = old_sid
        body = last_json(out)
        stored = None
        if isinstance(body, dict) and body.get("batch_id"):
            with arb._db() as conn:
                stored = conn.execute(
                    "SELECT session_id FROM review_batches WHERE batch_id=?",
                    (body.get("batch_id"),),
                ).fetchone()
        suite.check(
            "E2",
            "without CLAUDE_SESSION_ID, --session is required and used",
            code == 0
            and isinstance(body, dict)
            and body.get("ok") is True
            and stored is not None
            and stored["session_id"] == "sess-only",
            "code=%s body=%s stored=%s" % (
                code, body, None if stored is None else dict(stored),
            ),
        )

        def boom(*_a, **_k):
            raise arb.TransitionError("forced")

        old_promote = arb.promote_pending_on_conn
        arb.promote_pending_on_conn = boom
        try:
            code, out = run_cli(["request", "--manifest", path], session="sess-e3")
        finally:
            arb.promote_pending_on_conn = old_promote
        body = last_json(out)
        with arb._db() as conn:
            lane.ensure_lane_schema(conn)
            batches_e3 = conn.execute(
                "SELECT COUNT(*) FROM review_batches WHERE session_id=?",
                ("sess-e3",),
            ).fetchone()[0]
            items_e3 = conn.execute(
                """SELECT COUNT(*) FROM review_items i
                   JOIN review_batches b ON b.batch_id = i.batch_id
                   WHERE b.session_id=?""",
                ("sess-e3",),
            ).fetchone()[0]
            counted = conn.execute(
                """SELECT COUNT(*) FROM requests
                   WHERE session_id=? AND IFNULL(candidate_type,'')='REVIEW_BATCH'
                     AND IFNULL(state,'')!='CANCELLED'""",
                ("sess-e3",),
            ).fetchone()[0]
        suite.check(
            "E3",
            "TransitionError after register leaves no REVIEW_BATCH quota row and no lane rows",
            counted == 0 and batches_e3 == 0 and items_e3 == 0,
            "code=%s body=%s counted=%s batches=%s items=%s"
            % (code, body, counted, batches_e3, items_e3),
        )

        real_register = arb.register_candidate
        def boom_after_insert(*args, **kwargs):
            real_register(*args, **kwargs)
            raise arb.TransitionError("forced after insert")
        arb.register_candidate = boom_after_insert
        try:
            code, out = run_cli(["request", "--manifest", path], session="sess-f3")
        finally:
            arb.register_candidate = real_register
        body = last_json(out)
        with arb._db() as conn:
            lane.ensure_lane_schema(conn)
            batches_f3 = conn.execute(
                "SELECT COUNT(*) FROM review_batches WHERE session_id=?",
                ("sess-f3",),
            ).fetchone()[0]
            items_f3 = conn.execute(
                """SELECT COUNT(*) FROM review_items i
                   JOIN review_batches b ON b.batch_id = i.batch_id
                   WHERE b.session_id=?""",
                ("sess-f3",),
            ).fetchone()[0]
            counted_f3 = conn.execute(
                """SELECT COUNT(*) FROM requests
                   WHERE session_id=? AND IFNULL(candidate_type,'')='REVIEW_BATCH'
                     AND IFNULL(state,'')!='CANCELLED'""",
                ("sess-f3",),
            ).fetchone()[0]
        suite.check(
            "F3",
            "TransitionError inside register_candidate after INSERT cancels the row",
            counted_f3 == 0 and batches_f3 == 0 and items_f3 == 0,
            "code=%s body=%s counted=%s batches=%s items=%s"
            % (code, body, counted_f3, batches_f3, items_f3),
        )

        cwd_dir = world.root / "cwd-sonnet"
        cwd_dir.mkdir()
        (cwd_dir / "sonnet.txt").write_text("cwd verdict must not win\n", encoding="utf-8")
        f1_dir, f1_digest = write_bundle(
            world.root, "owner/name", 52, base, head,
            files={"sonnet.txt": "bundle verdict wins\n"},
        )
        f1_item = item_row("owner/name", 52, base, head, f1_dir, f1_digest)
        f1_item["sonnet_review"] = "sonnet.txt"
        f1_path = write_manifest(world.root / "f1.json", [f1_item])
        old_cwd = os.getcwd()
        try:
            os.chdir(str(cwd_dir))
            code, out = run_cli(["request", "--manifest", f1_path], session="sess-f1")
        finally:
            os.chdir(old_cwd)
        body = last_json(out)
        packet = ""
        if isinstance(body, dict) and body.get("request_id"):
            with arb._db() as conn:
                row = conn.execute(
                    "SELECT packet_text FROM requests WHERE request_id=?",
                    (body.get("request_id"),),
                ).fetchone()
                packet = row["packet_text"] if row is not None else ""
        suite.check(
            "F1",
            "relative sonnet_review is read from the bundle, not cwd",
            code == 0
            and "bundle verdict wins" in packet
            and "cwd verdict must not win" not in packet,
            "code=%s packet=%s" % (code, packet[:240]),
        )

        f4_dir, f4_digest = write_bundle(world.root, "owner/name", 53, base, head)
        locked = Path(f4_dir) / "locked"
        locked.mkdir()
        f4_item = item_row("owner/name", 53, base, head, f4_dir, f4_digest)
        f4_path = write_manifest(world.root / "f4.json", [f4_item])
        before_f4 = ledger_counts()
        os.chmod(str(locked), 0)
        try:
            code, out = run_cli(["request", "--manifest", f4_path], session="sess-f4")
        finally:
            os.chmod(str(locked), 0o700)
        body = last_json(out)
        after_f4 = ledger_counts()
        suite.check(
            "F4",
            "unreadable subdirectory is REVIEW_MANIFEST_INVALID bundle_unreadable",
            code == 2
            and isinstance(body, dict)
            and body.get("ok") is False
            and body.get("code") == "REVIEW_MANIFEST_INVALID"
            and body.get("reason") == "bundle_unreadable"
            and after_f4 == before_f4,
            "code=%s body=%s before=%s after=%s" % (code, body, before_f4, after_f4),
        )

        f5_path = world.root / "f5-short-read.bin"
        f5_blob = b"abcdefghij" * 40
        f5_path.write_bytes(f5_blob)
        real_read = os.read

        def short_read(fd, n):
            return real_read(fd, 1 if n > 0 else 0)

        os.read = short_read
        try:
            got = lane._read_regular_file(str(f5_path), limit=65536)
        finally:
            os.read = real_read
        suite.check(
            "F5",
            "short os.read chunks still return the full file",
            got == f5_blob,
            "got=%s" % (None if got is None else len(got),),
        )

        f6_dir, f6_digest = write_bundle(world.root, "owner/name", 54, base, head)
        shared = world.root / "shared.diff"
        diff_path = Path(f6_dir) / "pr.diff"
        shared.write_bytes(diff_path.read_bytes())
        os.remove(str(diff_path))
        os.link(str(shared), str(diff_path))
        f6_item = item_row("owner/name", 54, base, head, f6_dir, f6_digest)
        f6_path = write_manifest(world.root / "f6.json", [f6_item])
        before_f6 = ledger_counts()
        code, out = run_cli(["request", "--manifest", f6_path], session="sess-f6")
        body = last_json(out)
        after_f6 = ledger_counts()
        suite.check(
            "F6",
            "hardlinked bundle file is REVIEW_MANIFEST_INVALID bundle_hardlink",
            code == 2
            and isinstance(body, dict)
            and body.get("ok") is False
            and body.get("code") == "REVIEW_MANIFEST_INVALID"
            and body.get("reason") == "bundle_hardlink"
            and after_f6 == before_f6,
            "code=%s body=%s before=%s after=%s" % (code, body, before_f6, after_f6),
        )

        outside = world.root / "outside-sonnet.txt"
        outside.write_text("outside verdict\n", encoding="utf-8")
        e4_dir, e4_digest = write_bundle(world.root, "owner/name", 51, base, head)
        e4_item = item_row("owner/name", 51, base, head, e4_dir, e4_digest)
        e4_item["sonnet_review"] = str(outside)
        e4_path = write_manifest(world.root / "e4.json", [e4_item])
        before_e4 = ledger_counts()
        code, out = run_cli(["request", "--manifest", e4_path], session="sess-e4")
        body = last_json(out)
        after_e4 = ledger_counts()
        suite.check(
            "E4",
            "sonnet_review outside the bundle is REVIEW_MANIFEST_INVALID",
            code == 2
            and isinstance(body, dict)
            and body.get("ok") is False
            and body.get("code") == "REVIEW_MANIFEST_INVALID"
            and body.get("reason") == "sonnet_review_outside_bundle"
            and after_e4 == before_e4,
            "code=%s body=%s before=%s after=%s" % (code, body, before_e4, after_e4),
        )

        now = utc_ts(2026, 12, 10, 18, 0, 0)
        policy = arb.load_policy()
        limits = arb.effective_limits(policy)
        with arb._db() as conn:
            with arb._Tx(conn):
                conn.execute(
                    """INSERT INTO requests (
                           request_id, session_id, task_id, candidate_key, trigger,
                           reason_code, state, created, updated, candidate_type
                       ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    (
                        "esc-null-type",
                        "sess-null",
                        "task-null",
                        "key-null",
                        "T04",
                        "REPEATED_DISTINCT_FAILURE",
                        "CANDIDATE",
                        now,
                        now,
                        None,
                    ),
                )
                blocked_same = arb._judgment_blocked(conn, limits, "sess-null", "task-null")
                counted_null = conn.execute(
                    "SELECT COUNT(*) AS n FROM requests WHERE session_id=? AND IFNULL(state,'')!='CANCELLED' "
                    + arb._NOT_UNJUDGED_REPLAN + " " + arb._NOT_REVIEW_BATCH,
                    ("sess-null",),
                ).fetchone()["n"]
        suite.check(
            "E6",
            "NULL candidate_type still counts in _judgment_blocked",
            blocked_same is True and counted_null == 1,
            "blocked=%s n=%s" % (blocked_same, counted_null),
        )
    finally:
        world.close()


def decision_body(request_id, decision, execution_scope="analysis only"):
    return {
        "schema_version": 1,
        "request_id": request_id,
        "decision": decision,
        "recommended_model": "opus",
        "reason_code": "REASONING_COMPLEXITY",
        "rationale": "needs a closer look",
        "evidence_used": ["note"],
        "execution_scope": execution_scope,
        "suggested_next_step": "follow the decision",
    }


def completed_judge_payload(request_id, tool_use_id, session_id, decision, execution_scope="analysis only"):
    text = json.dumps(decision_body(request_id, decision, execution_scope), separators=(",", ":"))
    return {
        "session_id": session_id,
        "tool_use_id": tool_use_id,
        "transcript_path": "/tmp/missing-transcript.jsonl",
        "tool_response": {
            "status": "completed",
            "agentId": "a" + "1" * 16,
            "resolvedModel": "claude-opus-5-5",
            "content": [{"type": "text", "text": text}],
        },
    }


def async_judge_payload(tool_use_id, session_id, agent_id):
    return {
        "session_id": session_id,
        "tool_use_id": tool_use_id,
        "transcript_path": "/tmp/missing-transcript.jsonl",
        "tool_response": {
            "status": "async_launched",
            "isAsync": True,
            "agentId": agent_id,
            "resolvedModel": "claude-opus-5-5",
        },
    }


def handback_payload(session_id, agent_id, request_id, decision, execution_scope="analysis only"):
    text = json.dumps(decision_body(request_id, decision, execution_scope), separators=(",", ":"))
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "SubagentHandback",
        "session_id": session_id,
        "cwd": "/tmp",
        "transcript_path": "/tmp/missing-transcript.jsonl",
        "agent_id": agent_id,
        "agent_type": "opus-judge",
        "tool_use_id": "hb1",
        "tool_input": {"message": text},
        "tool_response": {"success": True, "message": "Report delivered to your caller."},
    }


def request_running_batch(world, session, items, reason="batch"):
    path = write_manifest(world.root / ("%s.json" % session), items, reason=reason)
    code, out = run_cli(["request", "--manifest", path], session=session)
    body = last_json(out)
    if code != 0 or not isinstance(body, dict) or not body.get("request_id"):
        return None, None, None, code, out
    request_id = body["request_id"]
    batch_id = body["batch_id"]
    tool_use_id = "judge-" + request_id
    begun = arb.begin_judge_reference(session, request_id, tool_use_id)
    if not isinstance(begun, dict) or begun.get("state") != "JUDGE_RUNNING":
        return request_id, batch_id, None, code, "begin_judge failed: %s" % begun
    return request_id, batch_id, tool_use_id, code, out


def three_items(world, pr_start=100):
    base = "a" * 40
    head = "b" * 40
    items = []
    for offset in range(3):
        pr = pr_start + offset
        input_dir, digest = write_bundle(world.root, "owner/name", pr, base, head)
        items.append(item_row("owner/name", pr, base, head, input_dir, digest))
    return items


def global_session_counters(session_id):
    with arb._db() as conn:
        judgments = conn.execute(
            "SELECT COUNT(*) AS n FROM requests WHERE session_id=? AND IFNULL(state,'')!='CANCELLED' "
            + arb._NOT_UNJUDGED_REPLAN + " " + arb._NOT_REVIEW_BATCH,
            (session_id,),
        ).fetchone()["n"]
        grants = conn.execute(
            """SELECT COUNT(*) AS n FROM grants g
               JOIN requests r ON r.request_id = g.request_id
               WHERE r.session_id=?""",
            (session_id,),
        ).fetchone()["n"]
        grant_ready = conn.execute(
            "SELECT COUNT(*) AS n FROM requests WHERE session_id=? AND state='GRANT_READY'",
            (session_id,),
        ).fetchone()["n"]
        running = conn.execute(
            """SELECT COUNT(*) AS n FROM agent_runs
               WHERE session_id=? AND kind='escalated' AND status NOT IN ('completed', 'failed')""",
            (session_id,),
        ).fetchone()["n"]
        return {
            "grant_ready": int(grant_ready),
            "grants": int(grants),
            "judgments": int(judgments),
            "running_workers": int(running),
        }


def batch_snapshot(batch_id):
    with arb._db() as conn:
        lane.ensure_lane_schema(conn)
        batch = conn.execute(
            "SELECT * FROM review_batches WHERE batch_id=?", (batch_id,)
        ).fetchone()
        items = list(conn.execute(
            "SELECT * FROM review_items WHERE batch_id=? ORDER BY item_no",
            (batch_id,),
        ))
        budget = list(conn.execute(
            "SELECT * FROM review_budget WHERE batch_id=? ORDER BY item_no",
            (batch_id,),
        ))
        grants = list(conn.execute(
            """SELECT g.* FROM grants g
               JOIN review_batches b ON b.request_id = g.request_id
               WHERE b.batch_id=?""",
            (batch_id,),
        ))
        events = list(conn.execute(
            "SELECT event, detail_json FROM events WHERE event IN ('review_batch_judged','review_grant_issued')"
        ))
        return batch, items, budget, grants, events


def disable_lane(world):
    path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["enabled"] = False
    path.write_text(json.dumps(data), encoding="utf-8")


def set_lane_limits(world, **updates):
    path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
    data = shipped_dict()
    data["enabled"] = True
    for key, value in updates.items():
        data["limits"][key] = value
        if key in data.get("unattended", {}) and data["unattended"][key] > value:
            data["unattended"][key] = value
    path.write_text(json.dumps(data), encoding="utf-8")


def reset_enabled_lane(world):
    path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
    data = shipped_dict()
    data["enabled"] = True
    path.write_text(json.dumps(data), encoding="utf-8")


def test_batch_decision_ingest(suite):
    world = World()
    try:
        enable_lane(world)
        session = "sess-r20"
        items = three_items(world, 200)
        request_id, batch_id, tool_use_id, code, out = request_running_batch(
            world, session, items,
        )
        result = arb.ingest_judge_result(completed_judge_payload(
            request_id, tool_use_id, session, "ESCALATE", "review-items:1,3",
        ))
        batch, item_rows, budget, grants, events = batch_snapshot(batch_id)
        item_state = {int(row["item_no"]): row["state"] for row in item_rows}
        item_outcome = {int(row["item_no"]): row["outcome"] for row in item_rows}
        reserved_n = sum(1 for row in budget if row["state"] == "RESERVED")
        judged_events = [row for row in events if row["event"] == "review_batch_judged"]
        grant_events = [row for row in events if row["event"] == "review_grant_issued"]
        grant_details = [json.loads(row["detail_json"] or "{}") for row in grant_events]
        full_tokens = [
            row["grant_id"] for row in item_rows if row["grant_id"]
        ]
        leaked_token = any(
            token in (row["detail_json"] or "")
            for token in full_tokens
            for row in grant_events
        )
        req_state = None
        with arb._db() as conn:
            req_state = conn.execute(
                "SELECT state FROM requests WHERE request_id=?", (request_id,)
            ).fetchone()["state"]
        suite.check(
            "R20",
            "ESCALATE review-items:1,3 grants 1 and 3, rejects 2, two reservations, batch APPROVED",
            code == 0
            and result.get("decision") == "ESCALATE"
            and batch is not None
            and batch["state"] == "APPROVED"
            and item_state.get(1) == "GRANTED"
            and item_state.get(3) == "GRANTED"
            and item_state.get(2) == "REJECTED"
            and item_outcome.get(2) == "not_approved"
            and reserved_n == 2
            and len(grants) == 0
            and req_state == "JUDGED_ESCALATE"
            and int(item_rows[0]["grant_uses_left"] or 0) == 1
            and item_rows[0]["grant_expires"] is not None
            and item_rows[0]["binding_digest"]
            and len(item_rows[0]["grant_id"] or "") == 32
            and judged_events
            and len(grant_events) == 2
            and all(detail.get("lane") == "pr-review" for detail in grant_details)
            and all(len(detail.get("grant_id") or "") == 8 for detail in grant_details)
            and not leaked_token,
            "result=%s batch=%s items=%s budget=%s grants=%s req=%s leaked=%s"
            % (
                result.get("decision"),
                None if batch is None else batch["state"],
                item_state,
                reserved_n,
                len(grants),
                req_state,
                leaked_token,
            ),
        )

        for label, scope in (
            ("empty suffix", "review-items:"),
            ("duplicate item", "review-items:1,1"),
            ("missing item", "review-items:9"),
            ("wrong prefix", "items:1"),
            ("empty string", ""),
        ):
            sess = "sess-r12-" + label.replace(" ", "-")
            req_id, b_id, tu_id, _code, _out = request_running_batch(
                world, sess, three_items(world, 210 + len(label)),
            )
            before_budget = 0
            with arb._db() as conn:
                before_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
            closed = arb.ingest_judge_result(completed_judge_payload(
                req_id, tu_id, sess, "ESCALATE", scope,
            ))
            batch, item_rows, budget, grants, _events = batch_snapshot(b_id)
            req_state = None
            with arb._db() as conn:
                req_state = conn.execute(
                    "SELECT state FROM requests WHERE request_id=?", (req_id,)
                ).fetchone()["state"]
                after_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
            suite.check(
                "R12",
                "malformed scope %s is FAILED_CLOSED with no grants" % label,
                closed.get("failed_closed") is True
                and req_state == "FAILED_CLOSED"
                and batch is not None
                and batch["state"] == "FAILED_CLOSED"
                and all(row["state"] != "GRANTED" for row in item_rows)
                and after_budget == before_budget
                and grants == [],
                "result=%s req=%s batch=%s items=%s budget=%s/%s"
                % (
                    closed,
                    req_state,
                    None if batch is None else batch["state"],
                    [row["state"] for row in item_rows],
                    before_budget,
                    after_budget,
                ),
            )

        set_lane_limits(world, max_reviews_per_session=1)
        sess = "sess-r14-session"
        req_id, b_id, tu_id, _code, _out = request_running_batch(
            world, sess, three_items(world, 230),
        )
        arb.ingest_judge_result(completed_judge_payload(
            req_id, tu_id, sess, "ESCALATE", "review-items:1,2,3",
        ))
        batch, item_rows, budget, grants, _events = batch_snapshot(b_id)
        granted = [row for row in item_rows if row["state"] == "GRANTED"]
        quota = [row for row in item_rows if row["outcome"] == "quota"]
        suite.check(
            "R14",
            "session budget 1 of 3 approved yields 1 GRANTED and 2 REJECTED quota",
            batch is not None
            and batch["state"] == "APPROVED"
            and len(granted) == 1
            and len(quota) == 2
            and len(budget) == 1
            and grants == [],
            "batch=%s granted=%s quota=%s budget=%s"
            % (
                None if batch is None else batch["state"],
                len(granted),
                len(quota),
                len(budget),
            ),
        )

        reset_enabled_lane(world)
        day_used = 0
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                day_used = conn.execute(
                    "SELECT COUNT(*) FROM review_budget WHERE utc_day=? AND state IN ('RESERVED','CONSUMED')",
                    (lane.utc_day(datetime.datetime.now(datetime.timezone.utc).timestamp()),),
                ).fetchone()[0]
        set_lane_limits(world, max_reviews_per_day=int(day_used) + 1)
        other = "sess-r14-other"
        req_id, b_id, tu_id, _code, _out = request_running_batch(
            world, other, three_items(world, 240)[:1],
        )
        arb.ingest_judge_result(completed_judge_payload(
            req_id, tu_id, other, "ESCALATE", "review-items:1",
        ))
        sess = "sess-r14-day"
        req_id, b_id, tu_id, _code, _out = request_running_batch(
            world, sess, three_items(world, 243),
        )
        quota_result = arb.ingest_judge_result(completed_judge_payload(
            req_id, tu_id, sess, "ESCALATE", "review-items:1,2,3",
        ))
        batch, item_rows, budget, grants, _events = batch_snapshot(b_id)
        granted = [row for row in item_rows if row["state"] == "GRANTED"]
        quota = [row for row in item_rows if row["outcome"] == "quota"]
        req_state = None
        req_decision = None
        with arb._db() as conn:
            req_row = conn.execute(
                "SELECT state, decision FROM requests WHERE request_id=?", (req_id,)
            ).fetchone()
            req_state = req_row["state"]
            req_decision = req_row["decision"]
        suite.check(
            "R14",
            "daily budget 1 across two sessions rejects the rest as quota",
            batch is not None
            and batch["state"] == "DENIED"
            and len(granted) == 0
            and len(quota) == 3
            and grants == []
            and quota_result.get("decision") == "STOP"
            and quota_result.get("reason") == "review_quota"
            and req_state == "JUDGED_STOP",
            "batch=%s granted=%s quota=%s budget=%s result=%s req=%s"
            % (
                None if batch is None else batch["state"],
                len(granted),
                len(quota),
                len(budget),
                quota_result.get("decision"),
                req_state,
            ),
        )
        suite.check(
            "G1",
            "all-quota request is JUDGED_STOP and not in requests_open",
            req_state == "JUDGED_STOP" and req_id not in open_request_ids(),
            "req=%s open=%s" % (req_state, req_id in open_request_ids()),
        )
        suite.check(
            "H1",
            "requests.decision is STOP for review_quota",
            req_decision == "STOP",
            "decision=%s" % req_decision,
        )

        reset_enabled_lane(world)
        for decision in ("CONTINUE", "RETRY", "STOP"):
            sess = "sess-" + decision.lower()
            req_id, b_id, tu_id, _code, _out = request_running_batch(
                world, sess, three_items(world, 250 + len(decision)),
            )
            before_budget = 0
            with arb._db() as conn:
                before_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
            result = arb.ingest_judge_result(completed_judge_payload(
                req_id, tu_id, sess, decision,
            ))
            batch, item_rows, budget, grants, _events = batch_snapshot(b_id)
            req_state = None
            with arb._db() as conn:
                req_state = conn.execute(
                    "SELECT state FROM requests WHERE request_id=?", (req_id,)
                ).fetchone()["state"]
                after_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
            suite.check(
                "DNY",
                "%s denies the batch, rejects items, and reserves nothing" % decision,
                result.get("decision") == decision
                and req_state == "JUDGED_" + decision
                and batch is not None
                and batch["state"] == "DENIED"
                and all(row["state"] == "REJECTED" for row in item_rows)
                and all(row["outcome"] == "judge_" + decision for row in item_rows)
                and after_budget == before_budget
                and grants == [],
                "result=%s req=%s batch=%s items=%s"
                % (result.get("decision"), req_state, None if batch is None else batch["state"], [row["outcome"] for row in item_rows]),
            )

        sess = "sess-lane-off-ingest"
        req_id, b_id, tu_id, _code, _out = request_running_batch(
            world, sess, three_items(world, 260),
        )
        disable_lane(world)
        before_budget = 0
        with arb._db() as conn:
            before_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
        result = arb.ingest_judge_result(completed_judge_payload(
            req_id, tu_id, sess, "ESCALATE", "review-items:1,2,3",
        ))
        batch, item_rows, budget, grants, _events = batch_snapshot(b_id)
        req_state = None
        req_decision = None
        with arb._db() as conn:
            req_row = conn.execute(
                "SELECT state, decision FROM requests WHERE request_id=?", (req_id,)
            ).fetchone()
            req_state = req_row["state"]
            req_decision = req_row["decision"]
            after_budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
        suite.check(
            "OFF",
            "lane off at ingest denies the batch and reserves nothing",
            result.get("decision") == "STOP"
            and result.get("reason") == "review_lane_off"
            and req_state == "JUDGED_STOP"
            and req_id not in open_request_ids()
            and batch is not None
            and batch["state"] == "DENIED"
            and all(row["state"] == "REJECTED" and row["outcome"] == "lane_off" for row in item_rows)
            and after_budget == before_budget
            and grants == [],
            "result=%s req=%s batch=%s items=%s budget=%s/%s open=%s"
            % (
                result.get("decision"),
                req_state,
                None if batch is None else batch["state"],
                [row["outcome"] for row in item_rows],
                before_budget,
                after_budget,
                req_id in open_request_ids(),
            ),
        )
        suite.check(
            "H1",
            "requests.decision is STOP for review_lane_off",
            req_decision == "STOP",
            "decision=%s" % req_decision,
        )

        enable_lane(world)
        sess = "sess-r32"
        before = global_session_counters(sess)
        req_id, b_id, tu_id, _code, _out = request_running_batch(
            world, sess, three_items(world, 270),
        )
        arb.ingest_judge_result(completed_judge_payload(
            req_id, tu_id, sess, "ESCALATE", "review-items:1,3",
        ))
        after_cycle = global_session_counters(sess)
        seeded = arb.register_candidate(
            session_id=sess,
            task_id="global-worker",
            trigger="T04",
            reason_code="REPEATED_DISTINCT_FAILURE",
            summary="global worker after lane cycle",
        )
        global_id = seeded["request"]["request_id"]
        promoted = arb.promote_pending(global_id)
        begun = arb.begin_judge_reference(sess, global_id, "judge-" + global_id)
        global_result = arb.ingest_judge_result(completed_judge_payload(
            global_id, "judge-" + global_id, sess, "ESCALATE", "analysis only",
        ))
        after_global = global_session_counters(sess)
        global_grant_n = 0
        global_state = None
        with arb._db() as conn:
            global_state = conn.execute(
                "SELECT state FROM requests WHERE request_id=?", (global_id,)
            ).fetchone()["state"]
            global_grant_n = conn.execute(
                "SELECT COUNT(*) FROM grants WHERE request_id=?", (global_id,)
            ).fetchone()[0]
        suite.check(
            "R32",
            "lane cycle leaves global counters unchanged; a later non-lane ESCALATE still gets a grant",
            before == after_cycle
            and after_cycle["grants"] == 0
            and after_cycle["grant_ready"] == 0
            and isinstance(promoted, dict)
            and isinstance(begun, dict)
            and global_result.get("decision") == "ESCALATE"
            and global_state == "GRANT_READY"
            and global_grant_n == 1
            and after_global["grants"] == before["grants"] + 1
            and after_global["grant_ready"] == before["grant_ready"] + 1,
            "before=%s after_cycle=%s after_global=%s state=%s grants=%s begun=%s"
            % (before, after_cycle, after_global, global_state, global_grant_n, None if begun is None else begun.get("state")),
        )

        sess = "sess-handback"
        req_id, b_id, tu_id, _code, _out = request_running_batch(
            world, sess, three_items(world, 280),
        )
        agent_id = "a" + "c" * 16
        arb.ingest_judge_result(async_judge_payload(tu_id, sess, agent_id))
        handed = arb.ingest_handback_decision(handback_payload(
            sess, agent_id, req_id, "ESCALATE", "review-items:1,3",
        ))
        batch, item_rows, budget, grants, _events = batch_snapshot(b_id)
        item_state = {int(row["item_no"]): row["state"] for row in item_rows}
        req_state = None
        with arb._db() as conn:
            req_state = conn.execute(
                "SELECT state FROM requests WHERE request_id=?", (req_id,)
            ).fetchone()["state"]
        suite.check(
            "HB",
            "handback ingest routes REVIEW_BATCH to the lane",
            handed.get("decision") == "ESCALATE"
            and req_state == "JUDGED_ESCALATE"
            and batch is not None
            and batch["state"] == "APPROVED"
            and item_state.get(1) == "GRANTED"
            and item_state.get(3) == "GRANTED"
            and item_state.get(2) == "REJECTED"
            and grants == [],
            "result=%s req=%s batch=%s items=%s" % (
                handed.get("decision"),
                req_state,
                None if batch is None else batch["state"],
                item_state,
            ),
        )

        set_lane_limits(world, max_reviews_per_day=40, max_batches_per_session=8)
        fg_sess = "sess-g2-fg"
        fg_req, fg_batch, fg_tu, _code, _out = request_running_batch(
            world, fg_sess, three_items(world, 290),
        )
        fg_result = arb.ingest_judge_result(completed_judge_payload(
            fg_req, fg_tu, fg_sess, "ESCALATE", "review-items:1,3",
        ))
        fg_text = post_decision_text(fg_result)
        hb_text = post_decision_text(handed)
        for label, text in (("foreground", fg_text), ("handback", hb_text)):
            suite.check(
                "G2",
                "%s path renders REVIEW_BATCH_APPROVED without global escalate wording" % label,
                "REVIEW_BATCH_APPROVED" in text
                and "granted=1,3" in text
                and "2(not_approved)" in text
                and "one-use grant" not in text
                and "ARBITRATION-GRANT" not in text
                and "decision=ESCALATE" not in text
                and "launch the worker with grant" not in text,
                text[:360],
            )

        close_sess = "sess-g1-close"
        close_req, close_batch, close_tu, _code, _out = request_running_batch(
            world, close_sess, three_items(world, 300),
        )
        arb.ingest_judge_result(completed_judge_payload(
            close_req, close_tu, close_sess, "ESCALATE", "review-items:1,3",
        ))
        suite.check(
            "G1",
            "granted request stays open in JUDGED_ESCALATE while items are live",
            close_req in open_request_ids(),
            "open=%s" % (close_req in open_request_ids(),),
        )
        policy = lane.load_lane_policy()
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                conn.execute(
                    "UPDATE review_items SET grant_expires=? WHERE batch_id=? AND state='GRANTED'",
                    (now - 1, close_batch),
                )
                lane.sweep_lane(conn, policy, now)
                batch_state = conn.execute(
                    "SELECT state FROM review_batches WHERE batch_id=?",
                    (close_batch,),
                ).fetchone()["state"]
                req_state = conn.execute(
                    "SELECT state FROM requests WHERE request_id=?",
                    (close_req,),
                ).fetchone()["state"]
        suite.check(
            "G1",
            "sweep_lane closes a finished batch and expires the request",
            batch_state == "CLOSED"
            and req_state == "EXPIRED"
            and close_req not in open_request_ids(),
            "batch=%s req=%s open=%s" % (batch_state, req_state, close_req in open_request_ids()),
        )
        global_policy = arb.load_policy()
        now = datetime.datetime.now(datetime.timezone.utc).timestamp()
        with arb._db() as conn:
            with arb._Tx(conn):
                conn.execute(
                    "UPDATE requests SET created=? WHERE request_id=?",
                    (now - 8 * 86400, close_req),
                )
                conn.execute("DELETE FROM meta WHERE key='last_purge'")
                arb._purge(conn, now, global_policy)
                leftover = conn.execute(
                    "SELECT 1 FROM requests WHERE request_id=?",
                    (close_req,),
                ).fetchone()
        suite.check(
            "G1",
            "EXPIRED review-batch request is purged after retention",
            leftover is None,
            "leftover=%s" % leftover,
        )

        now = utc_ts(2026, 12, 10, 20, 0, 0)
        policy = lane.load_lane_policy()
        with arb._db() as conn:
            with arb._Tx(conn):
                lane.ensure_lane_schema(conn)
                insert_batch(conn, "b-s5-exp", "sess-sw-s5", "APPROVED", now - 100, now + 600)
                insert_item(conn, "b-s5-exp", 1, "GRANTED", now, grant_expires=now - 1)
                lane.reserve(conn, lane.effective_lane_limits(policy), "sess-sw-s5", "b-s5-exp", [1], now)
                lane.sweep_lane(conn, policy, now)
                item = conn.execute(
                    "SELECT state FROM review_items WHERE batch_id=? AND item_no=1",
                    ("b-s5-exp",),
                ).fetchone()
                budget_row = conn.execute(
                    "SELECT state FROM review_budget WHERE batch_id=? AND item_no=1",
                    ("b-s5-exp",),
                ).fetchone()
        suite.check(
            "SW",
            "sweep_lane expires a grant past grant_expires and releases its reservation",
            item is not None
            and item["state"] == "GRANT_EXPIRED"
            and budget_row is not None
            and budget_row["state"] == "RELEASED",
            "item=%s budget=%s" % (
                None if item is None else item["state"],
                None if budget_row is None else budget_row["state"],
            ),
        )

        project = world.root / "judge-proj"
        project.mkdir()
        dest = world.home / ".claude" / "agents" / "opus-judge.md"
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT.parent / "agents" / "opus-judge.md", dest)
        status = _agent_model.judge_definition_status({"cwd": str(project)}, "opus-judge")
        text = dest.read_text(encoding="utf-8")
        suite.check(
            "REG",
            "edited real opus-judge.md still has a valid judge identity",
            status == "ok"
            and text.startswith("---\nname: opus-judge\n")
            and "model: opus\n" in text.split("---", 2)[1]
            and "tools: Read\n" in text.split("---", 2)[1]
            and "candidate_type: REVIEW_BATCH" in text,
            "status=%s" % status,
        )
    finally:
        world.close()


class _Proc:
    def __init__(self, code, stdout, stderr):
        self.returncode = code
        self.stdout = stdout
        self.stderr = stderr


def run_gate(payload, extra=None):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return subprocess.run(
        [sys.executable, str(GATE)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )


def _load_gate():
    spec = importlib.util.spec_from_file_location(
        "opus_gate_review_lane", ROOT / "opus-arbitration-gate.py",
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def run_gate_inprocess(gate, payload, extra=None):
    saved = dict(os.environ)
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    old_in, old_out, old_err = sys.stdin, sys.stdout, sys.stderr
    sys.stdin = io.StringIO(json.dumps(payload))
    sys.stdout = io.StringIO()
    sys.stderr = io.StringIO()
    os.environ.clear()
    os.environ.update(env)
    try:
        code = gate.main()
        return _Proc(code, sys.stdout.getvalue(), sys.stderr.getvalue())
    finally:
        sys.stdin, sys.stdout, sys.stderr = old_in, old_out, old_err
        os.environ.clear()
        os.environ.update(saved)


def verdict(proc):
    if proc.returncode != 0:
        return "exit:%s" % proc.returncode, proc.stderr
    text = proc.stdout.strip()
    if text == "":
        if proc.stderr != "":
            return "stderr", proc.stderr
        return "allow", ""
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return "bad-json", text
    hook = data.get("hookSpecificOutput") or {}
    return hook.get("permissionDecision"), hook.get("permissionDecisionReason") or ""


def install_test_reviewer(world, tools="Read, Grep, Glob", model="opus"):
    path = world.home / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME)
    _write_reviewer(path, name=REVIEWER_NAME, model=model, tools=tools)
    return path


def ensure_project(world):
    project = world.root / "project"
    project.mkdir(parents=True, exist_ok=True)
    return project


def grant_header(batch_id, item):
    return (
        "REVIEW-GRANT batch=%s item=%s repo=%s pr=%s base=%s head=%s inputs=%s digest=%s"
        % (
            batch_id,
            int(item["item_no"]),
            item["repo"],
            int(item["pr"]),
            item["base_sha"],
            item["head_sha"],
            item["input_dir"],
            item["input_digest"],
        )
    )


def reviewer_payload(
    project,
    session_id,
    prompt,
    tool_use_id,
    background=False,
    subagent=REVIEWER_NAME,
    model=None,
    agent_id=None,
):
    tool_input = {
        "description": "Opus review",
        "prompt": prompt,
        "subagent_type": subagent,
        "run_in_background": background,
    }
    if model is not None:
        tool_input["model"] = model
    data = {
        "session_id": session_id,
        "cwd": str(project),
        "hook_event_name": "PreToolUse",
        "tool_name": "Agent",
        "tool_input": tool_input,
        "tool_use_id": tool_use_id,
    }
    if agent_id:
        data["agent_id"] = agent_id
    return data


def item_map(batch_id):
    _batch, items, _budget, _grants, _events = batch_snapshot(batch_id)
    return {int(row["item_no"]): dict(row) for row in items}


def lane_table_counts():
    with arb._db() as conn:
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        batches = 0
        items = 0
        budget = 0
        if "review_batches" in names:
            batches = conn.execute("SELECT COUNT(*) FROM review_batches").fetchone()[0]
        if "review_items" in names:
            items = conn.execute("SELECT COUNT(*) FROM review_items").fetchone()[0]
        if "review_budget" in names:
            budget = conn.execute("SELECT COUNT(*) FROM review_budget").fetchone()[0]
        return {
            "batches": int(batches),
            "budget": int(budget),
            "items": int(items),
        }


def item_state_snapshot(batch_id):
    with arb._db() as conn:
        rows = list(conn.execute(
            """SELECT item_no, state, grant_uses_left, tool_use_id
               FROM review_items WHERE batch_id=? ORDER BY item_no""",
            (batch_id,),
        ))
        return [
            (
                int(row["item_no"]),
                row["state"],
                row["grant_uses_left"],
                row["tool_use_id"],
            )
            for row in rows
        ]


def denied_codes():
    with arb._db() as conn:
        rows = list(conn.execute(
            "SELECT detail_json FROM events WHERE event='review_denied' ORDER BY id"
        ))
    codes = []
    for row in rows:
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except json.JSONDecodeError:
            detail = {}
        codes.append(detail.get("code"))
    return codes


def budget_states(batch_id):
    with arb._db() as conn:
        return [
            row["state"]
            for row in conn.execute(
                "SELECT state FROM review_budget WHERE batch_id=? ORDER BY item_no",
                (batch_id,),
            )
        ]


def grant_batch(world, session, items, scope=None):
    request_id, batch_id, tool_use_id, code, out = request_running_batch(
        world, session, items,
    )
    if scope is None:
        nos = ",".join(str(i + 1) for i in range(len(items)))
        scope = "review-items:%s" % nos
    result = arb.ingest_judge_result(completed_judge_payload(
        request_id, tool_use_id, session, "ESCALATE", scope,
    ))
    return request_id, batch_id, result


def launch_item(project, session, batch_id, item, tool_use_id, **kwargs):
    prompt = grant_header(batch_id, item) + "\nreview this PR"
    payload = reviewer_payload(
        project, session, prompt, tool_use_id, **kwargs
    )
    return verdict(run_gate(payload))


def test_gate_launch(suite):
    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)

        sess = "sess-r01"
        items = three_items(world, 400)
        _req, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1,3",
        )
        before_counts = lane_table_counts()
        before_states = item_state_snapshot(batch_id)
        for flag, label in ((False, "foreground"), (True, "background")):
            kind, reason = verdict(run_gate(reviewer_payload(
                project, sess, "review without a grant header", "tu-r01-" + label,
                background=flag,
            )))
            suite.check(
                "R01",
                "reviewer launch %s with no header is denied and creates no lane rows" % label,
                kind == "deny"
                and reason.startswith("REVIEW_GRANT_MISSING")
                and lane_table_counts() == before_counts
                and item_state_snapshot(batch_id) == before_states,
                "kind=%s reason=%s counts=%s states=%s" % (
                    kind, reason, lane_table_counts(), item_state_snapshot(batch_id),
                ),
            )

        granted = item_map(batch_id)
        kind, reason = launch_item(
            project, sess, batch_id, granted[1], "tu-r21",
        )
        kind_replay, reason_replay = launch_item(
            project, sess, batch_id, granted[1], "tu-r21",
        )
        uses = None
        budget = budget_states(batch_id)
        with arb._db() as conn:
            uses = conn.execute(
                "SELECT grant_uses_left, state FROM review_items WHERE batch_id=? AND item_no=1",
                (batch_id,),
            ).fetchone()
        consumed_n = sum(1 for state in budget if state == "CONSUMED")
        suite.check(
            "R21",
            "same tool_use_id replay is allowed and consumed once",
            kind == "allow"
            and kind_replay == "allow"
            and uses is not None
            and uses["state"] == "LAUNCHED"
            and int(uses["grant_uses_left"] or 0) == 0
            and consumed_n == 1,
            "first=%s replay=%s/%s uses=%s budget=%s" % (
                kind, kind_replay, reason_replay, None if uses is None else dict(uses), budget,
            ),
        )

        kind, reason = launch_item(
            project, sess, batch_id, granted[1], "tu-r02",
        )
        suite.check(
            "R02",
            "second launch of the same grant with a new tool_use_id is REVIEW_GRANT_MISSING",
            kind == "deny" and reason.startswith("REVIEW_GRANT_MISSING"),
            "kind=%s reason=%s" % (kind, reason),
        )

        rejected2 = item_map(batch_id)[2]
        kind2, reason2 = verdict(run_gate(reviewer_payload(
            project, sess, grant_header(batch_id, rejected2) + "\n", "tu-r03-hdr",
        )))
        bad_head = dict(granted[3])
        bad_head["head_sha"] = "c" * 40
        kind3, reason3 = verdict(run_gate(reviewer_payload(
            project, sess, grant_header(batch_id, bad_head) + "\n", "tu-r03-head",
        )))
        suite.check(
            "R03",
            "item-1 grant with an item-2 header, and a changed head, are REVIEW_SCOPE_MISMATCH",
            kind2 == "deny"
            and reason2.startswith("REVIEW_SCOPE_MISMATCH")
            and kind3 == "deny"
            and reason3.startswith("REVIEW_SCOPE_MISMATCH"),
            "item2=%s/%s head=%s/%s" % (kind2, reason2, kind3, reason3),
        )

        shadow = project / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME)
        _write_reviewer(shadow, tools="Read")
        kind, reason = launch_item(
            project, sess, batch_id, granted[3], "tu-r04",
        )
        suite.check(
            "R04",
            "project-shadowed reviewer is REVIEWER_SHADOWED",
            kind == "deny" and reason.startswith("REVIEWER_SHADOWED"),
            "kind=%s reason=%s" % (kind, reason),
        )
        shadow.unlink()

        user_file = world.home / ".claude" / "agents" / ("%s.md" % REVIEWER_NAME)
        for tools, label in (
            ("Read", "Read only"),
            ("Read, Grep, Glob, Bash", "extra Bash"),
            ("[]", "empty tools"),
        ):
            _write_reviewer(user_file, tools=tools)
            kind, reason = launch_item(
                project, sess, batch_id, granted[3], "tu-r05-" + label.replace(" ", ""),
            )
            suite.check(
                "R05",
                "invalid reviewer tools (%s) are REVIEWER_DEFINITION_INVALID" % label,
                kind == "deny" and reason.startswith("REVIEWER_DEFINITION_INVALID"),
                "kind=%s reason=%s" % (kind, reason),
            )
        _write_reviewer(user_file, extra="disallowedTools: Bash")
        kind, reason = launch_item(
            project, sess, batch_id, granted[3], "tu-r05-disallowed",
        )
        suite.check(
            "R05",
            "disallowedTools makes the reviewer REVIEWER_DEFINITION_INVALID",
            kind == "deny" and reason.startswith("REVIEWER_DEFINITION_INVALID"),
            "kind=%s reason=%s" % (kind, reason),
        )
        _write_reviewer(user_file, model="sonnet")
        kind, reason = launch_item(
            project, sess, batch_id, granted[3], "tu-r05-model",
        )
        suite.check(
            "R05",
            "non-opus reviewer model is REVIEWER_DEFINITION_INVALID",
            kind == "deny" and reason.startswith("REVIEWER_DEFINITION_INVALID"),
            "kind=%s reason=%s" % (kind, reason),
        )
        install_test_reviewer(world)

        kind, reason = launch_item(
            project, sess, batch_id, granted[3], "tu-r06", model="opus",
        )
        suite.check(
            "R06",
            "model param on a reviewer call is REVIEW_MODEL_OVERRIDE_DENIED",
            kind == "deny" and reason.startswith("REVIEW_MODEL_OVERRIDE_DENIED"),
            "kind=%s reason=%s" % (kind, reason),
        )

        header = grant_header(batch_id, granted[3]) + "\n"
        for other in ("general-purpose", "sonnet-pr-reviewer"):
            kind, reason = verdict(run_gate(reviewer_payload(
                project, sess, header, "tu-r07-" + other,
                subagent=other, model="opus",
            )))
            suite.check(
                "R07",
                "REVIEW-GRANT on %s with model opus is never allowed" % other,
                kind == "deny"
                and (
                    reason.startswith("REVIEW_AGENT_MISMATCH")
                    or reason.startswith("ARBITRATION_REQUIRED")
                ),
                "kind=%s reason=%s" % (kind, reason),
            )

        kind, reason = verdict(run_gate(reviewer_payload(
            project, sess, header, "tu-r15", agent_id="nested-agent-1",
        )))
        suite.check(
            "R15",
            "nested reviewer launch is OPUS_NESTED_DENIED",
            kind == "deny" and reason.startswith("OPUS_NESTED_DENIED"),
            "kind=%s reason=%s" % (kind, reason),
        )

        diff_path = Path(granted[3]["input_dir"]) / "pr.diff"
        original_diff = diff_path.read_text(encoding="utf-8")
        diff_path.write_text(original_diff + "x", encoding="utf-8")
        kind, reason = launch_item(
            project, sess, batch_id, granted[3], "tu-r17",
        )
        suite.check(
            "R17",
            "changed pr.diff after approval is REVIEW_INPUT_CHANGED",
            kind == "deny" and reason.startswith("REVIEW_INPUT_CHANGED"),
            "kind=%s reason=%s" % (kind, reason),
        )
        diff_path.write_text(original_diff, encoding="utf-8")

        disable_lane(world)
        kind_bg, reason_bg = verdict(run_gate(reviewer_payload(
            project, sess, header, "tu-r11-bg", background=True,
        )))
        kind_fg, reason_fg = verdict(run_gate(reviewer_payload(
            project, sess, header, "tu-r11-fg", background=False,
        )))
        suite.check(
            "R11",
            "lane disabled sends the reviewer down the global path",
            kind_bg == "deny"
            and reason_bg.startswith("OPUS_BACKGROUND_DENIED")
            and kind_fg == "deny"
            and (
                reason_fg.startswith("ARBITRATION_REQUIRED")
                or reason_fg.startswith("OPUS_BACKGROUND_DENIED")
            ),
            "bg=%s/%s fg=%s/%s" % (kind_bg, reason_bg, kind_fg, reason_fg),
        )
        enable_lane(world)

        arb.write_switch("disabled")
        kind, reason = launch_item(
            project, sess, batch_id, granted[3], "tu-r11-sw",
        )
        suite.check(
            "R11",
            "global switch off does not lane-allow a reviewer",
            kind == "deny" and reason.startswith("OPUS_DENIED"),
            "kind=%s reason=%s" % (kind, reason),
        )
        arb.write_switch("active")

        policy_path = world.home / ".claude" / "hooks" / "data" / "opus-arbitration-policy.json"
        saved_policy = policy_path.read_text(encoding="utf-8")
        policy_path.unlink()
        kind, reason = launch_item(
            project, sess, batch_id, granted[3], "tu-r11-pol",
        )
        suite.check(
            "R11",
            "missing global policy does not lane-allow a reviewer",
            kind == "deny" and reason.startswith("OPUS_DENIED"),
            "kind=%s reason=%s" % (kind, reason),
        )
        policy_path.write_text(saved_policy, encoding="utf-8")

        kind_strict, reason_strict = verdict(run_gate(
            reviewer_payload(
                project, sess, grant_header(batch_id, granted[3]) + "\n",
                "tu-r11-strict2",
            ),
            extra={"CLAUDE_ROUTING_MODE": "strict"},
        ))
        suite.check(
            "R11",
            "strict mode does not lane-allow a reviewer",
            kind_strict == "deny" and reason_strict.startswith("OPUS_DENIED"),
            "kind=%s reason=%s" % (kind_strict, reason_strict),
        )

        kind, reason = verdict(run_gate(reviewer_payload(
            project, sess, "plain opus worker", "tu-r31",
            subagent="general-purpose", model="opus", background=True,
        )))
        suite.check(
            "R31",
            "general-purpose model opus run_in_background stays OPUS_BACKGROUND_DENIED",
            kind == "deny" and reason.startswith("OPUS_BACKGROUND_DENIED"),
            "kind=%s reason=%s" % (kind, reason),
        )

        sess32 = "sess-r32"
        before32 = global_session_counters(sess32)
        items32 = three_items(world, 430)
        _req32, batch32, _res32 = grant_batch(
            world, sess32, items32, scope="review-items:1",
        )
        granted32 = item_map(batch32)
        kind32, reason32 = launch_item(
            project, sess32, batch32, granted32[1], "tu-r32",
        )
        after32 = global_session_counters(sess32)
        suite.check(
            "R32",
            "a full launch cycle leaves global grant, judgment and worker counters unchanged",
            kind32 == "allow" and before32 == after32,
            "kind=%s reason=%s before=%s after=%s" % (kind32, reason32, before32, after32),
        )

        shipped = hashlib.sha256(POLICY.read_bytes()).hexdigest()
        live = hashlib.sha256(
            (world.home / ".claude" / "hooks" / "data" / "opus-arbitration-policy.json").read_bytes()
        ).hexdigest()
        suite.check(
            "R33",
            "global policy file is byte-identical",
            shipped == GLOBAL_POLICY_SHA and live == GLOBAL_POLICY_SHA,
            "shipped=%s live=%s" % (shipped, live),
        )

        set_lane_limits(
            world,
            max_concurrent_reviewers_per_session=2,
            max_items_per_batch=4,
            max_batches_per_session=4,
            max_batch_judgments_per_session=4,
            max_reviews_per_session=8,
            max_reviews_per_day=20,
        )
        seq_sess = "sess-r08-seq"
        seq_items = three_items(world, 490)
        _req_s, batch_s, _res_s = grant_batch(
            world, seq_sess, seq_items, scope="review-items:1,2,3",
        )
        granted_s = item_map(batch_s)
        k1, r1 = launch_item(project, seq_sess, batch_s, granted_s[1], "tu-r08-s1")
        k2, r2 = launch_item(project, seq_sess, batch_s, granted_s[2], "tu-r08-s2")
        k3, r3 = launch_item(project, seq_sess, batch_s, granted_s[3], "tu-r08-s3")
        suite.check(
            "R08",
            "a third concurrent launch is REVIEW_CONCURRENCY_LIMIT",
            k1 == "allow"
            and k2 == "allow"
            and k3 == "deny"
            and r3.startswith("REVIEW_CONCURRENCY_LIMIT"),
            "first=%s/%s second=%s/%s third=%s/%s" % (k1, r1, k2, r2, k3, r3),
        )

        conc_sess = "sess-r08"
        items_a = three_items(world, 500)
        items_b = three_items(world, 510)
        _req_a, batch_a, _res_a = grant_batch(
            world, conc_sess, items_a, scope="review-items:1,2,3",
        )
        _req_b, batch_b, _res_b = grant_batch(
            world, conc_sess, items_b, scope="review-items:1,2,3",
        )
        granted_a = item_map(batch_a)
        granted_b = item_map(batch_b)
        launches = (
            (batch_a, granted_a[1], "tu-r08-a1"),
            (batch_a, granted_a[2], "tu-r08-a2"),
            (batch_a, granted_a[3], "tu-r08-a3"),
            (batch_b, granted_b[1], "tu-r08-b1"),
            (batch_b, granted_b[2], "tu-r08-b2"),
            (batch_b, granted_b[3], "tu-r08-b3"),
        )

        def _one(spec):
            batch, item, tu_id = spec
            return launch_item(project, conc_sess, batch, item, tu_id)

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(_one, launches))
        allowed = [item for item in results if item[0] == "allow"]
        launched_n = 0
        with arb._db() as conn:
            launched_n = conn.execute(
                """SELECT COUNT(*) FROM review_items
                   WHERE batch_id IN (?, ?) AND state='LAUNCHED'""",
                (batch_a, batch_b),
            ).fetchone()[0]
        denied = [item for item in results if item[0] != "allow"]
        suite.check(
            "R08",
            "2 threads x 3 launches allow at most 2 while none has finished",
            len(results) == 6
            and 1 <= len(allowed) <= 2
            and int(launched_n) == len(allowed)
            and len(denied) == 6 - len(allowed)
            and all(item[1].startswith("REVIEW_CONCURRENCY_LIMIT") for item in denied),
            "allowed=%s launched=%s results=%s" % (len(allowed), launched_n, results),
        )

        reset_enabled_lane(world)
        install_test_reviewer(world)
        set_lane_limits(
            world,
            max_reviews_per_session=8,
            max_reviews_per_day=40,
            max_batches_per_session=4,
            max_batch_judgments_per_session=4,
        )
        unatt_sess = "sess-r16"
        unatt_items = three_items(world, 520)
        _req_u, batch_u, _res_u = grant_batch(
            world, unatt_sess, unatt_items, scope="review-items:1,3",
        )
        granted_u = item_map(batch_u)
        kind1, reason1 = verdict(run_gate(
            reviewer_payload(
                project, unatt_sess, grant_header(batch_u, granted_u[1]) + "\n",
                "tu-r16-1",
            ),
            extra={"CLAUDE_ROUTING_UNATTENDED": "1"},
        ))
        kind2, reason2 = verdict(run_gate(
            reviewer_payload(
                project, unatt_sess, grant_header(batch_u, granted_u[3]) + "\n",
                "tu-r16-2",
            ),
            extra={"CLAUDE_ROUTING_UNATTENDED": "1"},
        ))
        suite.check(
            "R16",
            "unattended mode applies concurrency limit 1",
            kind1 == "allow"
            and kind2 == "deny"
            and reason2.startswith("REVIEW_CONCURRENCY_LIMIT"),
            "first=%s/%s second=%s/%s" % (kind1, reason1, kind2, reason2),
        )

        boom_sess = "sess-boom"
        payload_boom = reviewer_payload(
            project, boom_sess, "REVIEW-GRANT placeholder", "tu-boom",
        )
        gate = _load_gate()
        original = lane.gate_launch

        def _boom(*_args, **_kwargs):
            raise RuntimeError("injected failure")

        lane.gate_launch = _boom
        try:
            proc = run_gate_inprocess(gate, payload_boom)
        finally:
            lane.gate_launch = original
        kind, reason = verdict(proc)
        suite.check(
            "ERR",
            "exception inside gate_launch is REVIEW_LANE_ERROR and never allow",
            kind == "deny"
            and reason.startswith("REVIEW_LANE_ERROR")
            and '"permissionDecision": "allow"' not in proc.stdout
            and '"permissionDecision":"allow"' not in proc.stdout,
            "kind=%s reason=%s stdout=%s" % (kind, reason, proc.stdout[:200]),
        )

        for attr in ("load_lane_policy", "is_lane_launch", "lane_active"):
            original_fn = getattr(lane, attr)

            def _raise(*_args, _name=attr, **_kwargs):
                raise RuntimeError("injected %s" % _name)

            setattr(lane, attr, _raise)
            try:
                proc = run_gate_inprocess(gate, payload_boom)
            finally:
                setattr(lane, attr, original_fn)
            kind, reason = verdict(proc)
            suite.check(
                "K1",
                "exception in %s is REVIEW_LANE_ERROR and never falls through" % attr,
                kind == "deny" and reason.startswith("REVIEW_LANE_ERROR"),
                "kind=%s reason=%s" % (kind, reason),
            )

        original_load = lane.load_lane_policy

        def _raise_load(*_args, **_kwargs):
            raise RuntimeError("load_lane_policy should not run")

        lane.load_lane_policy = _raise_load
        try:
            proc = run_gate_inprocess(gate, reviewer_payload(
                project, "sess-k1-nolan", "hello", "tu-k1-nolan",
                subagent="general-purpose",
                model="haiku",
            ))
        finally:
            lane.load_lane_policy = original_load
        kind, reason = verdict(proc)
        suite.check(
            "K1",
            "when maybe_lane is false the lane block does not load policy",
            kind == "allow",
            "kind=%s reason=%s" % (kind, reason),
        )

        install_test_reviewer(world, model="sonnet")
        kind, reason = verdict(run_gate(reviewer_payload(
            project, "sess-k1-sonnet", "REVIEW-GRANT placeholder", "tu-k1-sonnet",
        )))
        suite.check(
            "K1",
            "maybe_lane + active lane + sonnet reviewer is REVIEWER_DEFINITION_INVALID, not allow",
            kind == "deny" and reason.startswith("REVIEWER_DEFINITION_INVALID"),
            "kind=%s reason=%s" % (kind, reason),
        )
        install_test_reviewer(world)

        old_switch = arb.read_switch

        def boom_switch():
            raise RuntimeError("switch exploded")

        arb.read_switch = boom_switch
        try:
            for model_name in ("sonnet", "opus"):
                install_test_reviewer(world, model=model_name)
                proc = run_gate_inprocess(gate, reviewer_payload(
                    project, "sess-k1b-" + model_name,
                    "REVIEW-GRANT placeholder",
                    "tu-k1b-" + model_name,
                ))
                kind, reason = verdict(proc)
                suite.check(
                    "K1b",
                    "lane_active internal except with model %s is REVIEW_LANE_ERROR" % model_name,
                    kind == "deny" and reason.startswith("REVIEW_LANE_ERROR"),
                    "kind=%s reason=%s" % (kind, reason),
                )
        finally:
            arb.read_switch = old_switch

        disable_lane(world)
        install_test_reviewer(world, model="sonnet")
        kind_off_s, reason_off_s = verdict(run_gate(reviewer_payload(
            project, "sess-k1b-off-s", "REVIEW-GRANT placeholder", "tu-k1b-off-s",
        )))
        install_test_reviewer(world)
        kind_off_o, reason_off_o = verdict(run_gate(reviewer_payload(
            project, "sess-k1b-off-o", "REVIEW-GRANT placeholder", "tu-k1b-off-o",
            background=True,
        )))
        suite.check(
            "K1b",
            "lane disabled falls through to the global result",
            kind_off_s == "allow"
            and kind_off_o == "deny"
            and reason_off_o.startswith("OPUS_BACKGROUND_DENIED"),
            "sonnet=%s/%s opus-bg=%s/%s" % (
                kind_off_s, reason_off_s, kind_off_o, reason_off_o,
            ),
        )
        enable_lane(world)
        install_test_reviewer(world)

        k2_path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
        k2_data = json.loads(k2_path.read_text(encoding="utf-8"))
        k2_data["enabled"] = True
        k2_data["reviewer_agent_type"] = "custom-opus-pr-reviewer"
        k2_path.write_text(json.dumps(k2_data), encoding="utf-8")
        kind, reason = verdict(run_gate(reviewer_payload(
            project, "sess-k2", "plain review no header", "tu-k2",
            subagent="custom-opus-pr-reviewer",
        )))
        suite.check(
            "K2",
            "maybe_lane matches the policy reviewer_agent_type, not only the default",
            kind == "deny" and reason.startswith("REVIEW_GRANT_MISSING"),
            "kind=%s reason=%s" % (kind, reason),
        )

        k7_path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
        k7_data = json.loads(k7_path.read_text(encoding="utf-8"))
        k7_data["enabled"] = True
        k7_data["reviewer_agent_type"] = "general-purpose"
        k7_path.write_text(json.dumps(k7_data), encoding="utf-8")
        suite.check(
            "K7",
            "policy with reviewer_agent_type general-purpose loads as None",
            lane.load_lane_policy() is None,
            "",
        )
        original_load_k7 = lane.load_lane_policy

        def _raise_load_k7(*_args, **_kwargs):
            raise RuntimeError("load_lane_policy should not run for general-purpose")

        lane.load_lane_policy = _raise_load_k7
        try:
            proc = run_gate_inprocess(gate, reviewer_payload(
                project, "sess-k7-gp", "hello", "tu-k7-gp",
                subagent="general-purpose",
                model="haiku",
            ))
        finally:
            lane.load_lane_policy = original_load_k7
        kind, reason = verdict(proc)
        suite.check(
            "K7",
            "ordinary general-purpose calls never enter the lane block",
            kind == "allow",
            "kind=%s reason=%s" % (kind, reason),
        )

        reset_enabled_lane(world)
        set_lane_limits(
            world,
            max_concurrent_reviewers_per_session=2,
            max_items_per_batch=4,
            max_batches_per_session=8,
            max_batch_judgments_per_session=8,
            max_reviews_per_session=20,
            max_reviews_per_day=80,
        )

        k3_sess = "sess-k3"
        k3_items = three_items(world, 700)
        _req_k3, batch_k3, _res_k3 = grant_batch(
            world, k3_sess, k3_items, scope="review-items:1,2",
        )
        granted_k3 = item_map(batch_k3)
        k3_first, k3_first_reason = launch_item(
            project, k3_sess, batch_k3, granted_k3[1], "tu-k3",
        )
        k3_kind, k3_reason = verdict(run_gate(reviewer_payload(
            project, k3_sess, grant_header(batch_k3, granted_k3[2]) + "\n",
            "tu-k3",
        )))
        k3_states = {row[0]: row for row in item_state_snapshot(batch_k3)}
        suite.check(
            "K3",
            "replay with the same tool_use_id but a different item is REVIEW_SCOPE_MISMATCH",
            k3_first == "allow"
            and k3_kind == "deny"
            and k3_reason.startswith("REVIEW_SCOPE_MISMATCH")
            and k3_states[1][1] == "LAUNCHED"
            and k3_states[2][1] == "GRANTED"
            and k3_states[2][3] is None,
            "first=%s/%s replay=%s/%s states=%s" % (
                k3_first, k3_first_reason, k3_kind, k3_reason, k3_states,
            ),
        )

        k4_sess = "sess-k4"
        k4_items = three_items(world, 710)
        _req_k4, batch_k4, _res_k4 = grant_batch(
            world, k4_sess, k4_items, scope="review-items:1",
        )
        granted_k4 = item_map(batch_k4)
        with arb._db() as conn:
            with arb._Tx(conn):
                conn.execute(
                    "UPDATE review_items SET grant_expires=NULL WHERE batch_id=? AND item_no=1",
                    (batch_k4,),
                )
        k4_kind, k4_reason = launch_item(
            project, k4_sess, batch_k4, granted_k4[1], "tu-k4",
        )
        suite.check(
            "K4",
            "NULL grant_expires is treated as expired in gate_launch",
            k4_kind == "deny" and k4_reason.startswith("REVIEW_GRANT_MISSING"),
            "kind=%s reason=%s" % (k4_kind, k4_reason),
        )

        k5_sess = "sess-k5"
        k5_items = three_items(world, 720)
        _req_k5, batch_k5, _res_k5 = grant_batch(
            world, k5_sess, k5_items, scope="review-items:1",
        )
        granted_k5 = item_map(batch_k5)
        k5_header = grant_header(batch_k5, granted_k5[1])
        item_ascii = str(int(granted_k5[1]["item_no"]))
        item_arabic = "".join(chr(0x0660 + int(ch)) for ch in item_ascii)
        k5_bad = k5_header.replace(
            " item=%s " % item_ascii, " item=%s " % item_arabic, 1,
        )
        k5_kind, k5_reason = verdict(run_gate(reviewer_payload(
            project, k5_sess, k5_bad + "\n", "tu-k5",
        )))
        suite.check(
            "K5",
            "Unicode digits in the grant header are REVIEW_GRANT_MISSING",
            k5_kind == "deny"
            and k5_reason.startswith("REVIEW_GRANT_MISSING")
            and item_arabic in k5_bad
            and item_arabic != item_ascii,
            "kind=%s reason=%s header=%s" % (k5_kind, k5_reason, k5_bad),
        )
    finally:
        world.close()


def run_post(payload, extra=None):
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return subprocess.run(
        [sys.executable, str(POST)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        env=env,
        timeout=30,
        check=False,
    )


def post_agent_payload(
    project,
    session_id,
    prompt,
    tool_use_id,
    status="async_launched",
    agent_id="a" + "1" * 16,
    resolved_model="claude-opus-5-5",
    subagent=REVIEWER_NAME,
    event="PostToolUse",
    extra_response=None,
):
    tool_input = {
        "description": "Opus review",
        "prompt": prompt,
        "subagent_type": subagent,
    }
    response = {
        "agentId": agent_id,
        "canContinueAgent": True,
        "isAsync": status == "async_launched",
        "outputFile": "/tmp/review-out.jsonl",
        "prompt": prompt,
        "resolvedModel": resolved_model,
        "status": status,
    }
    if extra_response:
        response.update(extra_response)
    return {
        "cwd": str(project),
        "hook_event_name": event,
        "session_id": session_id,
        "tool_input": tool_input,
        "tool_name": "Agent",
        "tool_response": response,
        "tool_use_id": tool_use_id,
    }


def post_failure_payload(project, session_id, prompt, tool_use_id, subagent=REVIEWER_NAME):
    data = post_agent_payload(
        project, session_id, prompt, tool_use_id, subagent=subagent, event="PostToolUseFailure",
    )
    data["tool_response"] = {"error": "launch failed"}
    return data


def reviewer_stop_payload(
    session_id,
    agent_id,
    agent_type=REVIEWER_NAME,
    message="severity: none\nverdict: approve",
    transcript="/tmp/agent-transcript.jsonl",
):
    return {
        "agent_id": agent_id,
        "agent_transcript_path": transcript,
        "agent_type": agent_type,
        "background_tasks": [],
        "hook_event_name": "SubagentStop",
        "last_assistant_message": message,
        "session_id": session_id,
    }


def item_by_tool_use(session_id, tool_use_id):
    with arb._db() as conn:
        row = conn.execute(
            """SELECT i.* FROM review_items i
               JOIN review_batches b ON b.batch_id = i.batch_id
               WHERE b.session_id=? AND i.tool_use_id=?""",
            (session_id, tool_use_id),
        ).fetchone()
        return dict(row) if row is not None else None


def named_events(*names):
    with arb._db() as conn:
        rows = list(conn.execute(
            "SELECT event, detail_json FROM events WHERE event IN (%s) ORDER BY id"
            % ",".join("?" * len(names)),
            names,
        ))
    out = []
    for row in rows:
        try:
            detail = json.loads(row["detail_json"] or "{}")
        except json.JSONDecodeError:
            detail = {}
        out.append((row["event"], detail))
    return out


def events_have_prompt(details, prompt):
    blob = json.dumps(details, ensure_ascii=False)
    if "REVIEW-GRANT" in blob:
        return True
    if isinstance(prompt, str) and prompt and prompt in blob:
        return True
    return False


def request_row(request_id):
    with arb._db() as conn:
        row = conn.execute(
            "SELECT state, decision FROM requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        return dict(row) if row is not None else None


def pending_stop_count(agent_id=None, session_id=None):
    with arb._db() as conn:
        if session_id and agent_id:
            return conn.execute(
                "SELECT COUNT(*) FROM review_pending_stop WHERE session_id=? AND agent_id=?",
                (session_id, agent_id),
            ).fetchone()[0]
        if agent_id:
            return conn.execute(
                "SELECT COUNT(*) FROM review_pending_stop WHERE agent_id=?",
                (agent_id,),
            ).fetchone()[0]
        return conn.execute("SELECT COUNT(*) FROM review_pending_stop").fetchone()[0]


def pending_stop_row(session_id, agent_id):
    with arb._db() as conn:
        row = conn.execute(
            "SELECT * FROM review_pending_stop WHERE session_id=? AND agent_id=?",
            (session_id, agent_id),
        ).fetchone()
        return dict(row) if row is not None else None


def test_post_tracking(suite):
    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        accepted = "claude-opus-5-5"
        agent_r25 = "a" + "c" * 16
        sess = "sess-r25"
        items = three_items(world, 600)
        req_id, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1,2,3",
        )
        granted = item_map(batch_id)
        prompt1 = grant_header(batch_id, granted[1]) + "\nreview this PR"
        k1, r1 = launch_item(project, sess, batch_id, granted[1], "tu-r25")
        proc = run_post(post_agent_payload(
            project, sess, prompt1, "tu-r25",
            agent_id=agent_r25, resolved_model=accepted,
        ))
        row = item_by_tool_use(sess, "tu-r25")
        leases = None
        with arb._db() as conn:
            leases = lane.active_leases(conn, sess, time.time())
        suite.check(
            "R25",
            "async_launched without run_in_background stores agentId and resolved_model; lease held",
            k1 == "allow"
            and proc.returncode == 0
            and row is not None
            and row["state"] == "LAUNCHED"
            and row["agent_id"] == agent_r25
            and row["resolved_model"] == accepted
            and int(leases or 0) >= 1
            and not events_have_prompt(named_events("review_model_alert", "review_completed"), prompt1),
            "kind=%s row=%s leases=%s rc=%s" % (k1, row, leases, proc.returncode),
        )

        replay = run_post(post_agent_payload(
            project, sess, prompt1, "tu-r25",
            agent_id=agent_r25, resolved_model=accepted,
        ))
        row_replay = item_by_tool_use(sess, "tu-r25")
        alert_n = len(named_events("review_model_alert"))
        suite.check(
            "R21",
            "replayed PostToolUse is idempotent",
            replay.returncode == 0
            and row_replay is not None
            and row_replay["state"] == "LAUNCHED"
            and row_replay["agent_id"] == agent_r25
            and row_replay["resolved_model"] == accepted
            and row_replay["lease_expires"] == row["lease_expires"]
            and alert_n == 0,
            "state=%s agent=%s model=%s alerts=%s" % (
                None if row_replay is None else row_replay["state"],
                None if row_replay is None else row_replay["agent_id"],
                None if row_replay is None else row_replay["resolved_model"],
                alert_n,
            ),
        )

        agent_r19 = "a" + "d" * 16
        prompt2 = grant_header(batch_id, granted[2]) + "\nreview this PR"
        k2, r2 = launch_item(project, sess, batch_id, granted[2], "tu-r19")
        proc19 = run_post(post_agent_payload(
            project, sess, prompt2, "tu-r19",
            agent_id=agent_r19, resolved_model="claude-sonnet-5-5",
        ))
        row19 = item_by_tool_use(sess, "tu-r19")
        alerts = named_events("review_model_alert")
        suite.check(
            "R19",
            "resolvedModel claude-sonnet-5-5 records model_alert and does not cancel",
            k2 == "allow"
            and proc19.returncode == 0
            and row19 is not None
            and row19["state"] == "LAUNCHED"
            and row19["outcome"] == "model_alert"
            and row19["resolved_model"] == "claude-sonnet-5-5"
            and any(ev == "review_model_alert" and d.get("lane") == "pr-review" for ev, d in alerts)
            and not events_have_prompt(alerts, prompt2),
            "row=%s alerts=%s rc=%s" % (row19, alerts, proc19.returncode),
        )
        replay19 = run_post(post_agent_payload(
            project, sess, prompt2, "tu-r19",
            agent_id=agent_r19, resolved_model="claude-sonnet-5-5",
        ))
        suite.check(
            "R21",
            "replayed model_alert PostToolUse does not duplicate the event",
            replay19.returncode == 0
            and len(named_events("review_model_alert")) == 1
            and item_by_tool_use(sess, "tu-r19")["state"] == "LAUNCHED",
            "alerts=%s" % len(named_events("review_model_alert")),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        set_lane_limits(
            world,
            max_concurrent_reviewers_per_session=2,
            max_items_per_batch=4,
            max_batches_per_session=4,
            max_batch_judgments_per_session=4,
            max_reviews_per_session=8,
            max_reviews_per_day=20,
        )
        sess = "sess-r22"
        items_a = three_items(world, 610)
        items_b = three_items(world, 620)
        req_a, batch_a, _res_a = grant_batch(
            world, sess, items_a, scope="review-items:1,2",
        )
        req_b, batch_b, _res_b = grant_batch(
            world, sess, items_b, scope="review-items:1",
        )
        granted_a = item_map(batch_a)
        granted_b = item_map(batch_b)
        agent_a1 = "a" + "e" * 16
        agent_a2 = "a" + "f" * 16
        k1, _r1 = launch_item(project, sess, batch_a, granted_a[1], "tu-r22-a1")
        k2, _r2 = launch_item(project, sess, batch_a, granted_a[2], "tu-r22-a2")
        prompt_a1 = grant_header(batch_a, granted_a[1]) + "\nreview"
        prompt_a2 = grant_header(batch_a, granted_a[2]) + "\nreview"
        run_post(post_agent_payload(
            project, sess, prompt_a1, "tu-r22-a1", agent_id=agent_a1,
        ))
        run_post(post_agent_payload(
            project, sess, prompt_a2, "tu-r22-a2", agent_id=agent_a2,
        ))
        k3, r3 = launch_item(project, sess, batch_b, granted_b[1], "tu-r22-b1")
        stop = run_post(reviewer_stop_payload(sess, agent_a1))
        k4, r4 = launch_item(project, sess, batch_b, granted_b[1], "tu-r22-b1")
        row_a1 = item_by_tool_use(sess, "tu-r22-a1")
        completed = named_events("review_completed")
        suite.check(
            "R22",
            "SubagentStop releases the lease so a second-batch launch is allowed",
            k1 == "allow"
            and k2 == "allow"
            and k3 == "deny"
            and r3.startswith("REVIEW_CONCURRENCY_LIMIT")
            and stop.returncode == 0
            and k4 == "allow"
            and row_a1 is not None
            and row_a1["state"] == "COMPLETED"
            and any(ev == "review_completed" and d.get("lane") == "pr-review" for ev, d in completed)
            and not events_have_prompt(completed, prompt_a1),
            "k1=%s k2=%s k3=%s/%s k4=%s/%s state=%s rc=%s" % (
                k1, k2, k3, r3, k4, r4,
                None if row_a1 is None else row_a1["state"],
                stop.returncode,
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        set_lane_limits(
            world,
            max_concurrent_reviewers_per_session=1,
            max_items_per_batch=4,
            max_batches_per_session=2,
            max_batch_judgments_per_session=2,
            max_reviews_per_session=4,
            max_reviews_per_day=12,
        )
        sess = "sess-r23"
        items = three_items(world, 630)
        _req, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1,2",
        )
        granted = item_map(batch_id)
        k1, r1 = launch_item(project, sess, batch_id, granted[1], "tu-r23-1")
        with arb._db() as conn:
            with arb._Tx(conn):
                conn.execute(
                    "UPDATE review_items SET lease_expires=? WHERE tool_use_id=?",
                    (time.time() - 1, "tu-r23-1"),
                )
        k2, r2 = launch_item(project, sess, batch_id, granted[2], "tu-r23-2")
        row1 = item_by_tool_use(sess, "tu-r23-1")
        suite.check(
            "R23",
            "lease expiry frees the slot with no SubagentStop",
            k1 == "allow"
            and k2 == "allow"
            and row1 is not None
            and row1["state"] == "LEASE_EXPIRED"
            and named_events("review_completed") == [],
            "k1=%s k2=%s/%s state=%s" % (k1, k2, r2, None if row1 is None else row1["state"]),
        )
        agent_late = "a" + "9" * 16
        prompt1 = grant_header(batch_id, granted[1]) + "\nreview"
        run_post(post_agent_payload(
            project, sess, prompt1, "tu-r23-1", agent_id=agent_late,
        ))
        late = run_post(reviewer_stop_payload(sess, agent_late))
        row1 = item_by_tool_use(sess, "tu-r23-1")
        late_events = named_events("review_completed_late")
        suite.check(
            "R23",
            "late SubagentStop after LEASE_EXPIRED is recorded and does not change state",
            late.returncode == 0
            and row1 is not None
            and row1["state"] == "LEASE_EXPIRED"
            and any(ev == "review_completed_late" and d.get("lane") == "pr-review" for ev, d in late_events),
            "state=%s events=%s rc=%s" % (
                None if row1 is None else row1["state"], late_events, late.returncode,
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        sess = "sess-r26"
        items = three_items(world, 640)
        req_id, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1",
        )
        granted = item_map(batch_id)
        agent_id = "a" + "b" * 16
        prompt = grant_header(batch_id, granted[1]) + "\nreview this PR"
        k1, r1 = launch_item(project, sess, batch_id, granted[1], "tu-r26")
        stop = run_post(reviewer_stop_payload(sess, agent_id, message="findings: none"))
        pending_n = pending_stop_count(agent_id)
        pending_events = named_events("review_pending_stop")
        row_before = item_by_tool_use(sess, "tu-r26")
        posted = run_post(post_agent_payload(
            project, sess, prompt, "tu-r26", agent_id=agent_id,
        ))
        row_after = item_by_tool_use(sess, "tu-r26")
        batch, item_rows, budget, _grants, _events = batch_snapshot(batch_id)
        req = request_row(req_id)
        suite.check(
            "R26",
            "SubagentStop before PostToolUse is pending then applied as COMPLETED",
            k1 == "allow"
            and stop.returncode == 0
            and int(pending_n) == 1
            and row_before is not None
            and row_before["state"] == "LAUNCHED"
            and posted.returncode == 0
            and row_after is not None
            and row_after["state"] == "COMPLETED"
            and row_after["agent_id"] == agent_id
            and pending_stop_count(agent_id) == 0
            and any(ev == "review_pending_stop" and d.get("lane") == "pr-review" for ev, d in pending_events)
            and not events_have_prompt(pending_events, prompt),
            "pending=%s before=%s after=%s rc=%s/%s" % (
                pending_n,
                None if row_before is None else row_before["state"],
                None if row_after is None else row_after["state"],
                stop.returncode, posted.returncode,
            ),
        )
        suite.check(
            "CLS",
            "batch closes and the request becomes EXPIRED after every item finishes",
            batch is not None
            and batch["state"] == "CLOSED"
            and req is not None
            and req["state"] == "EXPIRED"
            and all(row["state"] in ("COMPLETED", "REJECTED") for row in item_rows),
            "batch=%s req=%s items=%s" % (
                None if batch is None else batch["state"],
                None if req is None else req["state"],
                [row["state"] for row in item_rows],
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        sess = "sess-fail"
        items = three_items(world, 650)
        _req, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1",
        )
        granted = item_map(batch_id)
        prompt = grant_header(batch_id, granted[1]) + "\nreview this PR"
        k1, r1 = launch_item(project, sess, batch_id, granted[1], "tu-fail")
        fail = run_post(post_failure_payload(project, sess, prompt, "tu-fail"))
        row = item_by_tool_use(sess, "tu-fail")
        budget = budget_states(batch_id)
        failed_events = named_events("review_failed")
        suite.check(
            "FL",
            "PostToolUseFailure marks FAILED and keeps the budget CONSUMED",
            k1 == "allow"
            and fail.returncode == 0
            and row is not None
            and row["state"] == "FAILED"
            and row["finished"] is not None
            and budget == ["CONSUMED"]
            and any(ev == "review_failed" and d.get("lane") == "pr-review" for ev, d in failed_events)
            and not events_have_prompt(failed_events, prompt),
            "state=%s budget=%s events=%s rc=%s" % (
                None if row is None else row["state"], budget, failed_events, fail.returncode,
            ),
        )
        fail2 = run_post(post_failure_payload(project, sess, prompt, "tu-fail"))
        suite.check(
            "R21",
            "replayed PostToolUseFailure stays FAILED once",
            fail2.returncode == 0
            and item_by_tool_use(sess, "tu-fail")["state"] == "FAILED"
            and len(named_events("review_failed")) == 1,
            "events=%s" % len(named_events("review_failed")),
        )
    finally:
        world.close()

    world = World()
    try:
        policy_path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
        policy_path.write_text("{not-json", encoding="utf-8")
        project = ensure_project(world)
        db = world.home / ".claude" / "logs" / "opus-arbitration" / "ledger.db"
        events_path = world.home / ".claude" / "logs" / "opus-arbitration" / "events.jsonl"
        stop = run_post(reviewer_stop_payload(
            "sess-ord-stop", "a" + "1" * 16, agent_type="general-purpose",
        ))
        suite.check(
            "ORD",
            "ordinary SubagentStop with a broken lane policy does not touch the ledger",
            stop.returncode == 0
            and not db.exists()
            and not events_path.exists(),
            "rc=%s db=%s events=%s" % (stop.returncode, db.exists(), events_path.exists()),
        )
        posted = run_post(post_agent_payload(
            project, "sess-ord-post", "plain prompt", "tu-ord",
            subagent="general-purpose",
        ))
        review_events = []
        if db.exists():
            review_events = named_events(
                "review_post_error",
                "review_completed",
                "review_failed",
                "review_model_alert",
                "review_pending_stop",
                "review_completed_late",
            )
        suite.check(
            "ORD",
            "ordinary PostToolUse of another agent with a broken lane policy has no review events",
            posted.returncode == 0
            and review_events == [],
            "rc=%s events=%s stderr=%s" % (
                posted.returncode, review_events, posted.stderr[:200],
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        sess = "sess-unit"
        items = three_items(world, 660)
        _req, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1",
        )
        granted = item_map(batch_id)
        prompt = grant_header(batch_id, granted[1]) + "\nreview"
        launch_item(project, sess, batch_id, granted[1], "tu-unit")
        now = time.time()
        agent_id = "a" + "2" * 16
        lane.post_agent_event(post_agent_payload(
            project, sess, prompt, "tu-unit", agent_id=agent_id,
        ), now)
        row = item_by_tool_use(sess, "tu-unit")
        lane.subagent_stop(reviewer_stop_payload(sess, agent_id), now + 1)
        row2 = item_by_tool_use(sess, "tu-unit")
        suite.check(
            "UNT",
            "direct post_agent_event then subagent_stop completes the item",
            row is not None
            and row["state"] == "LAUNCHED"
            and row["agent_id"] == agent_id
            and row2 is not None
            and row2["state"] == "COMPLETED",
            "after_post=%s after_stop=%s" % (
                None if row is None else row["state"],
                None if row2 is None else row2["state"],
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        sess_a = "sess-p1-a"
        sess_b = "sess-p1-b"
        agent_shared = "a" + "7" * 16
        items_a = three_items(world, 800)
        _req_a, batch_a, _res_a = grant_batch(
            world, sess_a, items_a, scope="review-items:1",
        )
        granted_a = item_map(batch_a)
        k1, r1 = launch_item(project, sess_a, batch_a, granted_a[1], "tu-p1-a")
        prompt_a = grant_header(batch_a, granted_a[1]) + "\nreview"
        stop_b = run_post(reviewer_stop_payload(sess_b, agent_shared))
        posted_a = run_post(post_agent_payload(
            project, sess_a, prompt_a, "tu-p1-a", agent_id=agent_shared,
        ))
        row_a = item_by_tool_use(sess_a, "tu-p1-a")
        pending_b = pending_stop_row(sess_b, agent_shared)
        pending_a = pending_stop_row(sess_a, agent_shared)
        suite.check(
            "P1",
            "pending stop from session B is not applied to session A's item",
            k1 == "allow"
            and stop_b.returncode == 0
            and posted_a.returncode == 0
            and row_a is not None
            and row_a["state"] == "LAUNCHED"
            and row_a["agent_id"] == agent_shared
            and pending_b is not None
            and pending_b["session_id"] == sess_b
            and pending_a is None,
            "k1=%s/%s state=%s pending_b=%s pending_a=%s rc=%s/%s" % (
                k1, r1,
                None if row_a is None else row_a["state"],
                None if pending_b is None else pending_b["session_id"],
                pending_a,
                stop_b.returncode, posted_a.returncode,
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        sess = "sess-p2"
        items = three_items(world, 820)
        _req, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1",
        )
        granted = item_map(batch_id)
        agent_id = "a" + "8" * 16
        k1, r1 = launch_item(project, sess, batch_id, granted[1], "tu-p2")
        policy_path = world.home / ".claude" / "hooks" / "data" / "opus-pr-review-policy.json"
        policy_data = json.loads(policy_path.read_text(encoding="utf-8"))
        policy_data["reviewer_agent_type"] = "custom-opus-pr-reviewer"
        policy_path.write_text(json.dumps(policy_data), encoding="utf-8")
        posted = run_post(post_agent_payload(
            project, sess, "plain review no header", "tu-p2",
            agent_id=agent_id, subagent="custom-opus-pr-reviewer",
        ))
        row = item_by_tool_use(sess, "tu-p2")
        stop = run_post(reviewer_stop_payload(
            sess, agent_id, agent_type="custom-opus-pr-reviewer",
        ))
        row2 = item_by_tool_use(sess, "tu-p2")
        suite.check(
            "P2",
            "cheap post/stop match accepts the policy reviewer_agent_type",
            k1 == "allow"
            and posted.returncode == 0
            and row is not None
            and row["state"] == "LAUNCHED"
            and row["agent_id"] == agent_id
            and stop.returncode == 0
            and row2 is not None
            and row2["state"] == "COMPLETED",
            "k1=%s/%s after_post=%s after_stop=%s rc=%s/%s" % (
                k1, r1,
                None if row is None else (row["state"], row["agent_id"]),
                None if row2 is None else row2["state"],
                posted.returncode, stop.returncode,
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        sess = "sess-p3"
        items = three_items(world, 830)
        _req, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1",
        )
        granted = item_map(batch_id)
        agent_id = "a" + "3" * 16
        prompt = grant_header(batch_id, granted[1]) + "\nreview"
        k1, r1 = launch_item(project, sess, batch_id, granted[1], "tu-p3")
        stop = run_post(reviewer_stop_payload(sess, agent_id, message="findings: none"))
        pending_before = pending_stop_count(agent_id, sess)
        posted = run_post(post_agent_payload(
            project, sess, prompt, "tu-p3",
            agent_id=agent_id, status="completed",
        ))
        row = item_by_tool_use(sess, "tu-p3")
        pending_after = pending_stop_count(agent_id, sess)
        suite.check(
            "P3",
            "completed PostToolUse deletes the pending stop for (session, agent_id)",
            k1 == "allow"
            and stop.returncode == 0
            and int(pending_before) == 1
            and posted.returncode == 0
            and row is not None
            and row["state"] == "COMPLETED"
            and row["outcome"] == "completed"
            and int(pending_after) == 0,
            "pending=%s/%s state=%s outcome=%s rc=%s/%s" % (
                pending_before, pending_after,
                None if row is None else row["state"],
                None if row is None else row["outcome"],
                stop.returncode, posted.returncode,
            ),
        )
    finally:
        world.close()

    world = World()
    try:
        enable_lane(world)
        install_test_reviewer(world)
        project = ensure_project(world)
        sess = "sess-p4"
        items = three_items(world, 840)
        _req, batch_id, _result = grant_batch(
            world, sess, items, scope="review-items:1",
        )
        granted = item_map(batch_id)
        agent_id = "a" + "4" * 16
        prompt = grant_header(batch_id, granted[1]) + "\nreview"
        k1, r1 = launch_item(project, sess, batch_id, granted[1], "tu-p4")
        posted = run_post(post_agent_payload(
            project, sess, prompt, "tu-p4",
            agent_id=agent_id, resolved_model="",
        ))
        row = item_by_tool_use(sess, "tu-p4")
        alerts = named_events("review_model_alert")
        suite.check(
            "P4",
            "missing resolvedModel is a model_alert and does not cancel",
            k1 == "allow"
            and posted.returncode == 0
            and row is not None
            and row["state"] == "LAUNCHED"
            and row["outcome"] == "model_alert"
            and any(ev == "review_model_alert" and d.get("lane") == "pr-review" for ev, d in alerts),
            "k1=%s/%s row=%s alerts=%s rc=%s" % (
                k1, r1, row, alerts, posted.returncode,
            ),
        )
    finally:
        world.close()


def main():
    suite = Suite()
    test_policy(suite)
    test_effective_limits(suite)
    test_lane_active(suite)
    test_schema(suite)
    test_accounting(suite)
    test_concurrency(suite)
    test_tx_guard(suite)
    test_reviewer_identity(suite)
    test_real_reviewer_definitions(suite)
    test_sweep(suite)
    test_cli_manifest_and_quota(suite)
    test_cli_invalid_manifests(suite)
    test_cli_happy_path(suite)
    test_cli_lane_off(suite)
    test_cli_status_list(suite)
    test_cli_s4_fixes(suite)
    test_batch_decision_ingest(suite)
    test_gate_launch(suite)
    test_post_tracking(suite)
    print("Tally: %s passed, %s failed" % (suite.passed, suite.failed))
    if suite.failures:
        print("Failures:")
        for item in suite.failures:
            print("  %s" % item)
    return 0 if suite.failed == 0 and suite.passed > 0 else 1


if __name__ == "__main__":
    sys.exit(main())
