"""Main CLI entry point for the DbGate desktop harness.

Runnable as ``python3 -m cli_anything.dbgate``. See DBGATE.md for semantics.
Argparse only — click is not a dependency.
"""

from __future__ import annotations

import argparse
import cmd
import json
import shlex
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, NoReturn, TextIO

from .core import app, query
from .core.session import SESSION_PATH, SessionState, auto_save, load_session
from .utils import ax

_PROG: str = "cli-anything-dbgate"

_ERROR_CODES: dict[type[BaseException], str] = {
    ax.AccessibilityDeniedError: "accessibility_denied",
    ax.DbGateNotRunningError: "dbgate_not_running",
    query.DbGateNotFrontmostError: "dbgate_not_frontmost",
    query.DbGateNoWindowError: "dbgate_no_window",
    query.ResultNotCopiedError: "result_not_copied",
    query.DatabaseNotSwitchedError: "database_not_switched",
    ax.ElementNotFoundError: "element_not_found",
    ax.AXTimeoutError: "ax_timeout",
    ax.AppleScriptError: "applescript_error",
    query.DestructiveRefusedError: "destructive_refused",
    query.WriteRefusedError: "write_refused",
    query.NoDatabaseSelectedError: "no_database",
}

_DEFAULT_REMEDIATION: dict[type[BaseException], str] = {
    ax.AccessibilityDeniedError: (
        "Grant assistive access to this terminal in System Settings > Privacy & "
        "Security > Accessibility. If running under tmux, tmux daemonises and "
        "breaks the TCC chain — the grant may only take effect after "
        "'tmux kill-server' and a fresh session."
    ),
    ax.DbGateNotRunningError: "Launch DbGate first, e.g. 'open -a DbGate'.",
    query.DbGateNotFrontmostError: (
        "Bring DbGate to the foreground and retry."
    ),
    query.DbGateNoWindowError: (
        "Open a DbGate window and connect to the database (DbGate starts "
        "without one after a cold launch), then retry."
    ),
    query.ResultNotCopiedError: (
        "DbGate did not copy the result grid. Check the query tab in DbGate (the "
        "statement may have run), bring DbGate to the front and retry once. "
        "On DbGate 6.4 the result grid must have focus for the copy, which the "
        "harness cannot give it; the statement may have run."
    ),
    query.DatabaseNotSwitchedError: (
        "DbGate did not switch to that database. It must be in "
        "the Cmd+D recent list ('<db> on <connection>'); open it once in "
        "DbGate, then retry."
    ),
    query.NoDatabaseSelectedError: (
        "Pass --db NAME or run 'db switch <name>' first."
    ),
    query.DestructiveRefusedError: (
        "Re-run with --yes, or confirm the table name in a TTY."
    ),
    query.WriteRefusedError: (
        "Writes need --yes after the user approved this exact SQL and database."
    ),
}

_HANDLED_ERRORS: tuple[type[BaseException], ...] = tuple(_ERROR_CODES)

_MUTATING: frozenset[tuple[str, str]] = frozenset(
    {("db", "switch"), ("query", "run")}
)

_PARAM_KEYS: dict[tuple[str, str], tuple[str, ...]] = {
    ("db", "switch"): ("name",),
    ("query", "run"): ("sql_or_file", "db", "yes"),
}

_REPL_HELP: str = """\
Commands:
  app doctor
  session show
  db switch <name>
  query run <sql-or-@file> [--db NAME] [--yes]
  help [command...] | exit | quit
Global flags: --json   --dry-run
Destructive SQL (DELETE / TRUNCATE / DROP) needs --yes or a TTY confirm.
Any other write needs --yes.
"""


class UsageError(Exception):
    """Invalid invocation (exit code 2)."""


