"""Pure unit tests for cli_anything.dbgate classifiers and TSV parsing.

No DbGate.app, no Accessibility permission, and no clipboard subprocess.
"""

from __future__ import annotations

import json

import pytest

from cli_anything.dbgate.core import query as query_mod
from cli_anything.dbgate.core.query import (
    DatabaseNotSwitchedError,
    DbGateNoWindowError,
    DbGateNotFrontmostError,
    QueryResult,
    ResultNotCopiedError,
    classify_destructive,
    classify_mutating,
    extract_destructive_target,
    run_query,
)
from cli_anything.dbgate.core.session import SessionState
from cli_anything.dbgate.dbgate_cli import GlobalOpts, dispatch
from cli_anything.dbgate.utils.clipboard import (
    parse_datagrid_columns,
    parse_datagrid_tsv,
)


def test_plain_select_not_destructive():
    sql = "SELECT * FROM users"
    assert classify_destructive(sql) == (False, "SELECT")
    assert extract_destructive_target(sql) is None


def test_plain_delete_is_destructive_with_target():
    sql = "DELETE FROM users WHERE id=1"
    assert classify_destructive(sql) == (True, "DELETE")
    assert extract_destructive_target(sql) == "users"


def test_plain_truncate_is_destructive_with_target():
    sql = "TRUNCATE TABLE logs"
    assert classify_destructive(sql) == (True, "TRUNCATE")
    assert extract_destructive_target(sql) == "logs"


def test_plain_drop_is_destructive_with_target():
    sql = "DROP TABLE widgets"
    assert classify_destructive(sql) == (True, "DROP")
    assert extract_destructive_target(sql) == "widgets"


def test_later_delete_is_destructive_with_that_target():
    sql = "SELECT 1; DELETE FROM users"
    assert classify_destructive(sql) == (True, "DELETE")
    assert extract_destructive_target(sql) == "users"


def test_with_delete_is_destructive():
    sql = "WITH x AS (SELECT 1) DELETE FROM users"
    assert classify_destructive(sql) == (True, "DELETE")
    assert extract_destructive_target(sql) == "users"


def test_leading_line_comment_before_delete_is_destructive():
    sql = "-- cleanup\nDELETE FROM users"
    assert classify_destructive(sql) == (True, "DELETE")
    assert extract_destructive_target(sql) == "users"


def test_leading_block_comment_before_delete_is_destructive():
    sql = "/* cleanup */ DELETE FROM users"
    assert classify_destructive(sql) == (True, "DELETE")
    assert extract_destructive_target(sql) == "users"


def test_delete_inside_line_comment_then_select_is_not_destructive():
    sql = "-- DELETE FROM users\nSELECT * FROM users"
    assert classify_destructive(sql) == (False, "SELECT")
    assert extract_destructive_target(sql) is None


def test_delete_inside_block_comment_then_select_is_not_destructive():
    sql = "/* DELETE FROM users */ SELECT * FROM users"
    assert classify_destructive(sql) == (False, "SELECT")
    assert extract_destructive_target(sql) is None


def test_semicolon_inside_string_is_not_a_statement_boundary():
    sql = "INSERT INTO t(msg) VALUES ('a;b'); DELETE FROM t"
    assert classify_destructive(sql) == (True, "DELETE")
    assert extract_destructive_target(sql) == "t"


def test_regression_select_star_not_destructive():
    assert classify_destructive("SELECT * FROM users") == (False, "SELECT")


def test_regression_delete_from_users_where_id():
    sql = "DELETE FROM users WHERE id=1"
    is_dest, keyword = classify_destructive(sql)
    assert is_dest is True
    assert keyword == "DELETE"
    assert extract_destructive_target(sql) == "users"


def test_regression_line_comment_then_select_not_destructive():
    sql = "-- delete these later\nSELECT * FROM users"
    assert classify_destructive(sql) == (False, "SELECT")


def test_regression_block_comment_then_select_not_destructive():
    sql = "/* drop this comment */ SELECT 1"
    assert classify_destructive(sql) == (False, "SELECT")


def test_regression_truncate_table_logs():
    sql = "TRUNCATE TABLE logs"
    is_dest, keyword = classify_destructive(sql)
    assert is_dest is True
    assert keyword == "TRUNCATE"
    assert extract_destructive_target(sql) == "logs"


