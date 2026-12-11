"""PR-review lane: policy, ledger tables and budget accounting.

Reuses the Opus arbitration ledger (same file, same _db/_Tx locking). Does not
open a second database. Lane entry calls ensure_lane_schema; it is additive.
"""

import hashlib
import json
import os
import re
import secrets
import stat
import sys
import time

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
_REVIEWER_TYPE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}-pr-reviewer$")
_RESERVED_AGENT_TYPES = frozenset({
    "general-purpose",
    "Plan",
    "Explore",
    "claude",
    "statusline-setup",
    "claude-code-guide",
    "file-reader",
    "file-writer",
    "opus-judge",
    "opus-planner",
    "web-fetch",
    "slack-sync",
})
_BATCH_EXPIRE_STATES = ("REQUESTED", "JUDGE_PENDING")
_ITEM_TERMINAL = frozenset({
    "REJECTED",
    "COMPLETED",
    "FAILED",
    "LEASE_EXPIRED",
    "GRANT_EXPIRED",
})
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
    grant_expires REAL,
    grant_uses_left INTEGER,
    binding_digest TEXT,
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
    agent_id TEXT NOT NULL,
    session_id TEXT NOT NULL,
    agent_type TEXT,
    ts REAL,
    payload_digest TEXT,
    PRIMARY KEY (session_id, agent_id)
);
CREATE INDEX IF NOT EXISTS review_budget_utc_day_state ON review_budget(utc_day, state);
CREATE INDEX IF NOT EXISTS review_budget_session_state ON review_budget(session_id, state);
CREATE INDEX IF NOT EXISTS review_items_agent_id ON review_items(agent_id);
CREATE INDEX IF NOT EXISTS review_items_tool_use_id ON review_items(tool_use_id);
CREATE UNIQUE INDEX IF NOT EXISTS review_pending_stop_session_agent
    ON review_pending_stop(session_id, agent_id);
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


def _valid_reviewer_agent_type(name):
    if not isinstance(name, str) or not _REVIEWER_TYPE_RE.match(name):
        return False
    if name in _RESERVED_AGENT_TYPES:
        return False
    return True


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
        if not _valid_reviewer_agent_type(value):
            return None
    if data["reviewer_agent_type"] == data["sonnet_reviewer_agent_type"]:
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
    """Create lane tables if missing. Additive ALTER for new item columns.

    Statements are executed one by one. sqlite3.executescript() would COMMIT
    the caller's BEGIN IMMEDIATE transaction.
    """
    for statement in _LANE_SCHEMA.split(";"):
        sql = statement.strip()
        if sql:
            conn.execute(sql)
    items = {row[1] for row in conn.execute("PRAGMA table_info(review_items)")}
    if "grant_expires" not in items:
        conn.execute("ALTER TABLE review_items ADD COLUMN grant_expires REAL")
    if "grant_uses_left" not in items:
        conn.execute("ALTER TABLE review_items ADD COLUMN grant_uses_left INTEGER")
    if "binding_digest" not in items:
        conn.execute("ALTER TABLE review_items ADD COLUMN binding_digest TEXT")
    _ensure_pending_stop_session_scope(conn)


def _ensure_pending_stop_session_scope(conn):
    """Key pending stops by (session_id, agent_id). Additive, PRAGMA-guarded.

    Older tables used PRIMARY KEY (agent_id). SQLite cannot ALTER a primary
    key, so those rows are copied into a composite-key table. A unique index
    on (session_id, agent_id) is created when PRAGMA index_list does not
    already list it.
    """
    info = list(conn.execute("PRAGMA table_info(review_pending_stop)"))
    if not info:
        return
    pk_cols = [row[1] for row in sorted(info, key=lambda r: r[5]) if row[5]]
    index_names = {row[1] for row in conn.execute("PRAGMA index_list(review_pending_stop)")}
    if pk_cols != ["session_id", "agent_id"]:
        conn.execute("DROP TABLE IF EXISTS review_pending_stop_new")
        conn.execute(
            """CREATE TABLE review_pending_stop_new (
                   agent_id TEXT NOT NULL,
                   session_id TEXT NOT NULL,
                   agent_type TEXT,
                   ts REAL,
                   payload_digest TEXT,
                   PRIMARY KEY (session_id, agent_id)
               )"""
        )
        conn.execute(
            """INSERT OR IGNORE INTO review_pending_stop_new (
                   agent_id, session_id, agent_type, ts, payload_digest
               )
               SELECT agent_id, IFNULL(session_id, ''), agent_type, ts, payload_digest
               FROM review_pending_stop
               WHERE IFNULL(agent_id, '') != ''"""
        )
        conn.execute("DROP TABLE review_pending_stop")
        conn.execute("ALTER TABLE review_pending_stop_new RENAME TO review_pending_stop")
        index_names = {
            row[1] for row in conn.execute("PRAGMA index_list(review_pending_stop)")
        }
    if "review_pending_stop_session_agent" not in index_names:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS review_pending_stop_session_agent "
            "ON review_pending_stop(session_id, agent_id)"
        )


def utc_day(ts):
    """UTC calendar date of ts as YYYY-MM-DD."""
    return _iso(ts)[:10]