@dataclass(slots=True)
class GlobalOpts:
    """Flags that apply to every command."""

    as_json: bool = False
    dry_run: bool = False


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Handler payload plus a non-default process exit code."""

    payload: Any
    exit_code: int = 0


Handler = Callable[..., Any]


# ---------------------------------------------------------------------------
# JSON / human I/O
# ---------------------------------------------------------------------------


def _json_default(obj: Any) -> Any:
    """Serialize Path and datetime for json.dump."""
    if isinstance(obj, Path):
        return str(obj)
    if isinstance(obj, datetime):
        return obj.isoformat()
    raise TypeError(f"{type(obj).__name__} is not JSON serializable")


def _dump_json(payload: dict[str, Any]) -> None:
    """Write exactly one JSON object to stdout."""
    json.dump(payload, sys.stdout, ensure_ascii=False, default=_json_default)
    sys.stdout.write("\n")


def _format_checks(checks: list[dict[str, Any]]) -> str:
    """Human listing of doctor CheckResult dicts."""
    lines: list[str] = []
    for item in checks:
        flag = "ok" if item.get("ok") else "FAIL"
        lines.append(f"[{flag}] {item.get('name')}: {item.get('detail', '')}")
        rem = item.get("remediation") or ""
        if rem and not item.get("ok"):
            lines.append(f"       {rem}")
    return "\n".join(lines)


def _format_human(payload: Any) -> str:
    """Readable rendering of a successful result."""
    if payload is None:
        return ""
    if isinstance(payload, str):
        return payload
    if isinstance(payload, list) and payload and isinstance(payload[0], dict):
        if all("name" in item and "ok" in item for item in payload):
            return _format_checks(payload)
    return json.dumps(
        payload, indent=2, ensure_ascii=False, default=_json_default
    )


def _emit_success(payload: Any, as_json: bool) -> None:
    """Print a successful result (JSON envelope or human text)."""
    if as_json:
        _dump_json({"ok": True, "result": payload})
        return
    text = _format_human(payload)
    if text:
        sys.stdout.write(text + "\n")


def _error_code(exc: BaseException) -> str:
    """Map a typed harness exception to its short JSON error code."""
    for cls in type(exc).__mro__:
        if cls in _ERROR_CODES:
            return _ERROR_CODES[cls]
    return "harness_error"


def _remediation_for(exc: BaseException) -> str | None:
    """Remediation carried on the exception, or a known default."""
    carried = getattr(exc, "remediation", None)
    if isinstance(carried, str) and carried.strip():
        return carried
    for cls in type(exc).__mro__:
        text = _DEFAULT_REMEDIATION.get(cls)
        if text:
            return text
    return None


def _emit_error(
    *,
    code: str,
    message: str,
    as_json: bool,
    exit_code: int,
    remediation: str | None = None,
) -> int:
    """Render a handled failure; return the process exit code."""
    if as_json:
        error: dict[str, str] = {"code": code, "message": message}
        if remediation:
            error["remediation"] = remediation
        _dump_json({"ok": False, "error": error})
    else:
        sys.stderr.write(f"error: {code}: {message}\n")
        if remediation:
            sys.stderr.write(f"remediation: {remediation}\n")
    return exit_code


def _peek_json(argv: Sequence[str]) -> bool:
    """Whether ``--json`` appears in argv (used when parsing itself fails)."""
    return "--json" in argv


def _check_to_dict(check: app.CheckResult) -> dict[str, Any]:
    """JSON-friendly doctor row."""
    return {
        "name": check.name,
        "ok": check.ok,
        "detail": check.detail,
        "remediation": check.remediation,
    }


def _confirm_destructive(sql: str, *, yes: bool) -> None:
    """TTY / ``--yes`` gate for DELETE / TRUNCATE / DROP.

    Always echoes the full SQL on stderr first. Does not echo the
    expected table name. Newline is stripped from the typed answer;
    surrounding spaces are not.
    """
    sys.stderr.write(sql)
    if not sql.endswith("\n"):
        sys.stderr.write("\n")
    sys.stderr.flush()
    if yes:
        return
    if not sys.stdin.isatty():
        raise query.DestructiveRefusedError(
            "destructive statement refused (pass --yes, or confirm in a TTY)"
        )
    target = query.extract_destructive_target(sql)
    if target is None:
        raise query.DestructiveRefusedError(
            "could not determine a table/object name to confirm; pass --yes"
        )
    sys.stderr.write(
        "Destructive statement. Retype the table name to confirm: "
    )
    sys.stderr.flush()
    typed = sys.stdin.readline()
    if typed == "":
        raise query.DestructiveRefusedError("confirmation aborted; refused")
    if typed.endswith("\n"):
        typed = typed[:-1]
    if typed != target:
        raise query.DestructiveRefusedError(
            "confirmation did not match; refused"
        )


def _confirm_write(sql: str, *, yes: bool) -> None:
    """``--yes`` gate for writes that are not DELETE / TRUNCATE / DROP.

    Echoes the SQL on stderr, same as :func:`_confirm_destructive`.
    There is no TTY bypass: a write without ``--yes`` is refused.
    """
    sys.stderr.write(sql)
    if not sql.endswith("\n"):
        sys.stderr.write("\n")
    sys.stderr.flush()
    if yes:
        return
    raise query.WriteRefusedError(
        "write refused (pass --yes after the user approved this SQL)"
    )


# ---------------------------------------------------------------------------
# Handlers
# ---------------------------------------------------------------------------


def handle_app_doctor(_state: SessionState) -> CommandResult:
    """Every CheckResult; non-zero exit when any check fails."""
    checks = [_check_to_dict(item) for item in app.doctor()]
    failed = any(not item["ok"] for item in checks)
    return CommandResult(checks, exit_code=1 if failed else 0)


def handle_session_show(state: SessionState) -> dict[str, Any]:
    """Persisted session path plus current in-memory state."""
    return {"path": str(SESSION_PATH), "state": asdict(state)}


def handle_db_switch(
    state: SessionState, *, name: str, dry_run: bool = False
) -> dict[str, Any]:
    """Switch the active database (skipped under ``--dry-run``).

    ``switched`` is true only after the window title confirms ``name``.
    A failed switch raises and does not report success.
    """
    if not dry_run:
        query.switch_database(name)
    state.last_database = name
    return {"database": name, "switched": not dry_run}


def handle_query_run(
    state: SessionState,
    *,
    sql_or_file: str,
    db: str | None = None,
    yes: bool = False,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run SQL against the session (or ``--db``) database."""
    sql = query.resolve_sql(sql_or_file)
    is_dest, keyword = query.classify_destructive(sql)
    is_mutating, _verb = query.classify_mutating(sql)
    if dry_run and is_dest:
        return {
            "destructive": True,
            "mutating": is_mutating,
            "keyword": keyword,
            "sql": sql,
            "executed": False,
        }
    if is_dest:
        _confirm_destructive(sql, yes=yes)
    elif is_mutating and not dry_run:
        _confirm_write(sql, yes=yes)
    database = db or state.last_database
    if not database:
        raise query.NoDatabaseSelectedError(
            "no database selected; pass --db NAME or run 'db switch' first"
        )
    if db:
        state.last_database = db
    if dry_run:
        return {
            "destructive": False,
            "mutating": is_mutating,
            "keyword": keyword,
            "sql": sql,
            "database": database,
            "executed": False,
        }
    result = query.run_query(database, sql)
    return {
        "database": database,
        "columns": result.columns,
        "rows": result.rows,
        "row_count": len(result.rows),
    }