def test_with_select_reports_with_and_is_not_destructive():
    sql = "WITH x AS (SELECT 1) SELECT * FROM x"
    assert classify_destructive(sql) == (False, "WITH")
    assert extract_destructive_target(sql) is None


def test_empty_sql_is_not_destructive():
    assert classify_destructive("") == (False, None)
    assert extract_destructive_target("") is None


def test_parse_datagrid_tsv_empty():
    assert parse_datagrid_tsv("") == []


def test_parse_datagrid_tsv_header_and_rows():
    text = "id\tname\n1\tada\n2\tbob"
    assert parse_datagrid_tsv(text) == [
        {"id": "1", "name": "ada"},
        {"id": "2", "name": "bob"},
    ]


def test_parse_datagrid_tsv_extra_cells_dropped():
    text = "id\tname\n1\tada\textra"
    assert parse_datagrid_tsv(text) == [{"id": "1", "name": "ada"}]


def test_parse_datagrid_tsv_missing_cells_are_empty_string():
    text = "id\tname\n1"
    assert parse_datagrid_tsv(text) == [{"id": "1", "name": ""}]


def test_parse_datagrid_tsv_duplicate_headers_keep_last():
    text = "id\tid\n1\t2"
    assert parse_datagrid_tsv(text) == [{"id": "2"}]


_SQL = "SELECT 1 AS a"
_GRID = "id\tname\n1\tada"


