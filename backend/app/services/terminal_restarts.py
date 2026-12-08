"""Terminal watchdog state in ``DATA_DIR/terminal_watchdog.json`` (2026-12-08).

The worker's watchdog (`app.worker.terminal_watchdog`) writes, per account, the relaunch
times of the last hour (rolling rate limit, survives a worker restart) and its latest event;
``GET /api/sync/status`` reads the latest event so the status bar can say «Термінал
перезапущено». Times are aware UTC, stored as ISO 8601 with ``Z``::

    {"accounts": {"5": {"relaunches": ["2026-12-07T10:00:00Z"],
                        "last": {"at": "2026-12-07T10:00:00Z", "reason": "unresponsive",
                                 "terminal_path": "D:\\\\MT5 Terminals\\\\…\\\\terminal64.exe",
                                 "detail": "unresponsive: timeout"}}}}

A missing or broken file reads as empty (logged); writes are atomic and raise OSError.
"""

from __future__ import annotations

import enum
import json
import logging
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from app.services.open_positions_snapshot import write_json_atomic

logger = logging.getLogger(__name__)

RESTARTS_FILE = "terminal_watchdog.json"
_lock = threading.Lock()


class RestartReason(enum.StrEnum):
    DEAD = "dead"  # no terminal process at the path after a failed attempt
    UNRESPONSIVE = "unresponsive"  # timeout: hung call or IPC timeout (-10005)
    EMPTY_HISTORY = "empty_history"  # terminal_loading / not_ready > 3 cycles, DB has trades
    SKIPPED_NOT_OURS = "skipped_not_ours"  # the running terminal was not started by the app
    LIMIT_REACHED = "limit_reached"  # 3 relaunches in the last hour already


@dataclass(frozen=True)
class RestartEvent:
    at: datetime  # aware UTC
    reason: RestartReason
    terminal_path: str
    detail: str


@dataclass(frozen=True)
class AccountRestarts:
    relaunches: tuple[datetime, ...] = ()  # aware UTC, oldest first
    last: RestartEvent | None = None


def restarts_path(data_dir: Path) -> Path:
    return data_dir / RESTARTS_FILE


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _time(raw: object) -> datetime:
    at = datetime.fromisoformat(str(raw))
    if at.tzinfo is None:
        raise ValueError(f"time without a zone: {raw!r}")
    return at.astimezone(UTC)


def _event(raw: object) -> RestartEvent | None:
    if not isinstance(raw, dict):
        return None
    return RestartEvent(
        at=_time(raw["at"]),
        reason=RestartReason(raw["reason"]),
        terminal_path=str(raw.get("terminal_path", "")),
        detail=str(raw.get("detail", "")),
    )


def _account(raw: object) -> AccountRestarts:
    if not isinstance(raw, dict):
        raise ValueError("account entry is not an object")
    times = raw.get("relaunches", [])
    relaunches = tuple(sorted(_time(t) for t in (times if isinstance(times, list) else [])))
    return AccountRestarts(relaunches, _event(raw.get("last")))


def _read_raw(data_dir: Path) -> dict[str, Any]:
    path = restarts_path(data_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        logger.warning("%s unreadable, treated as empty: %s", path.name, exc)
        return {}
    accounts = raw.get("accounts") if isinstance(raw, dict) else None
    return accounts if isinstance(accounts, dict) else {}


def load_state(data_dir: Path) -> dict[int, AccountRestarts]:
    """Every account's state; a broken entry is skipped (logged)."""
    found: dict[int, AccountRestarts] = {}
    for key, raw in _read_raw(data_dir).items():
        try:
            found[int(key)] = _account(raw)
        except (KeyError, TypeError, ValueError) as exc:
            logger.warning("Terminal watchdog state of account %s ignored: %s", key, exc)
    return found


def latest_events(data_dir: Path) -> dict[int, RestartEvent]:
    return {aid: s.last for aid, s in load_state(data_dir).items() if s.last is not None}


def _dump(state: AccountRestarts) -> dict[str, Any]:
    last = state.last
    return {
        "relaunches": [_iso(t) for t in state.relaunches],
        "last": None
        if last is None
        else {
            "at": _iso(last.at),
            "reason": last.reason.value,
            "terminal_path": last.terminal_path,
            "detail": last.detail,
        },
    }


def save_account(data_dir: Path, account_id: int, state: AccountRestarts) -> None:
    """Replace one account's entry (others kept), atomically. Raises OSError."""
    with _lock:
        accounts = _read_raw(data_dir)
        accounts[str(account_id)] = _dump(state)
        write_json_atomic(restarts_path(data_dir), {"accounts": accounts})
