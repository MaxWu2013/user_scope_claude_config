"""Query round-trip and the statement classifiers.

:func:`classify_destructive`, :func:`classify_mutating`, and
:func:`extract_destructive_target` are pure Python (no ax / subprocess /
clipboard) and must remain runnable with zero GUI.

The GUI path (:func:`switch_database`, :func:`run_query`) drives DbGate
through the command palette as specified in DBGATE.md.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

from ..utils import ax, clipboard
from ..utils.ax import DbGateNotRunningError
from . import app

__all__ = [
    "DatabaseNotSwitchedError",
    "DestructiveRefusedError",
    "DbGateNoWindowError",
    "DbGateNotFrontmostError",
    "NoDatabaseSelectedError",
    "QueryResult",
    "ResultNotCopiedError",
    "WriteRefusedError",
    "QUERY_SETTLE_S",
    "RESULT_COPY_WAIT_S",
    "SWITCH_CONFIRM_S",
    "UI_STEP_S",
    "classify_destructive",
    "classify_mutating",
    "extract_destructive_target",
    "resolve_sql",
    "run_query",
    "switch_database",
]

# v1 fallbacks — DBGATE.md: no reliable query-finished signal.
UI_STEP_S: float = 0.35
QUERY_SETTLE_S: float = 1.5
# Cmd+C of the result grid is asynchronous; poll until the grid
# replaces the sentinel (or the wait expires).
RESULT_COPY_WAIT_S: float = 3.0
_RESULT_COPY_POLL_S: float = 0.2
# Pause after typing into the Cmd+D switcher so the filter can settle.
_SWITCHER_FILTER_S: float = 0.15
# After Enter in the switcher, poll the window title until it shows
# the requested database (or the wait expires).
SWITCH_CONFIRM_S: float = 3.0
_SWITCH_POLL_S: float = 0.2

_DESTRUCTIVE: frozenset[str] = frozenset({"DELETE", "TRUNCATE", "DROP"})
_MUTATING: frozenset[str] = (
    frozenset(
        {
            "INSERT",
            "UPDATE",
            "REPLACE",
            "MERGE",
            "ALTER",
            "CREATE",
            "RENAME",
            "GRANT",
            "REVOKE",
            "CALL",
            "LOAD",
        }
    )
    | _DESTRUCTIVE
)
_FILLER: frozenset[str] = frozenset(
    {
        "FROM",
        "TABLE",
        "DATABASE",
        "SCHEMA",
        "INDEX",
        "VIEW",
        "MATERIALIZED",
        "TEMP",
        "TEMPORARY",
        "IF",
        "EXISTS",
        "ONLY",
        "CONCURRENTLY",
    }
)
_WITH_CTE_FILLER: frozenset[str] = frozenset({"AS", "NOT", "MATERIALIZED"})
_KEYWORD_RE = re.compile(r"[A-Za-z_]+")
_UNQUOTED_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class DestructiveRefusedError(Exception):
    """Destructive SQL was refused by the confirmation gate."""


class WriteRefusedError(Exception):
    """A write was refused because ``--yes`` was not passed."""


class DatabaseNotSwitchedError(Exception):
    """Cmd+D did not leave the window titled with the requested database."""


class NoDatabaseSelectedError(Exception):
    """No ``--db`` override and no session ``last_database``."""


class DbGateNotFrontmostError(Exception):
    """DbGate did not become the frontmost app after activate."""


class DbGateNoWindowError(Exception):
    """DbGate is running but has no open window to receive keystrokes."""


class ResultNotCopiedError(Exception):
    """Clipboard still held the sentinel or the SQL after the grid copy."""


@dataclass(frozen=True, slots=True)
class QueryResult:
    """Columns and rows copied from the DbGate result grid."""

    columns: list[str]
    rows: list[dict[str, str]]


def _skip_trivia(sql: str, index: int) -> int:
    """Skip whitespace, ``--`` line comments, and ``/* */`` block comments.

    ``#`` is not a comment. Block comments are non-nested; an unclosed
    block consumes the rest of the string (no keyword).
    """
    n = len(sql)
    while index < n:
        ch = sql[index]
        if ch.isspace():
            index += 1
            continue
        if sql.startswith("--", index):
            newline = sql.find("\n", index + 2)
            if newline == -1:
                return n
            index = newline + 1
            continue
        if sql.startswith("/*", index):
            end = sql.find("*/", index + 2)
            if end == -1:
                return n
            index = end + 2
            continue
        break
    return index


def _skip_string(sql: str, index: int) -> int:
    """Skip a ``'...'`` or ``"..."`` string at ``index``. Doubled quotes escape.

    An unclosed string consumes the rest of ``sql``.
    """
    n = len(sql)
    quote = sql[index]
    index += 1
    while index < n:
        if sql[index] == quote:
            if index + 1 < n and sql[index + 1] == quote:
                index += 2
                continue
            return index + 1
        index += 1
    return n


def _skip_balanced_parens(sql: str, index: int) -> int:
    """Skip a parenthesized group at ``index``, respecting strings and comments."""
    n = len(sql)
    if index >= n or sql[index] != "(":
        return index
    depth = 0
    while index < n:
        index = _skip_trivia(sql, index)
        if index >= n:
            return n
        ch = sql[index]
        if ch in ("'", '"'):
            index = _skip_string(sql, index)
            continue
        if ch == "(":
            depth += 1
            index += 1
            continue
        if ch == ")":
            depth -= 1
            index += 1
            if depth == 0:
                return index
            continue
        index += 1
    return n


def _split_top_level_statements(sql: str) -> list[str]:
    """Split ``sql`` on semicolons that are not inside strings or comments."""
    n = len(sql)
    statements: list[str] = []
    start = 0
    index = 0
    while index < n:
        skipped = _skip_trivia(sql, index)
        if skipped > index:
            index = skipped
            continue
        ch = sql[index]
        if ch in ("'", '"'):
            index = _skip_string(sql, index)
            continue
        if ch == ";":
            statements.append(sql[start:index])
            start = index + 1
            index += 1
            continue
        index += 1
    statements.append(sql[start:])
    return statements


def _skip_with_prefix(sql: str, index: int) -> int:
    """Skip a ``WITH`` CTE prefix starting after the ``WITH`` keyword.

    Optional ``RECURSIVE``, then comma-separated CTEs: name, optional
    column-list parens, ``AS`` / ``NOT`` / ``MATERIALIZED`` filler,
    parenthesized body.
    """
    n = len(sql)
    index = _skip_trivia(sql, index)
    match = _KEYWORD_RE.match(sql, index)
    if match and match.group(0).upper() == "RECURSIVE":
        index = match.end()
    while index < n:
        index = _skip_trivia(sql, index)
        ident = _parse_ident_part(sql, index)
        if ident is None:
            return index
        index = ident[1]
        index = _skip_trivia(sql, index)
        if index < n and sql[index] == "(":
            index = _skip_balanced_parens(sql, index)
        while True:
            index = _skip_trivia(sql, index)
            match = _KEYWORD_RE.match(sql, index)
            if match and match.group(0).upper() in _WITH_CTE_FILLER:
                index = match.end()
                continue
            break
        index = _skip_trivia(sql, index)
        if index < n and sql[index] == "(":
            index = _skip_balanced_parens(sql, index)
        index = _skip_trivia(sql, index)
        if index < n and sql[index] == ",":
            index += 1
            continue
        return index
    return index


def _first_keyword(sql: str) -> tuple[str | None, int]:
    """Return ``(keyword_upper_or_None, index_after_keyword)``."""
    index = _skip_trivia(sql, 0)
    if index >= len(sql):
        return None, index
    match = _KEYWORD_RE.match(sql, index)
    if not match:
        return None, index
    return match.group(0).upper(), match.end()


def _statement_verb(sql: str) -> tuple[str | None, int]:
    """Return ``(verb_upper_or_None, index_after_verb)`` for one statement.

    A leading ``WITH`` CTE prefix is skipped so the real DML/query verb
    is returned.
    """
    index = _skip_trivia(sql, 0)
    if index >= len(sql):
        return None, index
    match = _KEYWORD_RE.match(sql, index)
    if not match:
        return None, index
    keyword = match.group(0).upper()
    after = match.end()
    if keyword != "WITH":
        return keyword, after
    index = _skip_with_prefix(sql, after)
    index = _skip_trivia(sql, index)
    match = _KEYWORD_RE.match(sql, index)
    if not match:
        return None, index
    return match.group(0).upper(), match.end()


def classify_destructive(sql: str) -> tuple[bool, str | None]:
    """Whether ``sql`` is destructive, plus a representative keyword.

    A script is destructive iff **any** top-level statement is
    ``DELETE``, ``TRUNCATE``, or ``DROP``. Top-level splits are on
    semicolons that are not inside ``'...'`` / ``"..."`` (doubled quotes
    escape) and not inside ``--`` line comments or ``/* */`` block
    comments. Leading ``WITH`` plus parenthesized CTE bodies is skipped
    so ``WITH ... DELETE`` is flagged.

    Comment skipping: whitespace, ``--`` line comments through end of
    line (including ``--`` with no space), and non-nested ``/* */`` block
    comments (unclosed block → no keyword). ``#`` is not a comment.

    When destructive, the returned keyword is the triggering verb
    (``DELETE`` / ``TRUNCATE`` / ``DROP``), not ``SELECT`` or ``WITH``.
    When not destructive, the script's first keyword is returned (so
    ``WITH ... SELECT`` still reports ``WITH``). Empty / no keyword →
    ``(False, None)``.
    """
    for stmt in _split_top_level_statements(sql):
        verb, _after = _statement_verb(stmt)
        if verb in _DESTRUCTIVE:
            return True, verb
    keyword, _ = _first_keyword(sql)
    if keyword is None:
        return False, None
    return False, keyword


def classify_mutating(sql: str) -> tuple[bool, str | None]:
    """Whether ``sql`` writes, plus the triggering verb.

    A script is mutating iff any top-level statement's verb (after a
    ``WITH`` CTE prefix, same splitting and prefix rules as
    :func:`classify_destructive`) is in :data:`_MUTATING`: ``INSERT``,
    ``UPDATE``, ``REPLACE``, ``MERGE``, ``ALTER``, ``CREATE``,
    ``RENAME``, ``GRANT``, ``REVOKE``, ``CALL``, ``LOAD``, plus
    ``DELETE`` / ``TRUNCATE`` / ``DROP``.

    When mutating, the returned keyword is that verb (not ``SELECT`` or
    ``WITH``). When not, the script's first keyword is returned
    (``WITH ... SELECT`` reports ``WITH``). Empty / no keyword →
    ``(False, None)``. ``SELECT`` / ``SHOW`` / ``DESCRIBE`` / ``EXPLAIN``
    are not mutating.
    """
    for stmt in _split_top_level_statements(sql):
        verb, _after = _statement_verb(stmt)
        if verb in _MUTATING:
            return True, verb
    keyword, _ = _first_keyword(sql)
    if keyword is None:
        return False, None
    return False, keyword


def _parse_ident_part(sql: str, index: int) -> tuple[str, int] | None:
    """Read one identifier part; return ``(inner_name, end_index)``."""
    n = len(sql)
    if index >= n:
        return None
    ch = sql[index]
    if ch == '"':
        pieces: list[str] = []
        cursor = index + 1
        while cursor < n:
            nxt = sql.find('"', cursor)
            if nxt == -1:
                return None
            pieces.append(sql[cursor:nxt])
            if nxt + 1 < n and sql[nxt + 1] == '"':
                pieces.append('"')
                cursor = nxt + 2
                continue
            return "".join(pieces), nxt + 1
        return None
    if ch == "`":
        end = sql.find("`", index + 1)
        if end == -1:
            return None
        return sql[index + 1 : end], end + 1
    if ch == "[":
        end = sql.find("]", index + 1)
        if end == -1:
            return None
        return sql[index + 1 : end], end + 1
    match = _UNQUOTED_IDENT_RE.match(sql, index)
    if not match:
        return None
    return match.group(0), match.end()


def _extract_target_at(sql: str, index: int) -> str | None:
    """Parse a table / object name starting after the destructive verb."""
    while True:
        index = _skip_trivia(sql, index)
        match = _KEYWORD_RE.match(sql, index)
        if match and match.group(0).upper() in _FILLER:
            index = match.end()
            continue
        break
    index = _skip_trivia(sql, index)
    first = _parse_ident_part(sql, index)
    if first is None:
        return None
    parts = [first[0]]
    index = first[1]
    while index < len(sql) and sql[index] == ".":
        nxt = _parse_ident_part(sql, index + 1)
        if nxt is None:
            break
        parts.append(nxt[0])
        index = nxt[1]
    return ".".join(parts)


def extract_destructive_target(sql: str) -> str | None:
    """Best-effort table / object name of the triggering destructive statement.

    Finds the first top-level ``DELETE`` / ``TRUNCATE`` / ``DROP`` (after
    a ``WITH`` CTE prefix when present). Skips filler tokens ``FROM,
    TABLE, DATABASE, SCHEMA, INDEX, VIEW, MATERIALIZED, TEMP, TEMPORARY,
    IF, EXISTS, ONLY, CONCURRENTLY`` (and comments/whitespace between
    them). Then takes the next identifier:

    * unquoted ``[A-Za-z_][A-Za-z0-9_]*`` with optional ``.`` segments
    * ``"double"`` (``""`` escape), backtick, or ``[brackets]``

    Quoted parts are dequoted (and ``""`` unescaped) then joined with
    ``.`` so the TTY confirmation prompt compares against a table name,
    not SQL punctuation. Returns ``None`` if no destructive statement
    or no identifier is found. Used only for the TTY confirmation prompt.
    """
    for stmt in _split_top_level_statements(sql):
        verb, after = _statement_verb(stmt)
        if verb in _DESTRUCTIVE:
            return _extract_target_at(stmt, after)
    return None


def resolve_sql(sql_or_file: str) -> str:
    """If ``sql_or_file`` starts with ``@``, read that path; else return it."""
    if sql_or_file.startswith("@"):
        path = Path(sql_or_file[1:]).expanduser()
        return path.read_text(encoding="utf-8")
    return sql_or_file


def switch_database(name: str) -> None:
    """Activate DbGate and switch to ``name`` via Cmd+D.

    A cold launch can be frontmost with zero windows. Keystrokes are
    refused until a window exists. If the front window title already
    ends with `` - {name} - DbGate``, return without sending a key.
    Each remaining switch keystroke (Cmd+D, the database name, Enter)
    is sent only while DbGate is frontmost; if focus is lost,
    :class:`DbGateNotFrontmostError` is raised and Escape is not sent.
    After Enter, the front window title must end with
    `` - {name} - DbGate`` within :data:`SWITCH_CONFIRM_S`.
    Otherwise Escape is sent and :class:`DatabaseNotSwitchedError` is
    raised, before any caller can paste SQL.
    """
    if not app.is_running():
        raise DbGateNotRunningError("DbGate is not running")
    if not ax.activate():
        raise DbGateNotFrontmostError(
            "DbGate did not become frontmost after activate"
        )
    _require_open_window()
    if _title_shows_database(_window_title(), name):
        return
    _send_key_guarded("d", command=True)
    time.sleep(UI_STEP_S)
    _require_frontmost()
    ax.type_text(name)
    time.sleep(_SWITCHER_FILTER_S)
    _send_key_guarded("enter")
    time.sleep(UI_STEP_S)
    _confirm_switched(name)


def _window_title() -> str | None:
    """Title of DbGate window 1. Does not send keys.

    ``None`` when System Events returns a blank name.
    """
    script = (
        'tell application "System Events" to get name of window 1 of process '
        f"{ax.quote_as(ax.PROCESS_NAME)}"
    )
    title = ax.run_osascript([script]).strip()
    if not title:
        return None
    return title


def _title_shows_database(title: str | None, name: str) -> bool:
    """Whether ``title`` is a DbGate window for ``name``."""
    return title is not None and title.endswith(f" - {name} - DbGate")


def _confirm_switched(name: str) -> None:
    """Poll the window title until it shows ``name``, or give up.

    Sends Escape and raises :class:`DatabaseNotSwitchedError` when the
    title never ends with `` - {name} - DbGate``. The message names the
    expected database and the last title seen.
    """
    deadline = time.monotonic() + SWITCH_CONFIRM_S
    title = _window_title()
    while not _title_shows_database(title, name):
        if time.monotonic() >= deadline:
            break
        remaining = deadline - time.monotonic()
        time.sleep(min(_SWITCH_POLL_S, remaining))
        title = _window_title()
    if _title_shows_database(title, name):
        return
    ax.send_key("escape")
    raise DatabaseNotSwitchedError(
        f"DbGate did not switch to {name}; window title is {title!r}"
    )


def _window_count() -> int:
    """How many windows System Events sees for DbGate. Does not send keys."""
    script = (
        'tell application "System Events" to count windows of process '
        f"{ax.quote_as(ax.PROCESS_NAME)}"
    )
    return int(ax.run_osascript([script]).strip())


def _require_open_window() -> None:
    """Raise if DbGate has no window that can receive keystrokes."""
    if _window_count() == 0:
        raise DbGateNoWindowError("DbGate has no open window")


def _require_frontmost() -> None:
    """Raise if DbGate is not frontmost or has no window. Does not send keys."""
    if not ax.is_frontmost():
        raise DbGateNotFrontmostError("DbGate is not the frontmost app")
    _require_open_window()


def _send_key_guarded(
    key: str,
    *,
    command: bool = False,
    shift: bool = False,
    option: bool = False,
    control: bool = False,
) -> None:
    """Send one key only while DbGate is frontmost and has a window."""
    _require_frontmost()
    ax.send_key(
        key,
        command=command,
        shift=shift,
        option=option,
        control=control,
    )


def _read_result_grid(sql: str) -> QueryResult:
    """Copy the result grid with Cmd+A / Cmd+C and parse columns plus rows.

    Writes a unique sentinel first. Cmd+C only copies the grid when the
    grid has focus (DbGate 6.4 binds that command to Cmd+C, and only
    while a grid is focused). If the editor has focus, Cmd+C copies
    ``sql`` instead. The clipboard is polled every
    ``_RESULT_COPY_POLL_S`` for up to :data:`RESULT_COPY_WAIT_S`. If it
    is still the sentinel or still ``sql``, the grid copy did not happen.

    ``ax.wait_until`` evaluates an AppleScript condition inside System
    Events, so it cannot poll :func:`clipboard.paste`. Nothing is typed
    into the editor. Cmd+A and Cmd+C are each sent only while DbGate is
    frontmost.
    """
    sentinel = "__dbgate_harness_sentinel_" + uuid4().hex
    clipboard.copy(sentinel)
    _send_key_guarded("a", command=True)
    _send_key_guarded("c", command=True)
    deadline = time.monotonic() + RESULT_COPY_WAIT_S
    copied = clipboard.paste()
    while copied == sentinel or copied == sql:
        if time.monotonic() >= deadline:
            break
        remaining = deadline - time.monotonic()
        time.sleep(min(_RESULT_COPY_POLL_S, remaining))
        copied = clipboard.paste()
    if copied == sentinel or copied == sql:
        raise ResultNotCopiedError(
            "the result grid was not copied; "
            "the query may or may not have run"
        )
    return QueryResult(
        columns=clipboard.parse_datagrid_columns(copied),
        rows=clipboard.parse_datagrid_tsv(copied),
    )


def run_query(
    database: str, sql: str, *, settle_s: float = QUERY_SETTLE_S
) -> QueryResult:
    """Execute ``sql`` against ``database`` via the DBGATE.md round-trip.

    Never ``type_text``s the SQL — it is placed on the clipboard and
    pasted. Does not move focus onto the result grid (unverified). Does
    not use ``dataGrid.deleteSelectedRows`` or Export / Cmd+E.

    Refuses every keystroke when DbGate has no open window, and refuses
    each keystroke (new tab, editor, paste, run, and the grid copy)
    unless DbGate is still frontmost. A failed database switch raises
    :class:`DatabaseNotSwitchedError` before the SQL is pasted. A failed
    grid copy raises :class:`ResultNotCopiedError` instead of reporting
    zero rows.
    """
    switch_database(database)
    _send_key_guarded("t", command=True)
    time.sleep(UI_STEP_S)
    _send_key_guarded("a", command=True)
    _send_key_guarded("delete")
    clipboard.copy(sql)
    _send_key_guarded("v", command=True)
    _send_key_guarded("enter", command=True)
    time.sleep(settle_s)
    return _read_result_grid(sql)
