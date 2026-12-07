"""Session persistence for the DbGate harness.

State lives at ``~/.cli-anything/dbgate/session.json`` and is auto-saved
after one-shot mutations unless ``--dry-run`` suppressed the write.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path

__all__ = [
    "SESSION_PATH",
    "SessionState",
    "auto_save",
    "load_session",
    "save_session",
]

SESSION_PATH: Path = Path.home() / ".cli-anything" / "dbgate" / "session.json"


@dataclass(slots=True)
class SessionState:
    """Persisted harness context across one-shot CLI invocations."""

    last_database: str | None = None
    updated_at: str | None = None


_KNOWN_FIELDS: frozenset[str] = frozenset(
    field.name for field in fields(SessionState)
)


def load_session() -> SessionState:
    """Load session state; never raises.

    Missing, unreadable, or corrupt JSON yields a fresh
    :class:`SessionState`. Unknown keys are ignored.
    """
    try:
        raw = json.loads(SESSION_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return SessionState()
    if not isinstance(raw, dict):
        return SessionState()
    values = {key: raw[key] for key in _KNOWN_FIELDS if key in raw}
    try:
        return SessionState(**values)
    except TypeError:
        return SessionState()


def save_session(state: SessionState) -> None:
    """Write ``state`` to :data:`SESSION_PATH`, creating parent directories."""
    state.updated_at = datetime.now(timezone.utc).isoformat()
    SESSION_PATH.parent.mkdir(parents=True, exist_ok=True)
    SESSION_PATH.write_text(
        json.dumps(asdict(state), indent=2) + "\n",
        encoding="utf-8",
    )


@contextmanager
def auto_save(
    state: SessionState, dry_run: bool = False
) -> Iterator[SessionState]:
    """Yield ``state``; save on clean exit unless ``dry_run``.

    An exception in the ``with`` block skips the save.
    """
    try:
        yield state
    except BaseException:
        raise
    else:
        if not dry_run:
            save_session(state)
