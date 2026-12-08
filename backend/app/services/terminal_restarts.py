"""Terminal watchdog state in ``DATA_DIR/terminal_watchdog.json`` (2026-12-08).

The worker's watchdog (`app.worker.terminal_watchdog`) keeps per account:

- ``relaunches``: times of relaunches that stopped a process (the 3-per-rolling-hour
  budget; survives a worker restart);
- ``last_relaunch``: the latest action (``dead`` reset, ``unresponsive`` / ``empty_history``
  relaunch);
- ``last_event``: the latest event of any kind (also ``skipped_not_ours`` / ``limit_reached``).

``quarantined_at`` (top level): when a corrupt file was moved to ``*.bad``; for an hour after
it no account is relaunched (the budget is unknown: fail closed). Times are aware UTC, ISO
8601 with ``Z``.

Only the worker's sync thread writes this file (under the MT5 lock); the API only reads it.
`read_state` raises `StateUnreadableError` (I/O, e.g. a replace in progress: retry next cycle,
never rewrite) or `StateCorruptError` (bad JSON or shape: the caller quarantines). A bad single
timestamp or event is dropped alone (logged).
"""

from __future__ import annotations

import enum
import json
import logging
import os
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from app.services.open_positions_snapshot import write_json_atomic

logger = logging.getLogger(__name__)

RESTARTS_FILE = "terminal_watchdog.json"
# The status bar shows the latest real relaunch this long, then the latest event.
SHOW_RELAUNCH_FOR = timedelta(minutes=30)


class RestartReason(enum.StrEnum):
    DEAD = "dead"  # no terminal process at the path after a failed attempt (reset only)
    UNRESPONSIVE = "unresponsive"  # timeout: hung call or IPC timeout (-10005)
    EMPTY_HISTORY = "empty_history"  # terminal_loading / not_ready > 3 cycles, DB has trades
    SKIPPED_NOT_OURS = "skipped_not_ours"  # the running terminal was not started by the app
    LIMIT_REACHED = "limit_reached"  # budget used up (or unknown: corrupt / unreadable state)
    STOP_FAILED = "stop_failed"  # a relaunch was due, but the process did not stop


@dataclass(frozen=True)
class RestartEvent:
    at: datetime  # aware UTC
    reason: RestartReason
    terminal_path: str
    detail: str


@dataclass(frozen=True)
class AccountRestarts:
    relaunches: tuple[datetime, ...] = ()  # aware UTC, oldest first; stopped a process
    last_relaunch: RestartEvent | None = None
    last_event: RestartEvent | None = None


@dataclass(frozen=True)
class WatchdogState:
    accounts: dict[int, AccountRestarts] = field(default_factory=dict)
    quarantined_at: datetime | None = None


class StateUnreadableError(Exception):
    """The file exists but could not be read now (I/O)."""


class StateCorruptError(Exception):
    """The file is not valid JSON of the expected shape."""


def restarts_path(data_dir: Path) -> Path:
    return data_dir / RESTARTS_FILE


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _time(raw: object) -> datetime:
    if not isinstance(raw, str):
        raise ValueError(f"not a time: {raw!r}")
    at = datetime.fromisoformat(raw)
    if at.tzinfo is None:
        raise ValueError(f"time without a zone: {raw!r}")
    return at.astimezone(UTC)


def _event(raw: object) -> RestartEvent | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError("event is not an object")
    return RestartEvent(
        at=_time(raw.get("at")),
        reason=RestartReason(str(raw.get("reason"))),
        terminal_path=str(raw.get("terminal_path", "")),
        detail=str(raw.get("detail", "")),
    )


def _times(key: str, raw: object) -> tuple[datetime, ...]:
    if not isinstance(raw, list):
        raise StateCorruptError(f"account {key}: relaunches is not a list")
    found: list[datetime] = []
    for item in raw:
        try:
            found.append(_time(item))
        except ValueError as exc:
            logger.warning("Terminal watchdog state of account %s: dropped %s", key, exc)
    return tuple(sorted(found))


def _optional_event(key: str, name: str, raw: object) -> RestartEvent | None:
    try:
        return _event(raw)
    except (TypeError, ValueError) as exc:
        logger.warning("Terminal watchdog state of account %s: %s dropped: %s", key, name, exc)
        return None


