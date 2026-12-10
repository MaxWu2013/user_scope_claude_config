"""PR-review lane: policy, ledger tables and budget accounting.

Reuses the Opus arbitration ledger (same file, same _db/_Tx locking). Does not
open a second database. Lane entry calls ensure_lane_schema; it is additive.
"""

import json
import os
import secrets
import stat

import _opus_arbitration as arb
from _paths import resolve_routing_mode

_db = arb._db
_Tx = arb._Tx
_event = arb._event
_iso = arb._iso
_pos_int = arb._pos_int

LANE = "pr-review"
_REVIEWER_TOOLS = frozenset({"Read", "Grep", "Glob"})
_LANE_LIMIT_KEYS = (
    "max_concurrent_reviewers_per_session",
    "max_items_per_batch",
    "max_batches_per_session",
    "max_batch_judgments_per_session",
    "max_reviews_per_session",
    "max_reviews_per_day",
    "batch_pending_ttl_seconds",
    "review_grant_ttl_seconds",
    "review_lease_seconds",
)
_LANE_TOP_KEYS = frozenset({
    "schema_version",
    "enabled",
    "reviewer_agent_type",
    "sonnet_reviewer_agent_type",
    "accepted_opus_models",
    "limits",
    "unattended",
    "reviewer_tools",
    "day_boundary",
    "require_head_sha",
    "require_base_sha",
    "require_input_digest",
    "allow_background",
})
_BOOL_KEYS = (
    "enabled",
    "require_head_sha",
    "require_base_sha",
    "require_input_digest",
    "allow_background",
)
_STR_KEYS = ("reviewer_agent_type", "sonnet_reviewer_agent_type")
_BATCH_EXPIRE_STATES = ("REQUESTED", "JUDGE_PENDING")
_BUDGET_COUNTED = ("RESERVED", "CONSUMED")


class LaneTxRequired(Exception):
    """Accounting functions must run inside the caller's _Tx."""


def _sql_in(values):
    return ",".join("?" * len(values))


def _require_tx(conn):
    if not conn.in_transaction:
        raise LaneTxRequired("review-lane accounting requires an open transaction")


_LANE_SCHEMA = """
CREATE TABLE IF NOT EXISTS review_batches (
    batch_id TEXT PRIMARY KEY,
    session_id TEXT,
    request_id TEXT,
    state TEXT,
    manifest_digest TEXT,
    manifest_json TEXT,
    item_count INTEGER,
    created REAL,
    expires REAL,
    closed REAL
);
CREATE TABLE IF NOT EXISTS review_items (
    batch_id TEXT,
    item_no INTEGER,
    repo TEXT,
    pr INTEGER,
    base_sha TEXT,
    head_sha TEXT,
    input_dir TEXT,
    input_digest TEXT,
    state TEXT,
    grant_id TEXT,
    tool_use_id TEXT,
    agent_id TEXT,
    resolved_model TEXT,
    launched REAL,
    lease_expires REAL,
    finished REAL,
    outcome TEXT,
    PRIMARY KEY (batch_id, item_no)
);
CREATE TABLE IF NOT EXISTS review_budget (
    reservation_id TEXT PRIMARY KEY,
    utc_day TEXT,
    session_id TEXT,
    batch_id TEXT,
    item_no INTEGER,
    state TEXT,
    created REAL,
    updated REAL
);
CREATE TABLE IF NOT EXISTS review_pending_stop (
    agent_id TEXT PRIMARY KEY,
    session_id TEXT,
    agent_type TEXT,
    ts REAL,
    payload_digest TEXT
);
CREATE INDEX IF NOT EXISTS review_budget_utc_day_state ON review_budget(utc_day, state);
CREATE INDEX IF NOT EXISTS review_budget_session_state ON review_budget(session_id, state);
CREATE INDEX IF NOT EXISTS review_items_agent_id ON review_items(agent_id);
CREATE INDEX IF NOT EXISTS review_items_tool_use_id ON review_items(tool_use_id);
"""