HANDLERS: dict[tuple[str, str], Handler] = {
    ("app", "doctor"): handle_app_doctor,
    ("session", "show"): handle_session_show,
    ("db", "switch"): handle_db_switch,
    ("query", "run"): handle_query_run,
}


def dispatch(
    group: str,
    command: str,
    *,
    opts: GlobalOpts,
    state: SessionState,
    params: Mapping[str, Any] | None = None,
) -> int:
    """Run one command through the shared handler table and emit its result."""
    key = (group, command)
    handler = HANDLERS.get(key)
    if handler is None:
        return _emit_error(
            code="usage_error",
            message=f"unknown command: {group} {command}",
            as_json=opts.as_json,
            exit_code=2,
        )
    kwargs = dict(params or {})
    try:
        if key in _MUTATING:
            with auto_save(state, dry_run=opts.dry_run):
                raw = handler(state, dry_run=opts.dry_run, **kwargs)
        else:
            raw = handler(state, **kwargs)
    except UsageError as exc:
        return _emit_error(
            code="usage_error",
            message=str(exc),
            as_json=opts.as_json,
            exit_code=2,
        )
    except ValueError as exc:
        return _emit_error(
            code="usage_error",
            message=str(exc),
            as_json=opts.as_json,
            exit_code=2,
        )
    except _HANDLED_ERRORS as exc:
        return _emit_error(
            code=_error_code(exc),
            message=str(exc),
            as_json=opts.as_json,
            exit_code=1,
            remediation=_remediation_for(exc),
        )
    except Exception as exc:
        return _emit_error(
            code="harness_error",
            message=str(exc),
            as_json=opts.as_json,
            exit_code=1,
        )
    exit_code = 0
    payload: Any = raw
    if isinstance(raw, CommandResult):
        payload = raw.payload
        exit_code = raw.exit_code
    _emit_success(payload, opts.as_json)
    return exit_code


