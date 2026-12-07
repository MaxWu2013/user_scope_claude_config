"""Single chokepoint for driving macOS Accessibility via ``osascript``.

Every AppleScript interaction in the harness funnels through
:func:`run_osascript` so that failure classification, string quoting, and
timeout policy live in exactly one place.

Ground rules (same as the Figma harness, see DBGATE.md / FIGMA.md):

* Strings are embedded with :func:`quote_as`.
* ``line`` is a reserved AppleScript word; using it as a variable fails
  with ``Access not allowed. (-10003)``. No script emitted here may use
  it.
* Waiting is a bounded ``repeat N times`` loop with an in-loop ``delay``
  (:func:`wait_until`), never a fixed one-shot sleep.
* Keystrokes go to the **frontmost** app via System Events — never nested
  inside ``tell process "DbGate"``.
"""

from __future__ import annotations

import math
import subprocess
import time

__all__ = [
    "APP_PATH",
    "AXTimeoutError",
    "AccessibilityDeniedError",
    "AppleScriptError",
    "DEFAULT_TIMEOUT_S",
    "DbGateNotRunningError",
    "ElementNotFoundError",
    "PROCESS_NAME",
    "activate",
    "is_frontmost",
    "quote_as",
    "run_osascript",
    "send_key",
    "type_text",
    "wait_until",
]

DEFAULT_TIMEOUT_S: float = 30.0
PROCESS_NAME: str = "DbGate"
APP_PATH: str = "/Applications/DbGate.app"

_FRONTMOST_QUERY: str = (
    'tell application "System Events" to get name of '
    "first application process whose frontmost is true"
)

# Named keys that must work for the query round-trip (DBGATE.md).
_NAMED_KEY_CODES: dict[str, int] = {
    "f1": 122,
    "enter": 36,
    "return": 36,
    "delete": 51,
    "escape": 53,
}


class AppleScriptError(Exception):
    """An ``osascript`` invocation failed; the message carries its stderr."""


class AccessibilityDeniedError(AppleScriptError):
    """Assistive access is not granted to the controlling process (-1719)."""


class DbGateNotRunningError(AppleScriptError):
    """System Events cannot see a DbGate process (-600 / -1728)."""


class ElementNotFoundError(AppleScriptError):
    """The requested AX element does not exist right now.

    This is NOT a permissions problem.
    """


class AXTimeoutError(AppleScriptError):
    """The ``osascript`` subprocess exceeded its wall-clock budget."""


def _classify_failure(stderr: str, returncode: int) -> AppleScriptError:
    """Map a failed osascript run to the most specific typed exception."""
    message = stderr.strip() or f"osascript exited with code {returncode}"
    # macOS error prose uses curly apostrophes ("Can't get ..."); normalise.
    normalized = message.lower().replace("\u2019", "'")
    if "not allowed assistive access" in normalized:
        return AccessibilityDeniedError(message)
    if (
        "(-600)" in message
        or "isn't running" in normalized
        or ("(-1728)" in message and 'process "dbgate"' in normalized)
    ):
        return DbGateNotRunningError(message)
    if (
        "invalid index" in normalized
        or "doesn't understand" in normalized
        or (
            ("can't get" in normalized or "can t get" in normalized)
            and " of " in normalized
        )
    ):
        return ElementNotFoundError(message)
    return AppleScriptError(message)


def run_osascript(
    script_lines: list[str], timeout_s: float = DEFAULT_TIMEOUT_S
) -> str:
    """Run ``osascript -e L1 -e L2 ...`` and return stdout sans trailing newline.

    Raises :class:`AccessibilityDeniedError` when assistive access is
    missing, :class:`DbGateNotRunningError` when the DbGate process cannot
    be resolved, :class:`AXTimeoutError` when the subprocess times out,
    and :class:`AppleScriptError` for any other non-zero exit.
    """
    if not script_lines:
        raise ValueError("script_lines must contain at least one statement")
    command: list[str] = ["osascript"]
    for statement in script_lines:
        command += ["-e", statement]
    try:
        completed = subprocess.run(
            command, capture_output=True, text=True, timeout=timeout_s
        )
    except subprocess.TimeoutExpired as exc:
        raise AXTimeoutError(
            f"osascript timed out after {timeout_s:g}s"
        ) from exc
    if completed.returncode != 0:
        raise _classify_failure(completed.stderr, completed.returncode)
    return completed.stdout.rstrip("\n")