def lane_policy_path():
    return os.path.join(os.path.dirname(arb.policy_path()), "opus-pr-review-policy.json")


def load_lane_policy(path=None):
    """Parsed lane policy, or None when the file is missing or invalid.

    None means the lane is off. Never raises. Unknown keys are rejected.
    """
    try:
        return _load_lane_policy(path)
    except Exception:
        return None


def _load_lane_policy(path=None):
    target = path if path is not None else lane_policy_path()
    if not isinstance(target, str) or target == "":
        return None
    try:
        info = os.lstat(target)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
        return None
    try:
        fd = os.open(target, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        try:
            blob = os.read(fd, 65537)
        except OSError:
            return None
    finally:
        os.close(fd)
    if len(blob) > 65536:
        return None
    try:
        data = json.loads(blob.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None
    return _validate_lane_policy(data)


def _validate_lane_policy(data):
    if not isinstance(data, dict):
        return None
    if set(data.keys()) != _LANE_TOP_KEYS:
        return None
    ver = data.get("schema_version")
    if ver != 1 or not isinstance(ver, int) or isinstance(ver, bool):
        return None
    for key in _BOOL_KEYS:
        if not isinstance(data.get(key), bool):
            return None
    for key in _STR_KEYS:
        value = data.get(key)
        if not isinstance(value, str) or value == "":
            return None
    models = data.get("accepted_opus_models")
    if not isinstance(models, list) or not models:
        return None
    if not all(isinstance(item, str) and item for item in models):
        return None
    tools = data.get("reviewer_tools")
    if not isinstance(tools, list) or len(tools) != len(_REVIEWER_TOOLS):
        return None
    if set(tools) != _REVIEWER_TOOLS:
        return None
    if not all(isinstance(item, str) for item in tools):
        return None
    if data.get("day_boundary") != "UTC":
        return None
    limits = data.get("limits")
    if not isinstance(limits, dict) or set(limits.keys()) != set(_LANE_LIMIT_KEYS):
        return None
    if any(not _pos_int(limits.get(key)) for key in _LANE_LIMIT_KEYS):
        return None
    unattended = data.get("unattended")
    if not isinstance(unattended, dict):
        return None
    for key, value in unattended.items():
        if key not in _LANE_LIMIT_KEYS:
            return None
        if not _pos_int(value):
            return None
        if value > limits[key]:
            return None
    return data


def effective_lane_limits(policy):
    """Lane limits. Unattended env may only tighten a numeric limit."""
    limits = {key: policy["limits"][key] for key in _LANE_LIMIT_KEYS}
    if os.environ.get("CLAUDE_ROUTING_UNATTENDED") == "1":
        for key, value in policy.get("unattended", {}).items():
            if key in limits and _pos_int(value):
                limits[key] = min(limits[key], value)
    return limits


def lane_active(policy, global_policy):
    """True only when the lane, global policy, switch and routing mode all allow it.

    Never raises. Fail-closed with lane_check_error if a lookup explodes.
    global_policy=None loads the existing global policy via load_policy.
    """
    try:
        if not isinstance(policy, dict) or policy.get("enabled") is not True:
            return False, "lane_disabled"
        if global_policy is None:
            global_policy = arb.load_policy()
        if global_policy is None:
            return False, "global_policy_missing"
        if not isinstance(global_policy, dict) or global_policy.get("enabled") is not True:
            return False, "global_disabled"
        if arb.read_switch() != "active":
            return False, "switch_disabled"
        mode, _source = resolve_routing_mode()
        if mode == "strict":
            return False, "strict_mode"
        return True, "active"
    except Exception:
        return False, "lane_check_error"


def ensure_lane_schema(conn):
    """Create lane tables if missing. Additive; never ALTER existing tables.

    Statements are executed one by one. sqlite3.executescript() would COMMIT
    the caller's BEGIN IMMEDIATE transaction.
    """
    for statement in _LANE_SCHEMA.split(";"):
        sql = statement.strip()
        if sql:
            conn.execute(sql)


def utc_day(ts):
    """UTC calendar date of ts as YYYY-MM-DD."""
    return _iso(ts)[:10]


def _lane_event(conn, event, session_id=None, extra=None):
    payload = {"lane": LANE}
    if extra:
        payload.update(extra)
    _event(conn, event, session_id=session_id, extra=payload)


def budget_remaining(conn, limits, session_id, now):
    """Units left: session (this session) and day (all sessions, UTC date of now)."""
    _require_tx(conn)
    day = utc_day(now)
    counted = _BUDGET_COUNTED
    in_sql = _sql_in(counted)
    session_used = conn.execute(
        "SELECT COUNT(*) FROM review_budget WHERE session_id=? AND state IN (%s)" % in_sql,
        (session_id,) + counted,
    ).fetchone()[0]
    day_used = conn.execute(
        "SELECT COUNT(*) FROM review_budget WHERE utc_day=? AND state IN (%s)" % in_sql,
        (day,) + counted,
    ).fetchone()[0]
    return {
        "session": max(0, int(limits["max_reviews_per_session"]) - int(session_used)),
        "day": max(0, int(limits["max_reviews_per_day"]) - int(day_used)),
    }


def reserve(conn, limits, session_id, batch_id, item_nos, now):
    """Reserve one unit per item while session and day budgets both have room."""
    _require_tx(conn)
    remaining = budget_remaining(conn, limits, session_id, now)
    reserved = []
    rejected = []
    day = utc_day(now)
    for item_no in item_nos:
        if remaining["session"] > 0 and remaining["day"] > 0:
            reservation_id = "rsv-" + secrets.token_hex(8)
            conn.execute(
                """INSERT INTO review_budget (
                       reservation_id, utc_day, session_id, batch_id, item_no,
                       state, created, updated
                   ) VALUES (?,?,?,?,?,?,?,?)""",
                (reservation_id, day, session_id, batch_id, item_no, "RESERVED", now, now),
            )
            _lane_event(
                conn,
                "review_budget_reserved",
                session_id=session_id,
                extra={
                    "batch_id": batch_id,
                    "item_no": item_no,
                    "reservation_id": reservation_id,
                },
            )
            reserved.append(item_no)
            remaining["session"] -= 1
            remaining["day"] -= 1
        else:
            rejected.append(item_no)
            _lane_event(
                conn,
                "review_denied",
                session_id=session_id,
                extra={"code": "quota", "batch_id": batch_id, "item_no": item_no},
            )
    return reserved, rejected


def _budget_row(conn, key):
    if isinstance(key, str) and key:
        return conn.execute(
            "SELECT * FROM review_budget WHERE reservation_id=?",
            (key,),
        ).fetchone()
    if isinstance(key, (tuple, list)) and len(key) == 2:
        return conn.execute(
            """SELECT * FROM review_budget
               WHERE batch_id=? AND item_no=? AND state='RESERVED'
               ORDER BY created ASC LIMIT 1""",
            (key[0], key[1]),
        ).fetchone()
    return None


def consume(conn, key, now):
    """RESERVED → CONSUMED only. key is reservation_id or (batch_id, item_no)."""
    _require_tx(conn)
    row = _budget_row(conn, key)
    if row is None or row["state"] != "RESERVED":
        return False
    conn.execute(
        "UPDATE review_budget SET state=?, updated=? WHERE reservation_id=?",
        ("CONSUMED", now, row["reservation_id"]),
    )
    _lane_event(
        conn,
        "review_budget_consumed",
        session_id=row["session_id"],
        extra={
            "batch_id": row["batch_id"],
            "item_no": row["item_no"],
            "reservation_id": row["reservation_id"],
        },
    )
    return True


def release(conn, key, now):
    """RESERVED → RELEASED only. Consumed units are never refunded."""
    _require_tx(conn)
    row = _budget_row(conn, key)
    if row is None or row["state"] != "RESERVED":
        return False
    conn.execute(
        "UPDATE review_budget SET state=?, updated=? WHERE reservation_id=?",
        ("RELEASED", now, row["reservation_id"]),
    )
    _lane_event(
        conn,
        "review_budget_released",
        session_id=row["session_id"],
        extra={
            "batch_id": row["batch_id"],
            "item_no": row["item_no"],
            "reservation_id": row["reservation_id"],
        },
    )
    return True


def active_leases(conn, session_id, now):
    """Count of LAUNCHED items for this session whose lease has not expired."""
    row = conn.execute(
        """SELECT COUNT(*) FROM review_items i
           JOIN review_batches b ON b.batch_id = i.batch_id
           WHERE b.session_id=? AND i.state='LAUNCHED' AND i.lease_expires > ?""",
        (session_id, now),
    ).fetchone()
    return int(row[0])


def sweep_lane(conn, policy, now):
    """Expire unused grants, leases, pending batches and stale pending_stop rows.

    GRANTED items store grant expiry in lease_expires; a later launch overwrites
    that column with the run lease.
    """
    _require_tx(conn)
    limits = effective_lane_limits(policy) if isinstance(policy, dict) else {}
    lease_seconds = limits.get("review_lease_seconds") or 1800

    granted = conn.execute(
        """SELECT batch_id, item_no FROM review_items
           WHERE state='GRANTED' AND lease_expires IS NOT NULL AND lease_expires < ?""",
        (now,),
    ).fetchall()
    for row in granted:
        conn.execute(
            """UPDATE review_items
               SET state=?, finished=?, outcome=?
               WHERE batch_id=? AND item_no=?""",
            ("GRANT_EXPIRED", now, "GRANT_EXPIRED", row["batch_id"], row["item_no"]),
        )
        session_id = _batch_session(conn, row["batch_id"])
        _lane_event(
            conn,
            "review_grant_expired",
            session_id=session_id,
            extra={"batch_id": row["batch_id"], "item_no": row["item_no"]},
        )
        pending = conn.execute(
            """SELECT reservation_id FROM review_budget
               WHERE batch_id=? AND item_no=? AND state='RESERVED'""",
            (row["batch_id"], row["item_no"]),
        ).fetchall()
        for budget in pending:
            release(conn, budget["reservation_id"], now)

    launched = conn.execute(
        """SELECT batch_id, item_no FROM review_items
           WHERE state='LAUNCHED' AND lease_expires IS NOT NULL AND lease_expires < ?""",
        (now,),
    ).fetchall()
    for row in launched:
        conn.execute(
            """UPDATE review_items
               SET state=?, finished=?, outcome=?
               WHERE batch_id=? AND item_no=?""",
            ("LEASE_EXPIRED", now, "LEASE_EXPIRED", row["batch_id"], row["item_no"]),
        )
        session_id = _batch_session(conn, row["batch_id"])
        _lane_event(
            conn,
            "review_lease_expired",
            session_id=session_id,
            extra={"batch_id": row["batch_id"], "item_no": row["item_no"]},
        )

    expire_states = _BATCH_EXPIRE_STATES
    batches = conn.execute(
        """SELECT batch_id, session_id, state FROM review_batches
           WHERE state IN (%s)
             AND expires IS NOT NULL AND expires < ?"""
        % _sql_in(expire_states),
        expire_states + (now,),
    ).fetchall()
    for row in batches:
        conn.execute(
            "UPDATE review_batches SET state=?, closed=? WHERE batch_id=?",
            ("EXPIRED", now, row["batch_id"]),
        )
        _lane_event(
            conn,
            "review_batch_expired",
            session_id=row["session_id"],
            extra={"batch_id": row["batch_id"], "from_state": row["state"]},
        )

    cutoff = now - lease_seconds
    conn.execute("DELETE FROM review_pending_stop WHERE ts < ?", (cutoff,))


def _batch_session(conn, batch_id):
    row = conn.execute(
        "SELECT session_id FROM review_batches WHERE batch_id=?",
        (batch_id,),
    ).fetchone()
    if row is None:
        return None
    return row["session_id"]
