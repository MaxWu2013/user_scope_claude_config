"""DbGate.app lifecycle control and environment diagnostics.

Implements the ``app`` surface from DBGATE.md: process detection by exact
binary path, focus with a verified frontmost outcome, and :func:`doctor`.
"""

from __future__ import annotations

import plistlib
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path

from ..utils import ax
from ..utils.ax import AccessibilityDeniedError, AppleScriptError, quote_as

__all__ = [
    "APP_NAME",
    "APP_PATH",
    "BINARY_PATH",
    "CheckResult",
    "doctor",
    "focus",
    "installed",
    "is_running",
    "version",
]

APP_NAME: str = "DbGate"
APP_PATH: Path = Path("/Applications/DbGate.app")
BINARY_PATH: Path = APP_PATH / "Contents" / "MacOS" / "DbGate"
_INFO_PLIST: Path = APP_PATH / "Contents" / "Info.plist"

_ACCESSIBILITY_REMEDIATION: str = (
    "Grant assistive access to this terminal in System Settings > Privacy & "
    "Security > Accessibility. If running under tmux: tmux daemonises and "
    "breaks the TCC responsibility chain, so the grant may only take effect "
    "after 'tmux kill-server' and a fresh tmux session."
)

_HAS_RECENT_CONNECTION_DETAIL: str = (
    "not independently verifiable without navigating the UI (Cmd+D); "
    "this check does not inspect Application Support files"
)
_HAS_RECENT_CONNECTION_REMEDIATION: str = (
    "Confirm Cmd+D (Switch to recent database) lists at least one recent "
    "database, otherwise new.query has nothing to bind to."
)


def is_running() -> bool:
    """Whether the DbGate main process is alive, matched by exact binary.

    Matching the full path keeps Electron helper processes out of the
    result.
    """
    pattern = rf"^{re.escape(str(BINARY_PATH))}($| )"
    completed = subprocess.run(
        ["pgrep", "-f", pattern], capture_output=True, text=True
    )
    return completed.returncode == 0


def installed() -> bool:
    """Whether the DbGate binary exists at the standard install location."""
    return BINARY_PATH.exists()


def version() -> str | None:
    """``CFBundleShortVersionString`` from Info.plist, or None if unreadable."""
    try:
        with _INFO_PLIST.open("rb") as handle:
            info = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException):
        return None
    value = info.get("CFBundleShortVersionString")
    return str(value) if value is not None else None


def focus() -> bool:
    """Activate DbGate and verify it became frontmost.

    Returns False if DbGate is not running. Delegates the activate + poll
    to :func:`ax.activate`.
    """
    if not is_running():
        return False
    return ax.activate()


@dataclass(frozen=True, slots=True)
class CheckResult:
    """Outcome of a single :func:`doctor` probe."""

    name: str
    ok: bool
    detail: str
    remediation: str = ""


def doctor() -> list[CheckResult]:
    """Probe every prerequisite and return one :class:`CheckResult` each.

    Order: ``dbgate_installed``, ``dbgate_running``,
    ``accessibility_granted``, ``has_recent_connection``.
    ``display_awake`` is a documented v1 gap and is not implemented.
    """
    return [
        _check_installed(),
        _check_running(),
        _check_accessibility(),
        _check_has_recent_connection(),
    ]


def _check_installed() -> CheckResult:
    if installed():
        detail = f"DbGate.app {version() or 'unknown version'} at {APP_PATH}"
        return CheckResult("dbgate_installed", True, detail)
    return CheckResult(
        "dbgate_installed",
        False,
        f"no DbGate binary at {BINARY_PATH}",
        "Install the DbGate desktop app into /Applications "
        "(https://dbgate.org).",
    )


def _check_running() -> CheckResult:
    if is_running():
        return CheckResult(
            "dbgate_running", True, f"main process alive at {BINARY_PATH}"
        )
    return CheckResult(
        "dbgate_running",
        False,
        "DbGate main process not found",
        "Launch DbGate first, e.g. 'open -a DbGate'.",
    )


def _check_accessibility() -> CheckResult:
    """Cheapest System Events probe that needs assistive access."""
    if is_running():
        target = f"application process {quote_as(APP_NAME)}"
        via = "the DbGate menu bar"
    else:
        target = "(first application process whose frontmost is true)"
        via = "the frontmost process's menu bar"
    script = (
        'tell application "System Events" to count menu bar items of '
        f"menu bar 1 of {target}"
    )
    try:
        count = ax.run_osascript([script], timeout_s=10.0).strip()
    except AccessibilityDeniedError as exc:
        return CheckResult(
            "accessibility_granted",
            False,
            f"assistive access denied: {exc}",
            _ACCESSIBILITY_REMEDIATION,
        )
    except AppleScriptError as exc:
        return CheckResult(
            "accessibility_granted",
            False,
            f"AX probe via {via} failed: {exc}",
            _ACCESSIBILITY_REMEDIATION,
        )
    return CheckResult(
        "accessibility_granted",
        True,
        f"System Events read {count} menu bar items via {via}",
    )


def _check_has_recent_connection() -> CheckResult:
    """Informational: not independently verifiable without Cmd+D."""
    return CheckResult(
        "has_recent_connection",
        True,
        _HAS_RECENT_CONNECTION_DETAIL,
        _HAS_RECENT_CONNECTION_REMEDIATION,
    )