class _FakeClock:
    """Advances only when the code under test sleeps. No real waiting."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        # Editor and switcher pauses run before the copy poll. Past this,
        # a loop that ignores RESULT_COPY_WAIT_S is not making progress.
        if self.now > 30:
            raise AssertionError(
                f"stubbed sleep ran away ({self.now}s); the copy poll "
                "should stop at RESULT_COPY_WAIT_S"
            )


class _FakeClipboard:
    """In-memory clipboard. ``paste`` never calls ``pbpaste``."""

    def __init__(self) -> None:
        self.value = ""
        self.copies: list[str] = []
        self.pastes: list[str] = []
        self.paste_count = 0
        self.stick_copies: int | None = None
        self.land_on_poll: int | None = None
        self.landed = ""

    def copy(self, text: str) -> None:
        self.copies.append(text)
        if (
            self.stick_copies is not None
            and len(self.copies) > self.stick_copies
        ):
            return
        self.value = text

    def paste(self) -> str:
        self.paste_count += 1
        if (
            self.land_on_poll is not None
            and self.paste_count >= self.land_on_poll
        ):
            text = self.landed
        else:
            text = self.value
        self.pastes.append(text)
        return text


def _install_query_boundaries(
    monkeypatch: pytest.MonkeyPatch,
    clip: _FakeClipboard,
    *,
    frontmost: bool = True,
    frontmost_steps: list[bool] | None = None,
    windows: int = 1,
    titles: list[str] | None = None,
) -> tuple[list[tuple[str, object, ...]], _FakeClock]:
    """Stub every OS boundary ``run_query`` touches. No pbcopy or osascript.

    ``titles`` scripts successive window-title reads. The first read is
    the pre-switch check; a title that already ends with the target
    database skips the keystrokes. Later reads are the confirmation
    polls. When omitted, the title ends with the database name passed
    to ``type_text``, so the pre-switch check does not match and the
    switch confirms on the first poll after the name is typed.

    ``frontmost_steps`` scripts successive ``is_frontmost`` results.
    When omitted, every check returns ``frontmost``. Past the end of
    the list, the last value is repeated.
    """
    clock = _FakeClock()
    events: list[tuple[str, object, ...]] = []
    typed = {"name": ""}
    title_reads = {"n": 0}
    front_reads = {"n": 0}

    def send_key(
        key: str,
        *,
        command: bool = False,
        shift: bool = False,
        option: bool = False,
        control: bool = False,
    ) -> None:
        events.append(("send_key", key, command, shift, option, control))

    def type_text(text: str) -> None:
        events.append(("type_text", text))
        typed["name"] = text

    def is_frontmost() -> bool:
        if frontmost_steps:
            index = front_reads["n"]
            front_reads["n"] += 1
            value = (
                frontmost_steps[index]
                if index < len(frontmost_steps)
                else frontmost_steps[-1]
            )
        else:
            value = frontmost
        events.append(("is_frontmost", value))
        return value

    def activate(*_args: object, **_kwargs: object) -> bool:
        events.append(("activate", True))
        return True

    def is_running() -> bool:
        events.append(("is_running", True))
        return True

    def run_osascript(
        script_lines: list[str], timeout_s: float = 30.0
    ) -> str:
        events.append(("run_osascript", tuple(script_lines), timeout_s))
        script = "\n".join(script_lines)
        if "name of window 1 of process" in script:
            index = title_reads["n"]
            title_reads["n"] += 1
            if titles:
                if index < len(titles):
                    return titles[index]
                return titles[-1]
            return f"Query #1 - {typed['name']} - DbGate"
        return str(windows)

    monkeypatch.setattr(query_mod.ax, "send_key", send_key)
    monkeypatch.setattr(query_mod.ax, "type_text", type_text)
    monkeypatch.setattr(query_mod.ax, "is_frontmost", is_frontmost)
    monkeypatch.setattr(query_mod.ax, "activate", activate)
    monkeypatch.setattr(query_mod.ax, "run_osascript", run_osascript)
    monkeypatch.setattr(query_mod.app, "is_running", is_running)
    monkeypatch.setattr(query_mod.clipboard, "copy", clip.copy)
    monkeypatch.setattr(query_mod.clipboard, "paste", clip.paste)
    monkeypatch.setattr(query_mod.time, "sleep", clock.sleep)
    monkeypatch.setattr(query_mod.time, "monotonic", clock.monotonic)
    return events, clock


def test_parse_datagrid_columns_header_and_rows():
    text = "id\tname\n1\tada\n2\tbob"
    assert parse_datagrid_columns(text) == ["id", "name"], (
        f"header cells should be the columns when data rows follow, got "
        f"{parse_datagrid_columns(text)!r}"
    )


def test_parse_datagrid_columns_header_only_and_tsv_empty():
    text = "id\tname"
    assert parse_datagrid_columns(text) == ["id", "name"], (
        f"a header-only grid should still expose its columns, got "
        f"{parse_datagrid_columns(text)!r}"
    )
    assert parse_datagrid_tsv(text) == [], (
        f"a header-only grid has no data rows, got {parse_datagrid_tsv(text)!r}"
    )


def test_parse_datagrid_columns_empty():
    assert parse_datagrid_columns("") == [], (
        "empty grid text should have no columns"
    )


def test_run_query_sentinel_never_replaced_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    _install_query_boundaries(monkeypatch, clip)
    try:
        result = run_query("dev", _SQL)
    except ResultNotCopiedError:
        assert clip.pastes, "the copy wait should read the clipboard"
        assert all(
            item.startswith("__dbgate_harness_sentinel_") for item in clip.pastes
        ), f"polls should still see the sentinel, got {clip.pastes[:2]!r}"
        return
    raise AssertionError(
        "a clipboard that stays on the sentinel must raise "
        f"ResultNotCopiedError, got {result!r}"
    )


def test_run_query_clipboard_still_holds_sql_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    # The SQL write sticks; the later sentinel write does not, so every
    # poll still reads the statement that was pasted into the editor.
    clip.stick_copies = 1
    _install_query_boundaries(monkeypatch, clip)
    try:
        result = run_query("dev", _SQL)
    except ResultNotCopiedError:
        assert clip.pastes and all(item == _SQL for item in clip.pastes), (
            "every poll should still read the SQL that was pasted into "
            f"the editor, got {clip.pastes[:2]!r}"
        )
        return
    raise AssertionError(
        "clipboard still holding the SQL must raise ResultNotCopiedError "
        f"(an empty row list used to hide a missed copy), got {result!r}"
    )


def test_run_query_copy_lands_on_third_poll(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    clip.land_on_poll = 3
    clip.landed = _GRID
    _install_query_boundaries(monkeypatch, clip)
    result = run_query("dev", _SQL)
    assert result == QueryResult(
        columns=["id", "name"],
        rows=[{"id": "1", "name": "ada"}],
    ), f"expected the grid from poll 3, got {result!r}"
    assert clip.paste_count == 3, (
        "the grid copy should be accepted on the 3rd poll, "
        f"saw {clip.paste_count} clipboard reads"
    )


def test_run_query_header_only_grid_is_empty_result(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    clip.land_on_poll = 1
    clip.landed = "id\tname"
    _install_query_boundaries(monkeypatch, clip)
    try:
        result = run_query("dev", _SQL)
    except ResultNotCopiedError as exc:
        raise AssertionError(
            "a header-only grid is a real empty result, not a missed copy"
        ) from exc
    assert result.columns == ["id", "name"], (
        f"header-only grid should set columns, got {result.columns!r}"
    )
    assert result.rows == [], (
        f"header-only grid should have no rows, got {result.rows!r}"
    )


def test_run_query_not_frontmost_skips_editor_keys(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(
        monkeypatch, clip, frontmost=False
    )
    try:
        run_query("dev", _SQL)
    except DbGateNotFrontmostError as exc:
        assert "not the frontmost app" in str(exc), str(exc)
    else:
        raise AssertionError(
            "run_query must raise DbGateNotFrontmostError when "
            "is_frontmost() is false before the editor keys"
        )
    front = [ev for ev in events if ev[0] == "is_frontmost"]
    assert front == [("is_frontmost", False)], (
        f"is_frontmost() should have been checked and been false, got {front!r}"
    )
    front_at = events.index(("is_frontmost", False))
    editor_keys_after = [
        ev
        for ev in events[front_at + 1 :]
        if ev[0] == "send_key"
        and ((ev[1] == "a" and ev[2] is True) or ev[1] == "delete")
    ]
    editor_keys_before = [
        ev
        for ev in events[:front_at]
        if ev[0] == "send_key"
        and ((ev[1] == "a" and ev[2] is True) or ev[1] == "delete")
    ]
    assert editor_keys_after == [], (
        "send_key('a', command=True) / send_key('delete') were recorded "
        f"after is_frontmost() returned false: {editor_keys_after!r}"
    )
    assert editor_keys_before == [], (
        "editor keys were sent before the frontmost check: "
        f"{editor_keys_before!r}"
    )


def _dispatch_query_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    run_query_stub,
    *,
    sql: str = _SQL,
    yes: bool = False,
    dry_run: bool = False,
) -> int:
    """Call ``dispatch`` with ``run_query`` stubbed. No GUI and no real session file."""
    monkeypatch.setattr(query_mod, "run_query", run_query_stub)
    monkeypatch.setattr(
        "cli_anything.dbgate.core.session.SESSION_PATH",
        tmp_path / "session.json",
    )
    return dispatch(
        "query",
        "run",
        opts=GlobalOpts(as_json=True, dry_run=dry_run),
        state=SessionState(last_database="dev"),
        params={"sql_or_file": sql, "db": "dev", "yes": yes},
    )


def test_dispatch_maps_result_not_copied(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    def stub(_database: str, _sql: str, **_kwargs: object) -> QueryResult:
        raise ResultNotCopiedError(
            "the result grid was not copied; "
            "the query may or may not have run"
        )

    code = _dispatch_query_run(monkeypatch, tmp_path, stub)
    body = json.loads(capsys.readouterr().out)
    assert code == 1, f"result_not_copied should exit 1, got {code}"
    assert body["ok"] is False, body
    assert body["error"]["code"] == "result_not_copied", body["error"]
    remediation = body["error"]["remediation"]
    assert "On DbGate 6.4 the result grid must have focus" in remediation, (
        remediation
    )
    assert "which the harness cannot give it" in remediation, remediation
    assert "the statement may have run" in remediation, remediation


def test_dispatch_success_payload_has_columns_rows_and_count(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    def stub(_database: str, _sql: str, **_kwargs: object) -> QueryResult:
        return QueryResult(
            columns=["id", "name"],
            rows=[{"id": "1", "name": "ada"}],
        )

    code = _dispatch_query_run(monkeypatch, tmp_path, stub)
    body = json.loads(capsys.readouterr().out)
    assert code == 0, f"a successful query run should exit 0, got {code}"
    assert body["ok"] is True, body
    payload = body["result"]
    assert payload["columns"] == ["id", "name"], payload
    assert payload["rows"] == [{"id": "1", "name": "ada"}], payload
    assert payload["row_count"] == 1, payload


def test_run_query_zero_windows_raises_before_keystrokes(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(monkeypatch, clip, windows=0)
    try:
        run_query("dev", _SQL)
    except DbGateNoWindowError as exc:
        assert str(exc) == "DbGate has no open window", str(exc)
    else:
        raise AssertionError(
            "run_query must raise DbGateNoWindowError when DbGate "
            "has no open window"
        )
    sent = [ev for ev in events if ev[0] == "send_key"]
    assert sent == [], (
        "Cmd+D / Cmd+T must not be sent when DbGate has no window, "
        f"got {sent!r}"
    )
    scripts = [
        line
        for ev in events
        if ev[0] == "run_osascript"
        for line in ev[1]
    ]
    assert any("count windows of process" in line for line in scripts), (
        "a zero-window refusal should come from the System Events "
        f"window count, got {scripts!r}"
    )


def test_run_query_one_window_proceeds(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    clip.land_on_poll = 1
    clip.landed = _GRID
    events, _clock = _install_query_boundaries(monkeypatch, clip, windows=1)
    result = run_query("dev", _SQL)
    assert result == QueryResult(
        columns=["id", "name"],
        rows=[{"id": "1", "name": "ada"}],
    ), f"one open window should let the query finish, got {result!r}"
    keys = [(ev[1], ev[2]) for ev in events if ev[0] == "send_key"]
    assert ("d", True) in keys, (
        f"Cmd+D should be sent when a window is open, got {keys!r}"
    )
    assert ("t", True) in keys, (
        f"Cmd+T should be sent when a window is open, got {keys!r}"
    )


def test_dispatch_maps_dbgate_no_window(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    def stub(_database: str, _sql: str, **_kwargs: object) -> QueryResult:
        raise DbGateNoWindowError("DbGate has no open window")

    code = _dispatch_query_run(monkeypatch, tmp_path, stub)
    body = json.loads(capsys.readouterr().out)
    assert code == 1, f"dbgate_no_window should exit 1, got {code}"
    assert body["ok"] is False, body
    assert body["error"]["code"] == "dbgate_no_window", body["error"]
    assert body["error"]["message"] == "DbGate has no open window", body["error"]
    assert body["error"]["remediation"] == (
        "Open a DbGate window and connect to the database (DbGate starts "
        "without one after a cold launch), then retry."
    ), body["error"]


def _title_reads(
    events: list[tuple[str, object, ...]],
) -> list[tuple[str, object, ...]]:
    return [
        ev
        for ev in events
        if ev[0] == "run_osascript"
        and any("name of window 1 of process" in str(line) for line in ev[1])
    ]


def test_switch_database_confirms_on_second_title_poll(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, clock = _install_query_boundaries(
        monkeypatch,
        clip,
        titles=[
            # Pre-switch read: still on xianshi, so the switch is not skipped.
            "Query #26 - xianshi - DbGate",
            # Confirmation polls: first miss, then the title shows config.
            "Query #26 - xianshi - DbGate",
            "Query #27 - config - DbGate",
        ],
    )
    query_mod.switch_database("config")
    assert len(_title_reads(events)) == 3, _title_reads(events)
    assert not any(
        ev[0] == "send_key" and ev[1] == "escape" for ev in events
    ), events
    assert clock.now == pytest.approx(0.35 + 0.15 + 0.35 + 0.2)


def test_run_query_wrong_database_title_sends_escape_and_no_paste(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(
        monkeypatch,
        clip,
        titles=["Query #26 - xianshi - DbGate"],
    )
    with pytest.raises(DatabaseNotSwitchedError) as caught:
        run_query("config", _SQL)
    message = str(caught.value)
    assert "config" in message, message
    assert "Query #26 - xianshi - DbGate" in message, message
    assert any(ev[0] == "send_key" and ev[1] == "escape" for ev in events), (
        events
    )
    pasted = [
        ev
        for ev in events
        if ev[0] == "send_key" and ev[1] == "v" and ev[2] is True
    ]
    assert pasted == [], pasted


def test_run_query_grid_copy_uses_cmd_c(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    # The SQL write sticks; the sentinel does not. Cmd+C then still
    # reads the statement, which is what an unfocused grid copies.
    clip.stick_copies = 1
    events, _clock = _install_query_boundaries(monkeypatch, clip)
    with pytest.raises(ResultNotCopiedError):
        run_query("dev", _SQL)
    assert clip.pastes and all(item == _SQL for item in clip.pastes), (
        clip.pastes[:2]
    )
    typed = [ev for ev in events if ev[0] == "type_text"]
    assert typed == [("type_text", "dev")], (
        "the switcher types the database name; the grid copy must not "
        f"type into the editor, got {typed!r}"
    )
    f1 = [
        ev
        for ev in events
        if ev[0] == "send_key" and str(ev[1]).lower() == "f1"
    ]
    assert f1 == [], f"F1 must not be sent during run_query, got {f1!r}"
    keys = [ev for ev in events if ev[0] == "send_key"]
    assert keys[-2][1:] == ("a", True, False, False, False), keys
    assert keys[-1][1:] == ("c", True, False, False, False), keys


@pytest.mark.parametrize(
    ("sql", "mutating", "verb"),
    [
        ("INSERT INTO t VALUES (1)", True, "INSERT"),
        ("UPDATE t SET a=1", True, "UPDATE"),
        ("REPLACE INTO t VALUES (1)", True, "REPLACE"),
        ("CREATE TABLE t (a int)", True, "CREATE"),
        ("ALTER TABLE t ADD a int", True, "ALTER"),
        ("CALL p()", True, "CALL"),
        ("WITH x AS (SELECT 1) UPDATE t SET a=1", True, "UPDATE"),
        ("SELECT 1", False, None),
        ("WITH x AS (SELECT 1) SELECT * FROM x", False, None),
        ("SHOW TABLES", False, None),
        ("EXPLAIN SELECT 1", False, None),
        ("DESCRIBE t", False, None),
        ("SELECT 1; UPDATE t SET a=1", True, "UPDATE"),
    ],
)
def test_classify_mutating(sql: str, mutating: bool, verb: str | None):
    flag, got = classify_mutating(sql)
    assert flag is mutating, (sql, flag, got)
    if mutating:
        assert got == verb, (sql, got)


def _recording_query(calls: list[tuple[str, str]]):
    def stub(database: str, sql: str, **_kwargs: object) -> QueryResult:
        calls.append((database, sql))
        return QueryResult(columns=[], rows=[])

    return stub


def test_dispatch_insert_without_yes_is_write_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    calls: list[tuple[str, str]] = []
    code = _dispatch_query_run(
        monkeypatch,
        tmp_path,
        _recording_query(calls),
        sql="INSERT INTO t VALUES (1)",
    )
    body = json.loads(capsys.readouterr().out)
    assert code == 1, body
    assert body["ok"] is False, body
    assert body["error"]["code"] == "write_refused", body["error"]
    assert body["error"]["remediation"] == (
        "Writes need --yes after the user approved this exact SQL and database."
    ), body["error"]
    assert calls == []


def test_dispatch_insert_with_yes_calls_run_query(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    calls: list[tuple[str, str]] = []
    code = _dispatch_query_run(
        monkeypatch,
        tmp_path,
        _recording_query(calls),
        sql="INSERT INTO t VALUES (1)",
        yes=True,
    )
    body = json.loads(capsys.readouterr().out)
    assert code == 0, body
    assert body["ok"] is True, body
    assert calls == [("dev", "INSERT INTO t VALUES (1)")]


def test_dispatch_delete_without_yes_stays_destructive_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    calls: list[tuple[str, str]] = []
    code = _dispatch_query_run(
        monkeypatch,
        tmp_path,
        _recording_query(calls),
        sql="DELETE FROM t",
    )
    body = json.loads(capsys.readouterr().out)
    assert code == 1, body
    assert body["ok"] is False, body
    assert body["error"]["code"] == "destructive_refused", body["error"]
    assert calls == []


def test_dispatch_maps_database_not_switched(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    def stub(_database: str, _sql: str, **_kwargs: object) -> QueryResult:
        raise DatabaseNotSwitchedError(
            "DbGate did not switch to config; "
            "window title is 'Query #26 - xianshi - DbGate'"
        )

    code = _dispatch_query_run(monkeypatch, tmp_path, stub)
    body = json.loads(capsys.readouterr().out)
    assert code == 1, body
    assert body["ok"] is False, body
    assert body["error"]["code"] == "database_not_switched", body["error"]
    assert body["error"]["remediation"] == (
        "DbGate did not switch to that database. It must be in "
        "the Cmd+D recent list ('<db> on <connection>'); open it once in "
        "DbGate, then retry."
    ), body["error"]


def test_dispatch_dry_run_insert_reports_mutating(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    capsys: pytest.CaptureFixture[str],
):
    calls: list[tuple[str, str]] = []
    code = _dispatch_query_run(
        monkeypatch,
        tmp_path,
        _recording_query(calls),
        sql="INSERT INTO t VALUES (1)",
        dry_run=True,
    )
    body = json.loads(capsys.readouterr().out)
    assert code == 0, body
    assert body["ok"] is True, body
    assert body["result"]["mutating"] is True, body["result"]
    assert body["result"]["destructive"] is False, body["result"]
    assert body["result"]["executed"] is False, body["result"]
    assert calls == []


def test_switch_database_already_on_target_sends_no_keys(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(
        monkeypatch,
        clip,
        titles=["Query #3 - xianshi - DbGate"],
    )
    query_mod.switch_database("xianshi")
    sent = [ev for ev in events if ev[0] == "send_key"]
    typed = [ev for ev in events if ev[0] == "type_text"]
    assert sent == [], (
        "a window already titled for the database must not receive "
        f"switch keys, got {sent!r}"
    )
    assert typed == [], (
        f"the database name must not be typed when already selected, got {typed!r}"
    )


def test_switch_database_focus_lost_after_cmd_d_does_not_type(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(
        monkeypatch,
        clip,
        frontmost_steps=[True, False],
        titles=["Query #3 - config - DbGate"],
    )
    with pytest.raises(DbGateNotFrontmostError) as caught:
        query_mod.switch_database("xianshi")
    assert "not the frontmost app" in str(caught.value), str(caught.value)
    typed = [ev for ev in events if ev[0] == "type_text"]
    assert typed == [], (
        f"type_text must not run after focus is lost, got {typed!r}"
    )
    keys = [ev for ev in events if ev[0] == "send_key"]
    assert keys == [("send_key", "d", True, False, False, False)], (
        f"only Cmd+D should have been sent, got {keys!r}"
    )


def test_switch_database_focus_lost_after_typing_does_not_send_enter(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(
        monkeypatch,
        clip,
        frontmost_steps=[True, True, False],
        titles=["Query #3 - config - DbGate"],
    )
    with pytest.raises(DbGateNotFrontmostError):
        query_mod.switch_database("xianshi")
    assert ("type_text", "xianshi") in events, events
    entered = [
        ev for ev in events if ev[0] == "send_key" and ev[1] == "enter"
    ]
    assert entered == [], (
        f"Enter must not be sent after focus is lost, got {entered!r}"
    )
    escaped = [
        ev for ev in events if ev[0] == "send_key" and ev[1] == "escape"
    ]
    assert escaped == [], (
        f"Escape must not be sent when DbGate is not frontmost, got {escaped!r}"
    )


def test_run_query_focus_lost_before_new_tab_sends_no_paste(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(
        monkeypatch,
        clip,
        frontmost_steps=[True, True, True, False],
    )
    with pytest.raises(DbGateNotFrontmostError):
        run_query("dev", _SQL)
    opened = [
        ev
        for ev in events
        if ev[0] == "send_key" and ev[1] == "t" and ev[2] is True
    ]
    pasted = [
        ev
        for ev in events
        if ev[0] == "send_key" and ev[1] == "v" and ev[2] is True
    ]
    assert opened == [], (
        f"Cmd+T must not be sent when focus is lost first, got {opened!r}"
    )
    assert pasted == [], (
        f"Cmd+V must not be sent when focus is lost before the new tab, "
        f"got {pasted!r}"
    )


def test_switch_database_real_switch_when_title_changes(
    monkeypatch: pytest.MonkeyPatch,
):
    clip = _FakeClipboard()
    events, _clock = _install_query_boundaries(
        monkeypatch,
        clip,
        titles=[
            "Query #3 - config - DbGate",
            "Query #4 - xianshi - DbGate",
        ],
    )
    query_mod.switch_database("xianshi")
    actions = [
        (ev[0], ev[1])
        for ev in events
        if ev[0] in ("send_key", "type_text")
    ]
    assert actions == [
        ("send_key", "d"),
        ("type_text", "xianshi"),
        ("send_key", "enter"),
    ], actions
    assert len(_title_reads(events)) == 2, _title_reads(events)