# ---------------------------------------------------------------------------
# argparse frontend (also used to parse REPL lines)
# ---------------------------------------------------------------------------


class _ArgParser(argparse.ArgumentParser):
    """ArgumentParser that raises UsageError instead of exiting on errors."""

    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


def _globals_parser() -> argparse.ArgumentParser:
    """Shared ``--json`` / ``--dry-run`` parent so every command accepts them."""
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print exactly one JSON object to stdout; logs go to stderr.",
    )
    parent.add_argument(
        "--dry-run",
        dest="dry_run",
        action="store_true",
        help="Do not send keystrokes or persist session state.",
    )
    return parent


def build_parser() -> argparse.ArgumentParser:
    """Argparse tree for the DbGate harness."""
    g = _globals_parser()
    parser = _ArgParser(
        prog=_PROG,
        parents=[g],
        description="Drive the DbGate desktop app via macOS Accessibility.",
    )
    sub = parser.add_subparsers(dest="group")
    inners: dict[str, Any] = {}

    def add_group(name: str, help_text: str) -> None:
        group = sub.add_parser(name, parents=[g], help=help_text)
        inners[name] = group.add_subparsers(dest="command", required=True)

    def add_cmd(
        group_name: str, name: str, help_text: str
    ) -> argparse.ArgumentParser:
        return inners[group_name].add_parser(name, parents=[g], help=help_text)

    add_group("app", "Environment diagnostics")
    add_cmd("app", "doctor", "Check install, process, and Accessibility")

    add_group("session", "Persisted harness context")
    add_cmd("session", "show", "Print session path and state")

    add_group("db", "Recent-database switcher")
    switched = add_cmd("db", "switch", "Switch to a recent database (Cmd+D)")
    switched.add_argument("name")

    add_group("query", "SQL round-trip via the editor")
    run_q = add_cmd("query", "run", "Paste SQL, execute, copy the grid")
    run_q.add_argument("sql_or_file")
    run_q.add_argument("--db", dest="db", default=None, metavar="NAME")
    run_q.add_argument(
        "--yes",
        dest="yes",
        action="store_true",
        help="Allow a write, or skip the destructive-statement confirmation.",
    )

    sub.add_parser("repl", parents=[g], help="Interactive session (default)")
    return parser


def _params_from_namespace(args: argparse.Namespace) -> dict[str, Any]:
    """Extract handler kwargs for the parsed command."""
    group = getattr(args, "group", None)
    command = getattr(args, "command", None)
    if not group or not command:
        return {}
    wanted = _PARAM_KEYS.get((group, command), ())
    ns = vars(args)
    return {key: ns[key] for key in wanted if key in ns}


def _run_parsed(
    args: argparse.Namespace, *, opts: GlobalOpts, state: SessionState
) -> int:
    """Dispatch a parsed argparse namespace, or start the REPL."""
    opts.as_json = opts.as_json or bool(getattr(args, "as_json", False))
    opts.dry_run = opts.dry_run or bool(getattr(args, "dry_run", False))
    group = getattr(args, "group", None)
    if group is None or group == "repl":
        return run_repl(opts, state)
    command = getattr(args, "command", None)
    if not command:
        return _emit_error(
            code="usage_error",
            message=f"missing subcommand for {group}",
            as_json=opts.as_json,
            exit_code=2,
        )
    return dispatch(
        group,
        command,
        opts=opts,
        state=state,
        params=_params_from_namespace(args),
    )


def _run_argparse(argv: list[str], *, state: SessionState | None = None) -> int:
    """Parse ``argv`` with argparse and dispatch."""
    parser = build_parser()
    opts = GlobalOpts(as_json=_peek_json(argv), dry_run="--dry-run" in argv)
    try:
        args = parser.parse_args(argv)
    except UsageError as exc:
        help_hint = parser.format_usage().strip()
        return _emit_error(
            code="usage_error",
            message=f"{exc}\n{help_hint}",
            as_json=opts.as_json,
            exit_code=2,
        )
    except SystemExit as exc:
        code = exc.code
        if code is None or code == 0:
            return 0
        return int(code) if isinstance(code, int) else 2
    return _run_parsed(
        args, opts=opts, state=state if state is not None else load_session()
    )