def quote_as(s: str) -> str:
    """Return ``s`` as a double-quoted AppleScript string literal.

    Backslashes and double quotes are escaped; everything else passes
    through verbatim. Never interpolate untrusted input except via this.
    """
    escaped = s.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def wait_until(
    condition_expr: str, timeout_s: float, poll_s: float = 0.5
) -> bool:
    """Poll an AppleScript boolean expression until it becomes true.

    ``condition_expr`` is evaluated inside a ``tell application "System
    Events"`` block. An error raised by the expression counts as "not
    true yet" for that iteration. Returns whether the condition became
    true within ``timeout_s``.
    """
    if poll_s <= 0:
        raise ValueError("poll_s must be positive")
    iterations = max(1, math.ceil(timeout_s / poll_s))
    script_lines = [
        "set satisfied to false",
        'tell application "System Events"',
        f"repeat {iterations} times",
        "try",
        f"if ({condition_expr}) then",
        "set satisfied to true",
        "exit repeat",
        "end if",
        "end try",
        f"delay {poll_s:g}",
        "end repeat",
        "end tell",
        "return satisfied",
    ]
    # Condition evaluation adds wall time beyond the delays; give the
    # subprocess enough slack that the AppleScript loop bounds the wait.
    return run_osascript(script_lines, timeout_s=timeout_s * 1.5 + 10.0) == (
        "true"
    )


def is_frontmost() -> bool:
    """Whether DbGate is the frontmost process (System Events, not nested)."""
    return run_osascript([_FRONTMOST_QUERY]).strip() == PROCESS_NAME


def activate(timeout_s: float = 5.0, poll_s: float = 0.25) -> bool:
    """Activate DbGate and poll until it is frontmost.

    Uses ``tell application "DbGate" to activate``, then the same
    frontmost query as the Figma harness — issued at the System Events
    level, never nested inside ``tell process "DbGate"``.
    """
    run_osascript(
        [f"tell application {quote_as(PROCESS_NAME)} to activate"]
    )
    deadline = time.monotonic() + timeout_s
    while True:
        if run_osascript([_FRONTMOST_QUERY]).strip() == PROCESS_NAME:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_s)


def _using_clause(
    *, command: bool, shift: bool, option: bool, control: bool
) -> str:
    """AppleScript ``using …`` suffix for modifier keys."""
    mods: list[str] = []
    if command:
        mods.append("command down")
    if shift:
        mods.append("shift down")
    if option:
        mods.append("option down")
    if control:
        mods.append("control down")
    if not mods:
        return ""
    if len(mods) == 1:
        return f" using {mods[0]}"
    inner = ", ".join(mods)
    return f" using {{{inner}}}"


def send_key(
    key: str,
    *,
    command: bool = False,
    shift: bool = False,
    option: bool = False,
    control: bool = False,
) -> None:
    """Send one keystroke/combo to the frontmost app via System Events.

    Single characters use ``keystroke`` + :func:`quote_as`. Named keys use
    key codes: F1=122, enter/return=36, delete=51, escape=53.
    """
    using = _using_clause(
        command=command, shift=shift, option=option, control=control
    )
    named = _NAMED_KEY_CODES.get(key.lower())
    if named is not None:
        statement = f"key code {named}{using}"
    elif len(key) == 1:
        statement = f"keystroke {quote_as(key)}{using}"
    else:
        raise ValueError(f"unknown key {key!r}")
    run_osascript(
        ['tell application "System Events"', statement, "end tell"]
    )


def type_text(text: str) -> None:
    """Type a short literal into the already-open palette / switcher.

    Uses :func:`quote_as` only. Rejects empty string and newlines — SQL
    must never go through this (use the clipboard + Cmd+V instead).
    """
    if text == "":
        raise ValueError("type_text rejects an empty string")
    if "\n" in text or "\r" in text:
        raise ValueError(
            "type_text rejects newlines; put SQL on the clipboard"
        )
    run_osascript(
        [
            'tell application "System Events"',
            f"keystroke {quote_as(text)}",
            "end tell",
        ]
    )