def _lane_event(conn, event, session_id=None, extra=None, request_id=None):
    payload = {"lane": LANE}
    if extra:
        payload.update(extra)
    _event(conn, event, request_id=request_id, session_id=session_id, extra=payload)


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

    GRANTED items store grant expiry in grant_expires. Legacy rows may have a
    NULL grant_expires: lease_expires is the fallback, then the parent batch
    created + review_grant_ttl_seconds (review_items has no created column).
    A later launch stores the run lease in lease_expires. When every item of
    an APPROVED batch is terminal, the batch becomes CLOSED and its request
    EXPIRED.
    """
    _require_tx(conn)
    limits = effective_lane_limits(policy) if isinstance(policy, dict) else {}
    lease_seconds = limits.get("review_lease_seconds") or 1800
    grant_ttl = limits.get("review_grant_ttl_seconds") or 1800

    granted = conn.execute(
        """SELECT i.batch_id AS batch_id, i.item_no AS item_no
           FROM review_items i
           JOIN review_batches b ON b.batch_id = i.batch_id
           WHERE i.state='GRANTED'
             AND COALESCE(i.grant_expires, i.lease_expires, b.created + ?) < ?""",
        (grant_ttl, now),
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

    _close_finished_batches(conn, now)

    cutoff = now - lease_seconds
    conn.execute("DELETE FROM review_pending_stop WHERE ts < ?", (cutoff,))


def _close_finished_batches(conn, now):
    """CLOSED + request EXPIRED when every item of an APPROVED batch is terminal."""
    rows = conn.execute(
        "SELECT batch_id, request_id FROM review_batches WHERE state='APPROVED'",
    ).fetchall()
    for row in rows:
        items = conn.execute(
            "SELECT state FROM review_items WHERE batch_id=?",
            (row["batch_id"],),
        ).fetchall()
        if not items:
            continue
        if any(item["state"] not in _ITEM_TERMINAL for item in items):
            continue
        _set_batch_state(conn, row["batch_id"], "CLOSED", now)
        request_id = row["request_id"]
        if not request_id:
            continue
        found = conn.execute(
            "SELECT state FROM requests WHERE request_id=?",
            (request_id,),
        ).fetchone()
        if found is None or found["state"] in arb._TERMINAL:
            continue
        arb._transition(conn, request_id, "EXPIRED")


def _batch_session(conn, batch_id):
    row = conn.execute(
        "SELECT session_id FROM review_batches WHERE batch_id=?",
        (batch_id,),
    ).fetchone()
    if row is None:
        return None
    return row["session_id"]


_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
_MANIFEST_LINE_RE = re.compile(r"^([0-9a-f]{64}) [ *](.+)$")
_SCOPE_RE = re.compile(r"^review-items:[0-9]+(?:,[0-9]+)*$")
_GRANT_HEADER_RE = re.compile(
    r"^REVIEW-GRANT batch=(\S+) item=([0-9]+) repo=(\S+) pr=([0-9]+) "
    r"base=([0-9a-f]{40}) head=([0-9a-f]{40}) inputs=(\S+) digest=([0-9a-f]{64})$"
)
_REQUIRED_BUNDLE = ("meta.json", "pr.diff", "changed_files.txt")
_DAY_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
_REVIEWER_IDENTITY_TOOLS = frozenset({"Read", "Grep", "Glob"})
_LAUNCHED_OR_LATER = frozenset({
    "LAUNCHED",
    "COMPLETED",
    "FAILED",
    "LEASE_EXPIRED",
})


class ReviewCliError(Exception):
    """CLI failure that must not write ledger rows."""

    def __init__(self, code, reason, status):
        self.code = code
        self.reason = reason
        self.status = status
        super().__init__(code)


def _session_id(explicit=None):
    """Same source as router-plan: CLAUDE_SESSION_ID, with optional --session.

    If CLAUDE_SESSION_ID is set and --session disagrees, refuse.
    If the env var is unset, --session is required (request) and used.
    """
    env = os.environ.get("CLAUDE_SESSION_ID")
    env_set = isinstance(env, str) and env != ""
    explicit_set = isinstance(explicit, str) and explicit != ""
    if env_set and explicit_set and env != explicit:
        raise ReviewCliError(
            "REVIEW_SESSION_MISMATCH",
            "session id does not match CLAUDE_SESSION_ID",
            2,
        )
    if explicit_set:
        return explicit
    if env_set:
        return env
    return ""


def _clip_text(value, limit=200):
    if not isinstance(value, str):
        value = "" if value is None else str(value)
    return arb.redact(value, limit)


def _emit(ok, extra, status):
    body = {"ok": True if ok else False}
    body.update(extra)
    print(json.dumps(body, sort_keys=True, ensure_ascii=False, separators=(",", ":")))
    return status


def _sha256_bytes(blob):
    return hashlib.sha256(blob).hexdigest()


def _sha256_file(path):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        digest = hashlib.sha256()
        while True:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                return None
            if not chunk:
                break
            digest.update(chunk)
        return digest.hexdigest()
    finally:
        os.close(fd)


def _read_regular_file(path, limit=65536):
    try:
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
        return None
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        chunks = []
        total = 0
        need = limit + 1
        while total < need:
            try:
                chunk = os.read(fd, need - total)
            except OSError:
                return None
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        blob = b"".join(chunks)
        if len(blob) > limit:
            return None
        return blob
    finally:
        os.close(fd)


def _sonnet_verdict(path):
    if not isinstance(path, str) or path == "":
        return ""
    blob = _read_regular_file(path, 65536)
    if blob is None:
        return ""
    try:
        text = blob.decode("utf-8")
    except UnicodeError:
        return ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return _clip_text(stripped, 200)
    return ""


def _parse_manifest_sha256(text):
    listed = {}
    for raw in text.splitlines():
        line = raw.strip()
        if line == "":
            continue
        match = _MANIFEST_LINE_RE.fullmatch(raw.rstrip("\n"))
        if match is None:
            return None, "manifest line is not sha256sum format"
        digest, name = match.group(1), match.group(2)
        parts = name.replace("\\", "/").split("/")
        if (
            os.path.isabs(name)
            or name.startswith("/")
            or name.startswith("\\")
            or ".." in parts
            or any(part == "" for part in parts)
        ):
            return None, "manifest path is not a relative file"
        if name in listed:
            return None, "duplicate manifest path"
        listed[name] = digest
    return listed, None


def _is_symlink(path):
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def _path_stays_inside(input_dir, rel):
    """Relative rel must stay inside input_dir: no .., not absolute, no symlink components."""
    if not isinstance(rel, str) or rel == "":
        return False, "manifest path is not a relative file"
    parts = rel.replace("\\", "/").split("/")
    if (
        os.path.isabs(rel)
        or rel.startswith("/")
        or rel.startswith("\\")
        or ".." in parts
        or any(part == "" for part in parts)
    ):
        return False, "manifest path is not a relative file"
    current = input_dir
    for part in parts:
        if part == ".":
            continue
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except OSError:
            return False, "manifest file is missing"
        if stat.S_ISLNK(info.st_mode):
            return False, "bundle_symlink"
    try:
        root_real = os.path.realpath(input_dir)
        full_real = os.path.realpath(os.path.join(input_dir, rel))
    except OSError:
        return False, "manifest file is missing"
    if not full_real.startswith(root_real + os.sep):
        return False, "manifest path is not a relative file"
    return True, None


def _sonnet_review_inside(input_dir, path):
    """True when sonnet_review is a contained path inside input_dir (E1 rules)."""
    if not isinstance(path, str) or path == "":
        return False
    if os.path.isabs(path):
        try:
            root_real = os.path.realpath(input_dir)
            full_real = os.path.realpath(path)
        except OSError:
            return False
        if not full_real.startswith(root_real + os.sep):
            return False
        rel = os.path.relpath(full_real, root_real).replace(os.sep, "/")
        if rel.startswith(".."):
            return False
        ok, _reason = _path_stays_inside(input_dir, rel)
        if not ok:
            return False
        return not _is_symlink(path)
    ok, _reason = _path_stays_inside(input_dir, path)
    return ok


def _walk_files(root):
    found = []
    errors = []

    def onerror(err):
        errors.append(err)

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False, onerror=onerror):
        if errors:
            return None, "bundle_unreadable"
        dirnames[:] = sorted(dirnames)
        for dname in dirnames:
            full = os.path.join(dirpath, dname)
            try:
                info = os.lstat(full)
            except OSError:
                return None, "bundle_unreadable"
            if stat.S_ISLNK(info.st_mode):
                return None, "bundle_symlink"
        for name in sorted(filenames):
            full = os.path.join(dirpath, name)
            try:
                info = os.lstat(full)
            except OSError:
                return None, "bundle_unreadable"
            if stat.S_ISLNK(info.st_mode):
                return None, "bundle_symlink"
            if info.st_nlink > 1:
                return None, "bundle_hardlink"
            rel = os.path.relpath(full, root)
            found.append(rel.replace(os.sep, "/"))
    if errors:
        return None, "bundle_unreadable"
    return found, None


def _input_dir_ok(path):
    if not isinstance(path, str) or path == "" or not os.path.isabs(path):
        return False, "input_dir is not an absolute path"
    try:
        info = os.lstat(path)
    except OSError:
        return False, "input_dir does not exist"
    if stat.S_ISLNK(info.st_mode):
        return False, "input_dir is a symlink"
    if not stat.S_ISDIR(info.st_mode):
        return False, "input_dir is not a directory"
    try:
        real = os.path.realpath(path)
    except OSError:
        return False, "input_dir is not a directory"
    if real != path:
        return False, "input_dir is a symlink"
    return True, None


def _validate_item(item, seen, max_items):
    if not isinstance(item, dict):
        return None, "item is not an object"
    repo = item.get("repo")
    if not isinstance(repo, str) or _REPO_RE.fullmatch(repo) is None:
        return None, "repo does not match owner/name"
    pr = item.get("pr")
    if not isinstance(pr, int) or isinstance(pr, bool) or pr < 1:
        return None, "pr is not a positive integer"
    pair = (repo, pr)
    if pair in seen:
        return None, "duplicate (repo, pr)"
    seen.add(pair)
    base_sha = item.get("base_sha")
    head_sha = item.get("head_sha")
    if not isinstance(base_sha, str) or _SHA_RE.fullmatch(base_sha) is None:
        return None, "base_sha is not 40 lowercase hex characters"
    if not isinstance(head_sha, str) or _SHA_RE.fullmatch(head_sha) is None:
        return None, "head_sha is not 40 lowercase hex characters"
    input_dir = item.get("input_dir")
    ok, reason = _input_dir_ok(input_dir)
    if not ok:
        return None, reason
    claimed = item.get("input_digest")
    if not isinstance(claimed, str) or _DIGEST_RE.fullmatch(claimed) is None:
        return None, "input_digest is not 64 lowercase hex characters"
    manifest_path = os.path.join(input_dir, "MANIFEST.sha256")
    try:
        info = os.lstat(manifest_path)
    except OSError:
        return None, "MANIFEST.sha256 is missing"
    if stat.S_ISLNK(info.st_mode):
        return None, "bundle_symlink"
    if not stat.S_ISREG(info.st_mode):
        return None, "MANIFEST.sha256 is missing"
    manifest_blob = _read_regular_file(manifest_path, 1024 * 1024)
    if manifest_blob is None:
        return None, "MANIFEST.sha256 is missing"
    actual = _sha256_bytes(manifest_blob)
    if actual != claimed:
        return None, "input_digest does not match MANIFEST.sha256"
    try:
        listed, parse_reason = _parse_manifest_sha256(manifest_blob.decode("utf-8"))
    except UnicodeError:
        return None, "MANIFEST.sha256 is not utf-8"
    if listed is None:
        return None, parse_reason
    for required in _REQUIRED_BUNDLE:
        if required not in listed:
            return None, "bundle is missing %s" % required
    on_disk, walk_reason = _walk_files(input_dir)
    if on_disk is None:
        return None, walk_reason
    extra = [name for name in on_disk if name != "MANIFEST.sha256" and name not in listed]
    if extra:
        return None, "bundle has a file not listed in MANIFEST.sha256"
    for name, digest in listed.items():
        ok, stay_reason = _path_stays_inside(input_dir, name)
        if not ok:
            return None, stay_reason
        full = os.path.join(input_dir, name)
        try:
            info = os.lstat(full)
        except OSError:
            return None, "manifest file is missing"
        if stat.S_ISLNK(info.st_mode):
            return None, "bundle_symlink"
        if not stat.S_ISREG(info.st_mode):
            return None, "manifest file is missing"
        if info.st_nlink > 1:
            return None, "bundle_hardlink"
        hashed = _sha256_file(full)
        if hashed is None or hashed != digest:
            return None, "MANIFEST.sha256 does not match bundle file"
    meta_blob = _read_regular_file(os.path.join(input_dir, "meta.json"), 65536)
    if meta_blob is None:
        return None, "meta.json is unreadable"
    try:
        meta = json.loads(meta_blob.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None, "meta.json is not JSON"
    if not isinstance(meta, dict):
        return None, "meta.json is not JSON"
    if (
        meta.get("repo") != repo
        or meta.get("pr") != pr
        or meta.get("base_sha") != base_sha
        or meta.get("head_sha") != head_sha
    ):
        return None, "meta.json does not match the item"
    why = item.get("why_opus")
    if why is not None and not isinstance(why, str):
        return None, "why_opus is not a string"
    sonnet = item.get("sonnet_review")
    if sonnet is not None and not isinstance(sonnet, str):
        return None, "sonnet_review is not a string"
    sonnet_verdict = ""
    if isinstance(sonnet, str) and sonnet != "":
        if not _sonnet_review_inside(input_dir, sonnet):
            return None, "sonnet_review_outside_bundle"
        resolved = sonnet if os.path.isabs(sonnet) else os.path.join(input_dir, sonnet)
        sonnet_verdict = _sonnet_verdict(resolved)
    if len(seen) > max_items:
        return None, "too many items"
    return {
        "repo": _clip_text(repo, 200),
        "pr": pr,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "input_dir": input_dir,
        "input_digest": claimed,
        "why_opus": _clip_text(why or "", 200),
        "sonnet_review": sonnet or "",
        "sonnet_verdict": sonnet_verdict,
    }, None


def validate_manifest(data, max_items):
    """Return (items, reason). items is None when the manifest is invalid."""
    if not isinstance(data, dict):
        return None, "manifest is not an object"
    if data.get("schema_version") != 1:
        return None, "schema_version is not 1"
    items = data.get("items")
    if not isinstance(items, list):
        return None, "items is not a list"
    if len(items) < 1:
        return None, "items is empty"
    if not isinstance(max_items, int) or max_items < 1:
        return None, "max_items_per_batch is invalid"
    if len(items) > max_items:
        return None, "too many items"
    seen = set()
    out = []
    for index, raw in enumerate(items):
        item, reason = _validate_item(raw, seen, max_items)
        if item is None:
            return None, reason
        item["item_no"] = index + 1
        out.append(item)
    return out, None


def build_review_batch_packet(request, items, remaining):
    """Existing packet fields plus REVIEW_BATCH items and remaining budget."""
    obj = arb._packet_body(request)
    body = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    rows = []
    for item in items:
        row = {
            "item_no": item["item_no"],
            "repo": item["repo"],
            "pr": item["pr"],
            "base_sha": item["base_sha"][:12],
            "head_sha": item["head_sha"][:12],
            "input_digest": item["input_digest"][:16],
            "why_high_tier": _clip_text(item.get("why_opus") or "", 200),
        }
        verdict = item.get("sonnet_verdict") or ""
        if verdict:
            row["sonnet_verdict"] = _clip_text(verdict, 200)
        rows.append(row)
    items_json = json.dumps(rows, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    budget_json = json.dumps(
        {"day": int(remaining["day"]), "session": int(remaining["session"])},
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    text = (
        "ARBITRATION-PACKET request_id=%s\n%s\n"
        "candidate_type: %s\n"
        "requested_capability: %s\n"
        "review_items: %s\n"
        "remaining_budget: %s\n"
        "Return only the decision JSON described in your instructions."
        % (obj["request_id"], body, "REVIEW_BATCH", "EXECUTOR", items_json, budget_json)
    )
    return arb.canonicalize_packet(text)


def _read_manifest_file(path):
    if not isinstance(path, str) or path == "":
        raise ReviewCliError("REVIEW_MANIFEST_INVALID", "manifest path is missing", 2)
    blob = _read_regular_file(path, 1024 * 1024)
    if blob is None:
        raise ReviewCliError("REVIEW_MANIFEST_INVALID", "manifest file is missing", 2)
    try:
        data = json.loads(blob.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        raise ReviewCliError("REVIEW_MANIFEST_INVALID", "manifest is not JSON", 2)
    return data, blob


def _batch_quota_blocked(conn, limits, session_id):
    batch_n = conn.execute(
        "SELECT COUNT(*) FROM review_batches WHERE session_id=?",
        (session_id,),
    ).fetchone()[0]
    if int(batch_n) >= int(limits["max_batches_per_session"]):
        return True
    judge_n = conn.execute(
        """SELECT COUNT(*) FROM requests
           WHERE session_id=? AND IFNULL(candidate_type,'')='REVIEW_BATCH'
             AND IFNULL(state,'')!='CANCELLED'""",
        (session_id,),
    ).fetchone()[0]
    if int(judge_n) >= int(limits["max_batch_judgments_per_session"]):
        return True
    return False


def _cancel_review_request(conn, request_id):
    """Existing cancel path: CANCELLED, drop candidate_key, cancelled event."""
    arb._transition(conn, request_id, "CANCELLED")
    conn.execute(
        "UPDATE requests SET candidate_key=NULL WHERE request_id=?",
        (request_id,),
    )
    arb._event(conn, "cancelled", request_id=request_id)


def _insert_batch_rows(conn, batch_id, session_id, request_id, items, manifest_digest, manifest_json, now, expires):
    conn.execute(
        """INSERT INTO review_batches (
               batch_id, session_id, request_id, state, manifest_digest,
               manifest_json, item_count, created, expires, closed
           ) VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (
            batch_id,
            session_id,
            request_id,
            "JUDGE_PENDING",
            manifest_digest,
            manifest_json,
            len(items),
            now,
            expires,
            None,
        ),
    )
    for item in items:
        conn.execute(
            """INSERT INTO review_items (
                   batch_id, item_no, repo, pr, base_sha, head_sha, input_dir,
                   input_digest, state, grant_id, tool_use_id, agent_id,
                   resolved_model, launched, lease_expires, finished, outcome
               ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                batch_id,
                item["item_no"],
                item["repo"],
                item["pr"],
                item["base_sha"],
                item["head_sha"],
                item["input_dir"],
                item["input_digest"],
                "PROPOSED",
                None,
                None,
                None,
                None,
                None,
                None,
                None,
                None,
            ),
        )


def request_batch(manifest_path, session_id):
    """Validate the manifest and register one JUDGE_PENDING batch in a single _Tx."""
    if not isinstance(session_id, str) or session_id == "":
        raise ReviewCliError("REVIEW_SESSION_REQUIRED", "session id is missing", 2)
    data, blob = _read_manifest_file(manifest_path)
    lane_policy = load_lane_policy()
    global_policy = arb.load_policy()
    active, why = lane_active(lane_policy, global_policy)
    max_items = 4
    if isinstance(lane_policy, dict):
        limits = effective_lane_limits(lane_policy)
        max_items = int(limits["max_items_per_batch"])
    items, reason = validate_manifest(data, max_items)
    if items is None:
        raise ReviewCliError("REVIEW_MANIFEST_INVALID", reason, 2)
    manifest_digest = _sha256_bytes(blob)
    stored = {
        "schema_version": 1,
        "reason": _clip_text(data.get("reason") or "", 200),
        "items": [
            {
                "item_no": item["item_no"],
                "repo": item["repo"],
                "pr": item["pr"],
                "base_sha": item["base_sha"],
                "head_sha": item["head_sha"],
                "input_dir": item["input_dir"],
                "input_digest": item["input_digest"],
                "why_opus": item["why_opus"],
            }
            for item in items
        ],
    }
    manifest_json = json.dumps(stored, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    batch_id = "rb-" + secrets.token_hex(8)
    candidate_key = "review-batch:" + batch_id
    with arb._db() as conn:
        with arb._Tx(conn):
            now = time.time()
            arb._sweep(conn, now)
            ensure_lane_schema(conn)
            if not isinstance(lane_policy, dict):
                raise ReviewCliError("REVIEW_LANE_OFF", "lane_disabled", 3)
            sweep_lane(conn, lane_policy, now)
            active, why = lane_active(lane_policy, global_policy)
            if not active:
                raise ReviewCliError("REVIEW_LANE_OFF", why, 3)
            limits = effective_lane_limits(lane_policy)
            if _batch_quota_blocked(conn, limits, session_id):
                raise ReviewCliError("REVIEW_BATCH_QUOTA", "session batch quota exhausted", 3)
            remaining = budget_remaining(conn, limits, session_id, now)
            request_id = None
            try:
                registered = arb.register_candidate(
                    session_id=session_id,
                    task_id=batch_id,
                    trigger="REVIEW_BATCH",
                    reason_code="REVIEW_BATCH",
                    requester_agent_type="main",
                    summary=_clip_text(data.get("reason") or "review batch", 200),
                    task_summary=_clip_text(data.get("reason") or "review batch", 200),
                    candidate_type="REVIEW_BATCH",
                    key_override=candidate_key,
                    skip_judgment_quota=True,
                    context_extra={"batch_id": batch_id, "item_count": len(items)},
                    conn=conn,
                )
                if not registered.get("ok") or not registered.get("created"):
                    raise ReviewCliError(
                        "REVIEW_LANE_OFF" if registered.get("reason") == "DISABLED" else "REVIEW_BATCH_QUOTA",
                        registered.get("reason") or "register failed",
                        3,
                    )
                request = registered["request"]
                request_id = request["request_id"]
                ttl = int(limits["batch_pending_ttl_seconds"])
                packet = build_review_batch_packet(request, items, remaining)
                pending = arb.promote_pending_on_conn(conn, request_id, now, ttl, packet=packet)
                if not isinstance(pending, dict) or pending.get("state") != "JUDGE_PENDING":
                    raise ReviewCliError("REVIEW_BATCH_QUOTA", "judge pending refused", 3)
                _insert_batch_rows(
                    conn,
                    batch_id,
                    session_id,
                    request_id,
                    items,
                    manifest_digest,
                    manifest_json,
                    now,
                    now + ttl,
                )
                _lane_event(
                    conn,
                    "review_batch_requested",
                    session_id=session_id,
                    request_id=request_id,
                    extra={"batch_id": batch_id, "item_count": len(items)},
                )
                return {
                    "request_id": request_id,
                    "batch_id": batch_id,
                }
            except Exception:
                rid = request_id
                if not rid:
                    row = conn.execute(
                        """SELECT request_id FROM requests
                           WHERE candidate_key=? AND IFNULL(candidate_type,'')='REVIEW_BATCH'""",
                        (candidate_key,),
                    ).fetchone()
                    if row is not None:
                        rid = row["request_id"]
                if rid:
                    try:
                        _cancel_review_request(conn, rid)
                    except Exception:
                        pass
                conn.execute("DELETE FROM review_items WHERE batch_id=?", (batch_id,))
                conn.execute("DELETE FROM review_batches WHERE batch_id=?", (batch_id,))
                raise


def _parse_review_items_scope(scope, known_nos):
    if not isinstance(scope, str) or _SCOPE_RE.fullmatch(scope) is None:
        return None
    parts = scope.split(":", 1)[1].split(",")
    nums = []
    seen = set()
    known = {int(n) for n in known_nos}
    for part in parts:
        if not part.isdigit() or str(int(part)) != part:
            return None
        n = int(part)
        if n not in known or n in seen:
            return None
        seen.add(n)
        nums.append(n)
    return nums


def _item_binding_digest(
    session_id, reviewer_agent_type, batch_id, item_no, repo, pr, base_sha, head_sha, input_digest,
):
    blob = arb._canonical_json({
        "base_sha": base_sha or "",
        "batch_id": batch_id or "",
        "head_sha": head_sha or "",
        "input_digest": input_digest or "",
        "item_no": int(item_no),
        "pr": int(pr),
        "repo": repo or "",
        "reviewer_agent_type": reviewer_agent_type or "",
        "session_id": session_id or "",
    })
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def _set_batch_state(conn, batch_id, state, now, expires=None):
    if state in ("DENIED", "FAILED_CLOSED", "CLOSED"):
        conn.execute(
            "UPDATE review_batches SET state=?, closed=? WHERE batch_id=?",
            (state, now, batch_id),
        )
        return
    if expires is not None:
        conn.execute(
            "UPDATE review_batches SET state=?, expires=? WHERE batch_id=?",
            (state, expires, batch_id),
        )
        return
    conn.execute(
        "UPDATE review_batches SET state=? WHERE batch_id=?",
        (state, batch_id),
    )


def _reject_proposed(conn, batch_id, item_nos, reason):
    for item_no in item_nos:
        conn.execute(
            """UPDATE review_items SET state=?, outcome=?
               WHERE batch_id=? AND item_no=? AND state='PROPOSED'""",
            ("REJECTED", reason, batch_id, item_no),
        )


def _review_batch_approved_text(batch_id, granted_csv, rejected_csv, reviewer_type):
    return (
        "REVIEW_BATCH_APPROVED batch=%s granted=%s rejected=%s — launch each granted item with "
        'Agent(subagent_type="%s", prompt starting "REVIEW-GRANT batch=… item=… repo=… pr=… '
        'base=… head=… inputs=… digest=…")'
        % (batch_id, granted_csv, rejected_csv, reviewer_type)
    )


def _review_batch_denied_text(batch_id, reason):
    return (
        "REVIEW_BATCH_DENIED batch=%s reason=%s — use sonnet-pr-reviewer or review yourself"
        % (batch_id, reason)
    )


def _stop_denied_result(conn, request, fields, reason, batch_id):
    """ESCALATE with no grant: JUDGE_RUNNING → JUDGED_STOP, like global quota.

    requests.decision is always "STOP". The lane reason stays on the event and
    in the result's reason field (H1).
    """
    request_id = request["request_id"]
    arb._transition(conn, request_id, "JUDGED_STOP", decision="STOP")
    arb._event(
        conn,
        "judge_decided",
        request_id=request_id,
        extra={"decision": "STOP", "reason": reason},
    )
    text = _review_batch_denied_text(batch_id, reason)
    return arb._result(
        "STOP",
        reason=reason,
        review_batch="DENIED",
        review_batch_text=text,
        batch_id=batch_id,
        **fields,
    )


def apply_batch_decision(conn, request, decision, now):
    """Ingest a REVIEW_BATCH judge decision inside the caller's _Tx.

    Lane grants live only on review_items. A grant leaves the request in
    JUDGED_ESCALATE until sweep_lane closes the batch (EXPIRED). Lane-off or
    all-quota ends JUDGED_STOP. Never GRANT_READY, so global worker counters
    stay unchanged.
    """
    _require_tx(conn)
    ensure_lane_schema(conn)
    request_id = request["request_id"]
    session_id = request.get("session_id") or ""
    chosen = decision["decision"] if isinstance(decision, dict) else ""
    fields = arb._decision_fields(decision, request)
    batch = conn.execute(
        "SELECT * FROM review_batches WHERE request_id=?",
        (request_id,),
    ).fetchone()
    if batch is None:
        return arb._closed_result(conn, request, "review_batch_missing")
    batch_id = batch["batch_id"]
    item_rows = list(conn.execute(
        "SELECT * FROM review_items WHERE batch_id=? ORDER BY item_no",
        (batch_id,),
    ))
    all_nos = [int(row["item_no"]) for row in item_rows]
    items_by_no = {int(row["item_no"]): row for row in item_rows}
    lane_policy = load_lane_policy()
    global_policy = arb.load_policy()
    active, _why = lane_active(lane_policy, global_policy)

    def _finish_judged():
        if chosen in ("CONTINUE", "RETRY", "STOP"):
            arb._transition(conn, request_id, "JUDGED_" + chosen, decision=chosen)
            arb._event(
                conn, "judge_decided", request_id=request_id, extra={"decision": chosen},
            )
            return arb._result(chosen, **fields)
        arb._transition(conn, request_id, "JUDGED_ESCALATE", decision="ESCALATE")
        arb._event(
            conn, "judge_decided", request_id=request_id, extra={"decision": "ESCALATE"},
        )
        ttl = 0
        if isinstance(lane_policy, dict):
            ttl = int(effective_lane_limits(lane_policy)["review_grant_ttl_seconds"])
        return arb._result("ESCALATE", None, ttl=ttl, pending=False, **fields)

    if not active:
        _reject_proposed(conn, batch_id, all_nos, "lane_off")
        _set_batch_state(conn, batch_id, "DENIED", now)
        _lane_event(
            conn,
            "review_batch_judged",
            session_id=session_id,
            request_id=request_id,
            extra={
                "batch_id": batch_id,
                "batch_state": "DENIED",
                "decision": chosen,
                "granted": 0,
                "reason": "lane_off",
                "rejected": len(all_nos),
            },
        )
        if chosen in ("CONTINUE", "RETRY", "STOP"):
            return _finish_judged()
        return _stop_denied_result(conn, request, fields, "review_lane_off", batch_id)

    if chosen in ("CONTINUE", "RETRY", "STOP"):
        _reject_proposed(conn, batch_id, all_nos, "judge_" + chosen)
        _set_batch_state(conn, batch_id, "DENIED", now)
        _lane_event(
            conn,
            "review_batch_judged",
            session_id=session_id,
            request_id=request_id,
            extra={
                "batch_id": batch_id,
                "batch_state": "DENIED",
                "decision": chosen,
                "granted": 0,
                "rejected": len(all_nos),
            },
        )
        return _finish_judged()

    scope = decision.get("execution_scope") if isinstance(decision, dict) else ""
    approved = _parse_review_items_scope(scope, all_nos)
    if approved is None:
        _reject_proposed(conn, batch_id, all_nos, "invalid_execution_scope")
        _set_batch_state(conn, batch_id, "FAILED_CLOSED", now)
        _lane_event(
            conn,
            "review_batch_judged",
            session_id=session_id,
            request_id=request_id,
            extra={
                "batch_id": batch_id,
                "batch_state": "FAILED_CLOSED",
                "decision": "ESCALATE",
                "granted": 0,
                "reason": "invalid_execution_scope",
                "rejected": len(all_nos),
            },
        )
        return arb._closed_result(conn, request, "invalid_execution_scope")

    limits = effective_lane_limits(lane_policy)
    ttl = int(limits["review_grant_ttl_seconds"])
    grant_expires = now + ttl
    reserved, quota_rejected = reserve(conn, limits, session_id, batch_id, approved, now)
    reviewer_type = lane_policy.get("reviewer_agent_type") or "opus-pr-reviewer"
    granted_n = 0
    for item_no in reserved:
        row = items_by_no[item_no]
        grant_id = secrets.token_hex(16)
        digest = _item_binding_digest(
            session_id,
            reviewer_type,
            batch_id,
            item_no,
            row["repo"],
            row["pr"],
            row["base_sha"],
            row["head_sha"],
            row["input_digest"],
        )
        conn.execute(
            """UPDATE review_items
               SET state=?, grant_id=?, grant_expires=?, grant_uses_left=?, binding_digest=?
               WHERE batch_id=? AND item_no=?""",
            ("GRANTED", grant_id, grant_expires, 1, digest, batch_id, item_no),
        )
        _lane_event(
            conn,
            "review_grant_issued",
            session_id=session_id,
            request_id=request_id,
            extra={
                "batch_id": batch_id,
                "grant_id": grant_id[:8],
                "item_no": item_no,
            },
        )
        granted_n += 1
    _reject_proposed(conn, batch_id, quota_rejected, "quota")
    not_approved = [n for n in all_nos if n not in set(approved)]
    _reject_proposed(conn, batch_id, not_approved, "not_approved")
    if granted_n >= 1:
        batch_state = "APPROVED"
        _set_batch_state(conn, batch_id, "APPROVED", now, expires=grant_expires)
    else:
        batch_state = "DENIED"
        _set_batch_state(conn, batch_id, "DENIED", now)
    _lane_event(
        conn,
        "review_batch_judged",
        session_id=session_id,
        request_id=request_id,
        extra={
            "batch_id": batch_id,
            "batch_state": batch_state,
            "decision": "ESCALATE",
            "granted": granted_n,
            "rejected": len(all_nos) - granted_n,
        },
    )
    if granted_n < 1:
        return _stop_denied_result(conn, request, fields, "review_quota", batch_id)
    rejected_map = {}
    for item_no in quota_rejected:
        rejected_map[item_no] = "quota"
    for item_no in not_approved:
        rejected_map[item_no] = "not_approved"
    granted_csv = ",".join(str(n) for n in reserved)
    rejected_csv = ",".join(
        "%s(%s)" % (n, rejected_map[n]) for n in all_nos if n in rejected_map
    )
    text = _review_batch_approved_text(batch_id, granted_csv, rejected_csv, reviewer_type)
    arb._transition(conn, request_id, "JUDGED_ESCALATE", decision="ESCALATE")
    arb._event(
        conn, "judge_decided", request_id=request_id, extra={"decision": "ESCALATE"},
    )
    return arb._result(
        "ESCALATE",
        None,
        ttl=ttl,
        pending=False,
        review_batch="APPROVED",
        review_batch_text=text,
        batch_id=batch_id,
        **fields,
    )


def is_lane_launch(tool_input, policy):
    """True when subagent_type is the reviewer, or the prompt starts REVIEW-GRANT."""
    if not isinstance(tool_input, dict):
        return False
    subagent = tool_input.get("subagent_type")
    if isinstance(subagent, str) and subagent.strip():
        subagent = subagent.strip()
    else:
        subagent = "general-purpose"
    reviewer = None
    if isinstance(policy, dict):
        reviewer = policy.get("reviewer_agent_type")
    if isinstance(reviewer, str) and reviewer and subagent == reviewer:
        return True
    prompt = tool_input.get("prompt")
    if not isinstance(prompt, str) or prompt == "":
        return False
    first = prompt.splitlines()[0] if prompt else ""
    return first.startswith("REVIEW-GRANT ")


def _launch_denied(session_id, code, extra=None, conn=None):
    """Write review_denied (no prompt text) and return a deny result."""
    payload = {"code": code}
    if extra:
        for key, value in extra.items():
            if key in ("prompt", "message", "content", "text", "command"):
                continue
            payload[key] = value
    if conn is not None:
        _lane_event(conn, "review_denied", session_id=session_id, extra=payload)
    else:
        with arb._db() as db:
            with arb._Tx(db):
                ensure_lane_schema(db)
                _lane_event(db, "review_denied", session_id=session_id, extra=payload)
    return {"allow": False, "reason": code}


def _header_first_line(tool_input):
    prompt = tool_input.get("prompt") if isinstance(tool_input, dict) else ""
    if not isinstance(prompt, str) or prompt == "":
        return ""
    return prompt.splitlines()[0] if prompt else ""


def _revalidate_header_bundle(inputs, digest):
    """Re-run the s4 bundle validator at inputs and check the header digest.

    Identity fields (repo, pr, base, head) are taken from meta.json so a
    header with a swapped head still reaches the in-transaction binding
    check (REVIEW_SCOPE_MISMATCH) instead of failing here.
    """
    meta_blob = _read_regular_file(os.path.join(inputs, "meta.json"), 65536)
    if meta_blob is None:
        return None, "meta.json is unreadable"
    try:
        meta = json.loads(meta_blob.decode("utf-8"))
    except (UnicodeError, json.JSONDecodeError):
        return None, "meta.json is not JSON"
    if not isinstance(meta, dict):
        return None, "meta.json is not JSON"
    items, reason = validate_manifest(
        {
            "schema_version": 1,
            "items": [
                {
                    "repo": meta.get("repo"),
                    "pr": meta.get("pr"),
                    "base_sha": meta.get("base_sha"),
                    "head_sha": meta.get("head_sha"),
                    "input_dir": inputs,
                    "input_digest": digest,
                }
            ],
        },
        1,
    )
    return items, reason


def gate_launch(payload, tool_input, now):
    """Allow or deny one opus-pr-reviewer launch. Fail closed. Never raises to allow."""
    session_id = ""
    if isinstance(payload, dict) and isinstance(payload.get("session_id"), str):
        session_id = payload["session_id"]
    if not isinstance(tool_input, dict):
        tool_input = {}
    policy = load_lane_policy()
    reviewer_type = "opus-pr-reviewer"
    if isinstance(policy, dict) and isinstance(policy.get("reviewer_agent_type"), str):
        reviewer_type = policy["reviewer_agent_type"] or reviewer_type

    subagent = tool_input.get("subagent_type")
    if isinstance(subagent, str) and subagent.strip():
        subagent = subagent.strip()
    else:
        subagent = "general-purpose"
    if subagent != reviewer_type:
        return _launch_denied(session_id, "REVIEW_AGENT_MISMATCH")

    import _agent_model as agent_model
    status = agent_model.reviewer_definition_status(
        "opus-pr-reviewer",
        _REVIEWER_IDENTITY_TOOLS,
        payload if isinstance(payload, dict) else None,
    )
    if status == "shadowed":
        return _launch_denied(session_id, "REVIEWER_SHADOWED")
    if status != "ok":
        return _launch_denied(session_id, "REVIEWER_DEFINITION_INVALID")

    if "model" in tool_input:
        return _launch_denied(session_id, "REVIEW_MODEL_OVERRIDE_DENIED")

    match = _GRANT_HEADER_RE.fullmatch(_header_first_line(tool_input))
    if match is None:
        return _launch_denied(session_id, "REVIEW_GRANT_MISSING")

    batch_id, item_s, repo, pr_s, base, head, inputs, digest = match.groups()
    item_no = int(item_s)
    pr = int(pr_s)

    # Bundle digest is checked here, before the transaction. The stored
    # binding_digest is compared inside the transaction below. A change
    # between those two points is accepted: the reviewer reads files at
    # run time, and any later change shows up in the post-run audit.
    items, _reason = _revalidate_header_bundle(inputs, digest)
    if items is None:
        return _launch_denied(session_id, "REVIEW_INPUT_CHANGED")

    tool_use_id = ""
    if isinstance(payload, dict) and isinstance(payload.get("tool_use_id"), str):
        tool_use_id = payload["tool_use_id"]

    with arb._db() as conn:
        with arb._Tx(conn):
            arb._sweep(conn, now)
            ensure_lane_schema(conn)
            if isinstance(policy, dict):
                sweep_lane(conn, policy, now)

            if tool_use_id:
                replay = conn.execute(
                    """SELECT i.state AS state, i.batch_id AS batch_id,
                              i.item_no AS item_no
                       FROM review_items i
                       JOIN review_batches b ON b.batch_id = i.batch_id
                       WHERE b.session_id=? AND i.tool_use_id=?""",
                    (session_id, tool_use_id),
                ).fetchone()
                if replay is not None and replay["state"] in _LAUNCHED_OR_LATER:
                    if (
                        replay["batch_id"] != batch_id
                        or int(replay["item_no"]) != item_no
                    ):
                        return _launch_denied(
                            session_id,
                            "REVIEW_SCOPE_MISMATCH",
                            extra={"batch_id": batch_id, "item_no": item_no},
                            conn=conn,
                        )
                    return {"allow": True, "replay": True}

            row = conn.execute(
                """SELECT i.* FROM review_items i
                   JOIN review_batches b ON b.batch_id = i.batch_id
                   WHERE i.batch_id=? AND i.item_no=? AND b.session_id=?""",
                (batch_id, item_no, session_id),
            ).fetchone()
            if row is None:
                return _launch_denied(session_id, "REVIEW_GRANT_MISSING", conn=conn)
            state = row["state"]
            uses_left = row["grant_uses_left"]
            grant_expires = row["grant_expires"]
            expired = grant_expires is None or grant_expires <= now
            live = (
                state == "GRANTED"
                and int(uses_left or 0) == 1
                and not expired
            )
            if not live:
                if state in _LAUNCHED_OR_LATER or (
                    state == "GRANTED" and (int(uses_left or 0) != 1 or expired)
                ):
                    return _launch_denied(session_id, "REVIEW_GRANT_MISSING", conn=conn)
                if state == "GRANT_EXPIRED":
                    return _launch_denied(session_id, "REVIEW_GRANT_MISSING", conn=conn)
                if state == "REJECTED":
                    return _launch_denied(
                        session_id,
                        "REVIEW_SCOPE_MISMATCH",
                        extra={"batch_id": batch_id, "item_no": item_no},
                        conn=conn,
                    )
                return _launch_denied(session_id, "REVIEW_GRANT_MISSING", conn=conn)

            if (
                row["repo"] != repo
                or int(row["pr"]) != pr
                or row["base_sha"] != base
                or row["head_sha"] != head
            ):
                return _launch_denied(
                    session_id,
                    "REVIEW_SCOPE_MISMATCH",
                    extra={"batch_id": batch_id, "item_no": item_no},
                    conn=conn,
                )
            if row["input_dir"] != inputs or row["input_digest"] != digest:
                return _launch_denied(
                    session_id,
                    "REVIEW_INPUT_CHANGED",
                    extra={"batch_id": batch_id, "item_no": item_no},
                    conn=conn,
                )
            # Stored binding compared inside the transaction (see pre-tx
            # bundle digest check above).
            expected = _item_binding_digest(
                session_id,
                reviewer_type,
                batch_id,
                item_no,
                repo,
                pr,
                base,
                head,
                digest,
            )
            if row["binding_digest"] != expected:
                return _launch_denied(
                    session_id,
                    "REVIEW_SCOPE_MISMATCH",
                    extra={"batch_id": batch_id, "item_no": item_no},
                    conn=conn,
                )

            if not isinstance(policy, dict):
                return _launch_denied(session_id, "REVIEW_LANE_ERROR", conn=conn)
            limits = effective_lane_limits(policy)
            max_concurrent = int(limits["max_concurrent_reviewers_per_session"])
            if active_leases(conn, session_id, now) + 1 > max_concurrent:
                return _launch_denied(
                    session_id,
                    "REVIEW_CONCURRENCY_LIMIT",
                    extra={"batch_id": batch_id, "item_no": item_no},
                    conn=conn,
                )
            if not consume(conn, (batch_id, item_no), now):
                return _launch_denied(session_id, "REVIEW_LANE_ERROR", conn=conn)
            lease = now + int(limits["review_lease_seconds"])
            conn.execute(
                """UPDATE review_items
                   SET state=?, grant_uses_left=?, tool_use_id=?, launched=?, lease_expires=?
                   WHERE batch_id=? AND item_no=?""",
                ("LAUNCHED", 0, tool_use_id, now, lease, batch_id, item_no),
            )
            extra = {"batch_id": batch_id, "item_no": item_no}
            _lane_event(
                conn, "review_grant_consumed", session_id=session_id, extra=extra,
            )
            _lane_event(
                conn, "review_launched", session_id=session_id, extra=extra,
            )
            return {"allow": True}


_DEFAULT_REVIEWER = "opus-pr-reviewer"
_lane_reviewer_cache = None


def _cached_lane_reviewer_type():
    """Cheap per-process reviewer_agent_type from the tiny lane policy JSON.

    Same cache as opus-arbitration-gate._cached_lane_reviewer_type (K2):
    (path, mtime, size) → name, falling back to the hard-coded default.
    This is not load_lane_policy. The gate keeps its own copy so maybe_lane
    does not import this module.
    """
    global _lane_reviewer_cache
    default = _DEFAULT_REVIEWER
    try:
        path = lane_policy_path()
        info = os.lstat(path)
        if not stat.S_ISREG(info.st_mode) or info.st_size > 65536:
            return default
        key = (path, info.st_mtime, info.st_size)
        cached = _lane_reviewer_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        name = default
        if isinstance(data, dict):
            raw = data.get("reviewer_agent_type")
            if isinstance(raw, str) and raw.strip():
                name = raw.strip()
        _lane_reviewer_cache = (key, name)
        return name
    except Exception:
        return default


def _payload_session(payload):
    if isinstance(payload, dict) and isinstance(payload.get("session_id"), str):
        return payload["session_id"]
    return ""


def _payload_tool_input(payload):
    tool_input = payload.get("tool_input") if isinstance(payload, dict) else None
    if isinstance(tool_input, dict):
        return tool_input
    return {}


def _payload_response(payload):
    response = payload.get("tool_response") if isinstance(payload, dict) else None
    if isinstance(response, dict):
        return response
    return {}


def _cheap_reviewer_identity(name):
    """True when name is the default reviewer or the policy's cached type."""
    if not isinstance(name, str):
        return False
    name = name.strip()
    if not name:
        return False
    if name == _DEFAULT_REVIEWER:
        return True
    return name == _cached_lane_reviewer_type()


def _cheap_reviewer_post(payload):
    """True for a reviewer PostToolUse/Failure without loading policy or the DB."""
    tool_input = _payload_tool_input(payload)
    subagent = tool_input.get("subagent_type")
    if _cheap_reviewer_identity(subagent):
        return True
    prompt = tool_input.get("prompt")
    if not isinstance(prompt, str) or prompt == "":
        return False
    first = prompt.splitlines()[0] if prompt else ""
    return first.startswith("REVIEW-GRANT ")


def _cheap_reviewer_stop(payload):
    """True for a reviewer SubagentStop without loading policy or the DB."""
    if not isinstance(payload, dict):
        return False
    return _cheap_reviewer_identity(payload.get("agent_type"))


def _log_review_post_error(payload):
    try:
        arb.record_event(
            "review_post_error",
            session_id=_payload_session(payload),
            extra={"lane": LANE},
        )
    except Exception:
        pass


def _item_by_tool_use(conn, session_id, tool_use_id):
    if not session_id or not tool_use_id:
        return None
    return conn.execute(
        """SELECT i.* FROM review_items i
           JOIN review_batches b ON b.batch_id = i.batch_id
           WHERE b.session_id=? AND i.tool_use_id=?""",
        (session_id, tool_use_id),
    ).fetchone()


def _item_by_agent(conn, session_id, agent_id):
    if not session_id or not agent_id:
        return None
    return conn.execute(
        """SELECT i.* FROM review_items i
           JOIN review_batches b ON b.batch_id = i.batch_id
           WHERE b.session_id=? AND i.agent_id=?""",
        (session_id, agent_id),
    ).fetchone()


def _response_str(response, key):
    value = response.get(key)
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


def _maybe_model_alert(conn, row, resolved_model, session_id, policy):
    """Record a model mismatch. Does not cancel the run (R19).

    A missing resolvedModel stays a model_alert. That is fail-safe auditing.
    """
    models = None
    if isinstance(policy, dict):
        models = policy.get("accepted_opus_models")
    if not isinstance(models, list) or not models:
        return
    if isinstance(resolved_model, str) and resolved_model in models:
        return
    if row["outcome"] == "model_alert":
        return
    conn.execute(
        "UPDATE review_items SET outcome=? WHERE batch_id=? AND item_no=?",
        ("model_alert", row["batch_id"], row["item_no"]),
    )
    _lane_event(
        conn,
        "review_model_alert",
        session_id=session_id,
        extra={
            "batch_id": row["batch_id"],
            "item_no": row["item_no"],
            "resolved_model": resolved_model if isinstance(resolved_model, str) else "",
        },
    )


def _finish_launched(conn, row, state, now, outcome, event, session_id, extra=None):
    """LAUNCHED → terminal. Returns False when the row was no longer LAUNCHED."""
    if row["state"] != "LAUNCHED":
        return False
    conn.execute(
        """UPDATE review_items
           SET state=?, finished=?, outcome=?
           WHERE batch_id=? AND item_no=? AND state='LAUNCHED'""",
        (state, now, outcome, row["batch_id"], row["item_no"]),
    )
    payload = {"batch_id": row["batch_id"], "item_no": row["item_no"]}
    if extra:
        payload.update(extra)
    _lane_event(conn, event, session_id=session_id, extra=payload)
    return True


def _stop_outcome(payload):
    message = payload.get("last_assistant_message") if isinstance(payload, dict) else ""
    if not isinstance(message, str):
        message = ""
    path = payload.get("agent_transcript_path") if isinstance(payload, dict) else ""
    if not isinstance(path, str):
        path = ""
    return json.dumps(
        {
            "agent_transcript_path": _clip_text(path, 200),
            "last_assistant_message": _clip_text(message, 200),
        },
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _stop_payload_digest(payload):
    body = {
        "agent_id": payload.get("agent_id") if isinstance(payload.get("agent_id"), str) else "",
        "agent_type": payload.get("agent_type") if isinstance(payload.get("agent_type"), str) else "",
        "agent_transcript_path": (
            payload.get("agent_transcript_path")
            if isinstance(payload.get("agent_transcript_path"), str)
            else ""
        ),
        "last_assistant_message": _clip_text(payload.get("last_assistant_message"), 200),
        "session_id": payload.get("session_id") if isinstance(payload.get("session_id"), str) else "",
    }
    return hashlib.sha256(arb._canonical_json(body).encode("utf-8")).hexdigest()


def _delete_pending_stop(conn, session_id, agent_id):
    if not session_id or not agent_id:
        return
    conn.execute(
        "DELETE FROM review_pending_stop WHERE session_id=? AND agent_id=?",
        (session_id, agent_id),
    )


def _apply_pending_stop(conn, row, session_id, now, policy):
    agent_id = row["agent_id"]
    if not agent_id:
        return False
    item_session = _batch_session(conn, row["batch_id"])
    if not item_session:
        item_session = session_id
    pending = conn.execute(
        "SELECT * FROM review_pending_stop WHERE session_id=? AND agent_id=?",
        (item_session, agent_id),
    ).fetchone()
    if pending is None:
        return False
    if pending["session_id"] != item_session:
        return False
    _delete_pending_stop(conn, item_session, agent_id)
    extra = {
        "agent_id": agent_id,
        "pending_stop": True,
        "payload_digest": pending["payload_digest"],
    }
    finished = _finish_launched(
        conn, row, "COMPLETED", now, "pending_stop", "review_completed", session_id, extra,
    )
    if finished:
        sweep_lane(conn, policy, now)
    return finished


def post_agent_event(payload, now=None):
    """Track a reviewer PostToolUse or PostToolUseFailure. Never raises."""
    try:
        _post_agent_event(payload, time.time() if now is None else now)
    except Exception:
        _log_review_post_error(payload)


def _post_agent_event(payload, now):
    if not isinstance(payload, dict) or not _cheap_reviewer_post(payload):
        return
    policy = load_lane_policy()
    event = payload.get("hook_event_name")
    session_id = _payload_session(payload)
    tool_use_id = payload.get("tool_use_id")
    if not isinstance(tool_use_id, str) or not tool_use_id:
        return
    with arb._db() as conn:
        with arb._Tx(conn):
            arb._sweep(conn, now)
            ensure_lane_schema(conn)
            if isinstance(policy, dict):
                sweep_lane(conn, policy, now)
            row = _item_by_tool_use(conn, session_id, tool_use_id)
            if row is None:
                return
            if event == "PostToolUseFailure":
                _finish_launched(
                    conn, row, "FAILED", now, "failed", "review_failed", session_id,
                    extra={"tool_use_id": tool_use_id},
                )
                sweep_lane(conn, policy, now)
                return
            if event != "PostToolUse":
                return
            response = _payload_response(payload)
            status = response.get("status")
            incoming_agent = _response_str(response, "agentId")
            incoming_model = _response_str(response, "resolvedModel")
            agent_id = row["agent_id"] or incoming_agent or None
            resolved_model = row["resolved_model"] or incoming_model or None
            if agent_id != row["agent_id"] or resolved_model != row["resolved_model"]:
                conn.execute(
                    """UPDATE review_items
                       SET agent_id=?, resolved_model=?
                       WHERE batch_id=? AND item_no=?""",
                    (agent_id, resolved_model, row["batch_id"], row["item_no"]),
                )
                row = _item_by_tool_use(conn, session_id, tool_use_id)
                if row is None:
                    return
            if status == "async_launched":
                if row["state"] == "LAUNCHED":
                    _maybe_model_alert(conn, row, resolved_model, session_id, policy)
                    row = _item_by_tool_use(conn, session_id, tool_use_id)
                    if row is None:
                        return
                    _apply_pending_stop(conn, row, session_id, now, policy)
                return
            if status == "completed":
                _maybe_model_alert(conn, row, resolved_model, session_id, policy)
                row = _item_by_tool_use(conn, session_id, tool_use_id)
                if row is None:
                    return
                if row["state"] != "LAUNCHED":
                    return
                outcome = row["outcome"] if row["outcome"] == "model_alert" else "completed"
                finished = _finish_launched(
                    conn, row, "COMPLETED", now, outcome, "review_completed", session_id,
                    extra={"agent_id": agent_id or "", "status": "completed"},
                )
                if finished:
                    _delete_pending_stop(conn, session_id, agent_id)
                sweep_lane(conn, policy, now)
                return
            shown = status if isinstance(status, str) and status else "unknown"
            if row["state"] == "LAUNCHED" and row["outcome"] != "model_alert":
                conn.execute(
                    "UPDATE review_items SET outcome=? WHERE batch_id=? AND item_no=?",
                    (_clip_text(shown, 200), row["batch_id"], row["item_no"]),
                )


def subagent_stop(payload, now=None):
    """Track a reviewer SubagentStop. Never raises."""
    try:
        _subagent_stop(payload, time.time() if now is None else now)
    except Exception:
        _log_review_post_error(payload)


def _subagent_stop(payload, now):
    if not isinstance(payload, dict) or not _cheap_reviewer_stop(payload):
        return
    policy = load_lane_policy()
    session_id = _payload_session(payload)
    agent_id = payload.get("agent_id")
    if not isinstance(agent_id, str) or not agent_id.strip():
        return
    agent_id = agent_id.strip()
    agent_type = payload.get("agent_type")
    if not isinstance(agent_type, str):
        agent_type = ""
    else:
        agent_type = agent_type.strip()
    with arb._db() as conn:
        with arb._Tx(conn):
            arb._sweep(conn, now)
            ensure_lane_schema(conn)
            if isinstance(policy, dict):
                sweep_lane(conn, policy, now)
            row = _item_by_agent(conn, session_id, agent_id)
            if row is None:
                digest = _stop_payload_digest(payload)
                conn.execute(
                    """INSERT OR REPLACE INTO review_pending_stop (
                           agent_id, session_id, agent_type, ts, payload_digest
                       ) VALUES (?,?,?,?,?)""",
                    (agent_id, session_id, agent_type, now, digest),
                )
                _lane_event(
                    conn,
                    "review_pending_stop",
                    session_id=session_id,
                    extra={"agent_id": agent_id, "agent_type": agent_type},
                )
                return
            if row["state"] == "LEASE_EXPIRED":
                _lane_event(
                    conn,
                    "review_completed_late",
                    session_id=session_id,
                    extra={
                        "agent_id": agent_id,
                        "batch_id": row["batch_id"],
                        "item_no": row["item_no"],
                    },
                )
                return
            if row["state"] != "LAUNCHED":
                return
            extra = {
                "agent_id": agent_id,
                "agent_transcript_path": (
                    payload.get("agent_transcript_path")
                    if isinstance(payload.get("agent_transcript_path"), str)
                    else ""
                ),
                "last_assistant_message": _clip_text(
                    payload.get("last_assistant_message"), 200,
                ),
            }
            _finish_launched(
                conn, row, "COMPLETED", now, _stop_outcome(payload),
                "review_completed", session_id, extra,
            )
            sweep_lane(conn, policy, now)


def _item_states(conn, batch_id):
    rows = conn.execute(
        """SELECT item_no, repo, pr, state FROM review_items
           WHERE batch_id=? ORDER BY item_no""",
        (batch_id,),
    ).fetchall()
    return [
        {
            "item_no": int(row["item_no"]),
            "repo": row["repo"],
            "pr": int(row["pr"]),
            "state": row["state"],
        }
        for row in rows
    ]


def status_payload(session_id):
    """Lane status for a session.

    Runs the arbitration and lane sweeps (writes), as the global status tools do.
    """
    lane_policy = load_lane_policy()
    global_policy = arb.load_policy()
    active, why = lane_active(lane_policy, global_policy)
    limits = effective_lane_limits(lane_policy) if isinstance(lane_policy, dict) else {}
    with arb._db() as conn:
        with arb._Tx(conn):
            now = time.time()
            arb._sweep(conn, now)
            ensure_lane_schema(conn)
            if isinstance(lane_policy, dict):
                sweep_lane(conn, lane_policy, now)
            remaining = {"session": 0, "day": 0}
            leases = 0
            batches = []
            if isinstance(lane_policy, dict) and session_id:
                remaining = budget_remaining(conn, limits, session_id, now)
                leases = active_leases(conn, session_id, now)
                rows = conn.execute(
                    """SELECT batch_id, state, item_count, created, expires
                       FROM review_batches WHERE session_id=? ORDER BY created""",
                    (session_id,),
                ).fetchall()
                for row in rows:
                    batches.append(
                        {
                            "batch_id": row["batch_id"],
                            "item_count": int(row["item_count"] or 0),
                            "items": _item_states(conn, row["batch_id"]),
                            "state": row["state"],
                        }
                    )
            return {
                "active_leases": int(leases),
                "batches": batches,
                "budget": {
                    "day": int(remaining.get("day") or 0),
                    "session": int(remaining.get("session") or 0),
                },
                "lane": {"active": bool(active), "reason": why},
                "limits": {key: int(limits[key]) for key in sorted(limits)},
                "session_id": session_id,
            }


def list_payload(day):
    """JSON summary of batches on a UTC day.

    Runs the arbitration and lane sweeps (writes), as the global status tools do.
    Session ids in the output are truncated to 8 characters.
    """
    if not isinstance(day, str) or _DAY_RE.fullmatch(day) is None:
        raise ReviewCliError("REVIEW_MANIFEST_INVALID", "day is not YYYY-MM-DD", 2)
    lane_policy = load_lane_policy()
    with arb._db() as conn:
        with arb._Tx(conn):
            now = time.time()
            arb._sweep(conn, now)
            ensure_lane_schema(conn)
            if isinstance(lane_policy, dict):
                sweep_lane(conn, lane_policy, now)
            rows = conn.execute(
                """SELECT batch_id, session_id, state, item_count, created
                   FROM review_batches ORDER BY created""",
            ).fetchall()
            batches = []
            for row in rows:
                if utc_day(row["created"]) != day:
                    continue
                batches.append(
                    {
                        "batch_id": row["batch_id"],
                        "item_count": int(row["item_count"] or 0),
                        "session_id": (row["session_id"] or "")[:8],
                        "state": row["state"],
                    }
                )
            return {"batches": batches, "day": day}


def _usage():
    print(
        "usage: review-batch request --manifest <path> [--session <id>] | "
        "status [--session <id>] | list [--day YYYY-MM-DD]",
        flush=True,
    )
    return _emit(False, {"code": "USAGE", "reason": "usage"}, 2)


def _flag(args, name):
    if name not in args:
        return None, args
    index = args.index(name)
    if index + 1 >= len(args):
        return None, None
    value = args[index + 1]
    rest = args[:index] + args[index + 2:]
    return value, rest


def _cli(argv):
    args = list(argv[1:])
    if not args:
        return _usage()
    command = args[0]
    rest = args[1:]
    if command == "request":
        manifest, rest = _flag(rest, "--manifest")
        if rest is None:
            return _usage()
        session, rest = _flag(rest, "--session")
        if rest is None or rest:
            return _usage()
        if not manifest:
            return _usage()
        result = request_batch(manifest, _session_id(session))
        print(
            "ARBITRATION_REQUIRED request_id=%s batch=%s"
            % (result["request_id"], result["batch_id"])
        )
        return _emit(
            True,
            {"batch_id": result["batch_id"], "request_id": result["request_id"]},
            0,
        )
    if command == "status":
        session, rest = _flag(rest, "--session")
        if rest is None or rest:
            return _usage()
        payload = status_payload(_session_id(session))
        return _emit(True, payload, 0)
    if command == "list":
        day, rest = _flag(rest, "--day")
        if rest is None or rest:
            return _usage()
        if day is None:
            day = utc_day(time.time())
        payload = list_payload(day)
        return _emit(True, payload, 0)
    return _usage()


def cli_main(argv):
    try:
        return _cli(argv)
    except ReviewCliError as exc:
        return _emit(False, {"code": exc.code, "reason": exc.reason}, exc.status)
    except Exception:
        return _emit(False, {"code": "REVIEW_LANE_ERROR", "reason": "internal error"}, 1)