# ---------------------------------------------------------------------------
# REPL
# ---------------------------------------------------------------------------


class DbGateRepl(cmd.Cmd):
    """Interactive loop: same commands, session kept in memory."""

    prompt = "dbgate> "
    intro = (
        "cli-anything-dbgate REPL. Type help, a command, or exit. "
        "Ctrl-D to leave."
    )

    def __init__(self, opts: GlobalOpts, state: SessionState) -> None:
        super().__init__()
        self.opts = opts
        self.state = state
        self.parser = build_parser()
        self.use_rawinput = True

    def _stream(self) -> TextIO:
        """Human text goes to stderr when ``--json`` must own stdout."""
        return sys.stderr if self.opts.as_json else sys.stdout

    def cmdloop(self, intro: str | None = None) -> None:  # noqa: D102
        self.preloop()
        banner = self.intro if intro is None else intro
        if banner:
            print(banner, file=self._stream())
        stop = False
        while not stop:
            try:
                sys.stderr.write(self.prompt)
                sys.stderr.flush()
                line = input()
            except EOFError:
                print(file=sys.stderr)
                break
            except KeyboardInterrupt:
                print("^C", file=sys.stderr)
                continue
            stop = self.onecmd(line)
            stop = self.postcmd(stop, line)
        self.postloop()

    def emptyline(self) -> bool:
        return False

    def do_help(self, arg: str) -> None:
        stream = self._stream()
        topic = arg.strip()
        if not topic:
            print(_REPL_HELP, file=stream, end="")
            return
        try:
            self.parser.parse_args(shlex.split(topic) + ["--help"])
        except SystemExit:
            return
        except UsageError as exc:
            print(str(exc), file=stream)

    def do_exit(self, _arg: str) -> bool:
        return True

    def do_quit(self, _arg: str) -> bool:
        return True

    def do_EOF(self, _arg: str) -> bool:
        return True

    def default(self, line: str) -> None:
        self._execute(line)

    def onecmd(self, line: str) -> bool:
        stripped = line.strip()
        if not stripped:
            return False
        head = stripped.split(None, 1)[0].lower()
        if head in {"help", "exit", "quit", "eof"}:
            return super().onecmd(stripped)
        if head == "repl":
            print("already in a REPL", file=self._stream())
            return False
        self._execute(stripped)
        return False

    def _execute(self, line: str) -> None:
        try:
            tokens = shlex.split(line)
        except ValueError as exc:
            _emit_error(
                code="usage_error",
                message=str(exc),
                as_json=self.opts.as_json,
                exit_code=2,
            )
            return
        try:
            args = self.parser.parse_args(tokens)
        except UsageError as exc:
            _emit_error(
                code="usage_error",
                message=str(exc),
                as_json=self.opts.as_json or _peek_json(tokens),
                exit_code=2,
            )
            return
        except SystemExit:
            return
        group = getattr(args, "group", None)
        if group is None or group == "repl":
            print("already in a REPL", file=self._stream())
            return
        command = getattr(args, "command", None)
        if not command:
            _emit_error(
                code="usage_error",
                message=f"missing subcommand for {group}",
                as_json=self.opts.as_json
                or bool(getattr(args, "as_json", False)),
                exit_code=2,
            )
            return
        line_opts = GlobalOpts(
            as_json=self.opts.as_json
            or bool(getattr(args, "as_json", False)),
            dry_run=self.opts.dry_run
            or bool(getattr(args, "dry_run", False)),
        )
        dispatch(
            group,
            command,
            opts=line_opts,
            state=self.state,
            params=_params_from_namespace(args),
        )


def run_repl(opts: GlobalOpts, state: SessionState) -> int:
    """Interactive loop; returns 0 on exit/quit/EOF."""
    DbGateRepl(opts, state).cmdloop()
    return 0


# ---------------------------------------------------------------------------
# Entry
# ---------------------------------------------------------------------------


def run(argv: Sequence[str] | None = None) -> int:
    """Parse argv and dispatch. Returns a process exit code."""
    args = list(sys.argv[1:] if argv is None else argv)
    return _run_argparse(args)


def main(argv: Sequence[str] | None = None) -> None:
    """Console-script / ``python3 -m`` entry point."""
    try:
        code = run(argv)
    except KeyboardInterrupt:
        sys.stderr.write("\n")
        code = 1
    raise SystemExit(code)


if __name__ == "__main__":
    main()