def _account(key: str, raw: object) -> AccountRestarts:
    if not isinstance(raw, dict):
        raise StateCorruptError(f"account {key}: entry is not an object")
    return AccountRestarts(
        _times(key, raw.get("relaunches", [])),
        _optional_event(key, "last_relaunch", raw.get("last_relaunch")),
        _optional_event(key, "last_event", raw.get("last_event")),
    )


def read_state(data_dir: Path) -> WatchdogState:
    """The whole state; a missing file is empty. Raises StateUnreadableError / StateCorruptError."""
    path = restarts_path(data_dir)
    try:
        text = _read_text(path)
    except FileNotFoundError:
        return WatchdogState()
    except OSError as exc:
        raise StateUnreadableError(f"{path.name}: {exc}") from exc
    except ValueError as exc:  # UnicodeDecodeError: not UTF-8 text
        raise StateCorruptError(f"{path.name}: {exc}") from exc
    try:
        raw = json.loads(text)
        accounts = raw["accounts"]
        if not isinstance(accounts, dict):
            raise TypeError("accounts is not an object")
        quarantined = raw.get("quarantined_at")
        return WatchdogState(
            {int(key): _account(key, value) for key, value in accounts.items()},
            None if quarantined is None else _time(quarantined),
        )
    except StateCorruptError as exc:
        raise StateCorruptError(f"{path.name}: {exc}") from exc
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        raise StateCorruptError(f"{path.name}: {exc}") from exc


def load_state(data_dir: Path) -> dict[int, AccountRestarts]:
    """Lenient reader (API, tests): any read problem gives {} (logged at DEBUG)."""
    try:
        return read_state(data_dir).accounts
    except (StateUnreadableError, StateCorruptError) as exc:
        logger.debug("Terminal watchdog state not read: %s", exc)
        return {}


def latest_events(data_dir: Path) -> dict[int, RestartEvent]:
    return {
        aid: s.last_event for aid, s in load_state(data_dir).items() if s.last_event is not None
    }


def shown_event(state: AccountRestarts, now: datetime) -> RestartEvent | None:
    """What the status bar shows: the latest real relaunch while it is at most
    SHOW_RELAUNCH_FOR old, else the latest event of any kind."""
    relaunch = state.last_relaunch
    if relaunch is not None and now - relaunch.at <= SHOW_RELAUNCH_FOR:
        return relaunch
    return state.last_event or relaunch


def quarantine(data_dir: Path) -> Path:
    """Copy a corrupt state file to ``*.bad`` (temp file + replace, an older copy is replaced)
    before `start_fresh` replaces it: the corrupt file stays in place until a fresh one is
    written, so a failed write can never leave "no file" (= a reopened budget) behind."""
    path = restarts_path(data_dir)
    bad = path.with_name(path.name + ".bad")
    tmp = bad.with_name(f"{bad.name}.{os.getpid()}.tmp")
    try:
        tmp.write_bytes(path.read_bytes())
        os.replace(tmp, bad)
    finally:
        tmp.unlink(missing_ok=True)
    return bad


def _dump_event(event: RestartEvent | None) -> dict[str, str] | None:
    if event is None:
        return None
    return {
        "at": _iso(event.at),
        "reason": event.reason.value,
        "terminal_path": event.terminal_path,
        "detail": event.detail,
    }


def _dump(state: AccountRestarts) -> dict[str, Any]:
    return {
        "relaunches": [_iso(t) for t in state.relaunches],
        "last_relaunch": _dump_event(state.last_relaunch),
        "last_event": _dump_event(state.last_event),
    }


def save_account(data_dir: Path, account_id: int, state: AccountRestarts) -> None:
    """Replace one account's entry (others kept), atomically. Raises OSError, StateUnreadableError
    and StateCorruptError (never rewrites a file it could not read)."""
    current = read_state(data_dir)
    accounts = {str(aid): _dump(s) for aid, s in current.accounts.items()}
    accounts[str(account_id)] = _dump(state)
    data: dict[str, Any] = {"accounts": accounts}
    if current.quarantined_at is not None:
        data["quarantined_at"] = _iso(current.quarantined_at)
    write_json_atomic(restarts_path(data_dir), data)


def start_fresh(data_dir: Path, quarantined_at: datetime) -> None:
    """After a quarantine: an empty state that remembers when (fail closed for an hour)."""
    write_json_atomic(
        restarts_path(data_dir), {"accounts": {}, "quarantined_at": _iso(quarantined_at)}
    )
