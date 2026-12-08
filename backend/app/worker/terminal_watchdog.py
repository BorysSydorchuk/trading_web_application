"""Terminal watchdog (2026-12-08): relaunch an account's MT5 terminal that is dead, hung or
never loads its history, after that account's sync attempt.

Owner case 2026-12-07 (account 5): hung calls, then an IPC timeout (-10005) on initialize,
then terminal_loading / terminal_not_ready until the next morning; nothing recovered it.

Triggers (only after a failed attempt):

- ``dead``: no process runs at the account's terminal path after a timeout,
  terminal_start_failed or mt5_error. Nothing is stopped; the MT5 connection state is reset
  and the next connect starts the terminal hidden (``initialize`` + ``mark_started``).
- ``unresponsive``: the attempt timed out (hung call or IPC timeout -10005).
- ``empty_history``: terminal_loading / terminal_not_ready for MORE than 3 attempts in a row
  (counted since the last relaunch) and the DB already has trades for the account.

Relaunch = stop the terminal process(es) at that exact path, reset the connection state of
the source (so the hung-call guard does not block the next connect), and let the next sync
start it hidden through the existing path. SAFETY: only terminals the app started
(``mt5_terminals.json``, PID + creation time) are ever stopped; a terminal the owner opened is
never touched (``skipped_not_ours``). At most 3 relaunches per account in a rolling hour,
persisted in ``DATA_DIR/terminal_watchdog.json``; beyond that ``limit_reached`` (logged once).
Every relaunch or skip is logged at WARNING with account id, terminal path and reason.
The watchdog never raises into the sync loop.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol, runtime_checkable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Account, SyncLog, Trade
from app.mt5.errors import Mt5Error, Mt5ErrorCode
from app.mt5.source import resolve_terminal
from app.services.terminal_restarts import (
    AccountRestarts,
    RestartEvent,
    RestartReason,
    load_state,
    save_account,
)
from app.system.terminals import load_owned
from app.system.win32 import ProcessControl, ProcessId

logger = logging.getLogger(__name__)

RELAUNCH_LIMIT = 3
RELAUNCH_WINDOW = timedelta(hours=1)
# Relaunch when the terminal was not ready in MORE than this many attempts in a row.
EMPTY_HISTORY_CYCLES = 3
STOP_WAIT_S = 5.0
STOP_POLL_S = 0.25

_DEAD_CODES = frozenset(
    {
        Mt5ErrorCode.TIMEOUT.value,
        Mt5ErrorCode.TERMINAL_START_FAILED.value,
        Mt5ErrorCode.MT5_ERROR.value,
    }
)
_NOT_READY_CODES = frozenset(
    {Mt5ErrorCode.TERMINAL_LOADING.value, Mt5ErrorCode.TERMINAL_NOT_READY.value}
)


class Watchdog(Protocol):
    """What the sync loop calls after each account's attempt."""

    def after_sync(
        self, session: Session, account: Account, log: SyncLog, source: object, at: datetime
    ) -> None: ...


@runtime_checkable
class WatchedSource(Protocol):
    """`RealMt5Source`: its connection state can be reset, and it knows which terminal hangs."""

    def reset_connection(self, join_timeout_s: float = ...) -> None: ...

    def hung_terminal(self) -> Path | None: ...


@dataclass(frozen=True)
class _Trigger:
    reason: RestartReason
    detail: str  # for the log: "unresponsive: timeout", "empty history 4 cycles", ...


class TerminalWatchdog:
    """``procs`` None (not Windows): nothing can be checked or stopped, so nothing happens."""

    def __init__(
        self,
        data_dir: Path,
        procs: ProcessControl | None,
        *,
        stop_wait_s: float = STOP_WAIT_S,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._data_dir = data_dir
        self._procs = procs
        self._stop_wait_s = stop_wait_s
        self._sleep = sleep

    def after_sync(
        self, session: Session, account: Account, log: SyncLog, source: object, at: datetime
    ) -> None:
        """Check one finished attempt; never raises."""
        if self._procs is None or log.ok is not False:
            return
        try:
            self._check(self._procs, session, account, log, source, at)
        except Exception:
            logger.exception(
                "Terminal watchdog failed for account %s; the sync continues", account.id
            )

    # -- decision -------------------------------------------------------------------------

    def _check(
        self,
        procs: ProcessControl,
        session: Session,
        account: Account,
        log: SyncLog,
        source: object,
        at: datetime,
    ) -> None:
        exe = _terminal_exe(account)
        if exe is None:
            return
        running = procs.processes_of(exe)
        state = load_state(self._data_dir).get(account.id, AccountRestarts())
        if _hangs_elsewhere(source, exe, log):
            logger.debug(
                "Account %s: timeout caused by another terminal's hung call; not judged",
                account.id,
            )
            return
        trigger = self._trigger(session, account, log, running, state)
        if trigger is None:
            return
        path = str(exe)
        if running and not running <= self._owned():
            event = RestartEvent(at, RestartReason.SKIPPED_NOT_OURS, path, trigger.detail)
            self._note(
                account.id,
                state,
                event,
                "Account %s: MT5 terminal %s %s; terminal not started by the app; not restarted",
                account.id,
                path,
                trigger.detail,
            )
            return
        recent = tuple(t for t in state.relaunches if at - t < RELAUNCH_WINDOW)
        if len(recent) >= RELAUNCH_LIMIT:
            event = RestartEvent(at, RestartReason.LIMIT_REACHED, path, trigger.detail)
            self._note(
                account.id,
                state,
                event,
                "Account %s: MT5 terminal %s %s; not relaunched: limit of %s per hour reached",
                account.id,
                path,
                trigger.detail,
                RELAUNCH_LIMIT,
            )
            return
        event = RestartEvent(at, trigger.reason, path, trigger.detail)
        # Saved first: a relaunch always counts towards the limit, even if stopping fails.
        save_account(self._data_dir, account.id, AccountRestarts((*recent, at), event))
        self._relaunch(procs, account.id, running, source, event)

    def _trigger(
        self,
        session: Session,
        account: Account,
        log: SyncLog,
        running: set[ProcessId],
        state: AccountRestarts,
    ) -> _Trigger | None:
        code = log.error_code or ""
        if not running and code in _DEAD_CODES:
            return _Trigger(RestartReason.DEAD, f"dead (no process after {code})")
        if code == Mt5ErrorCode.TIMEOUT.value:
            return _Trigger(RestartReason.UNRESPONSIVE, f"unresponsive: {code}")
        if code in _NOT_READY_CODES:
            since = state.relaunches[-1] if state.relaunches else None
            cycles = _not_ready_streak(session, account.id, since)
            if cycles > EMPTY_HISTORY_CYCLES and _has_trades(session, account.id):
                return _Trigger(RestartReason.EMPTY_HISTORY, f"empty history {cycles} cycles")
        return None

    def _owned(self) -> set[ProcessId]:
        return {t.process for t in load_owned(self._data_dir)}

    # -- actions --------------------------------------------------------------------------

    def _relaunch(
        self,
        procs: ProcessControl,
        account_id: int,
        running: set[ProcessId],
        source: object,
        event: RestartEvent,
    ) -> None:
        stopped = [self._stop(procs, proc) for proc in sorted(running, key=lambda p: p.pid)]
        if isinstance(source, WatchedSource):
            source.reset_connection()
        logger.warning(
            "Account %s: MT5 terminal %s relaunched (%s); the next sync starts it hidden",
            account_id,
            event.terminal_path,
            event.detail,
        )
        if not all(stopped):
            logger.warning(
                "Account %s: MT5 terminal %s did not stop (pids %s)",
                account_id,
                event.terminal_path,
                [p.pid for p in sorted(running, key=lambda p: p.pid)],
            )

    def _stop(self, procs: ProcessControl, proc: ProcessId) -> bool:
        if not procs.terminate(proc):
            return not procs.alive(proc)
        waited = 0.0
        while procs.alive(proc) and waited < self._stop_wait_s:
            self._sleep(STOP_POLL_S)
            waited += STOP_POLL_S
        return not procs.alive(proc)

    def _note(
        self, account_id: int, state: AccountRestarts, event: RestartEvent, msg: str, *args: object
    ) -> None:
        """A skip / limit event: WARNING and stored once per reason and hour, DEBUG after."""
        last = state.last
        same = last is not None and last.reason is event.reason
        if same and last is not None and event.at - last.at < RELAUNCH_WINDOW:
            logger.debug(msg, *args)
            return
        logger.warning(msg, *args)
        save_account(self._data_dir, account_id, AccountRestarts(state.relaunches, event))


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a).casefold() == str(b).casefold()


def _hangs_elsewhere(source: object, exe: Path, log: SyncLog) -> bool:
    """A timeout while another terminal's call still hangs in the shared source: the hung-call
    guard refused this account's connect, its own terminal may be fine."""
    if log.error_code != Mt5ErrorCode.TIMEOUT.value or not isinstance(source, WatchedSource):
        return False
    hung = source.hung_terminal()
    return hung is not None and not _same_path(hung, exe)


def _terminal_exe(account: Account) -> Path | None:
    if not (account.terminal_path or "").strip():
        return None
    try:
        return resolve_terminal(account.terminal_path or "")
    except Mt5Error as exc:
        logger.debug("Account %s: watchdog skips the terminal: %s", account.id, exc.message)
        return None


def _not_ready_streak(session: Session, account_id: int, since: datetime | None) -> int:
    """Latest attempts in a row (newest first) that found the terminal not ready, counted
    only after ``since`` (the last relaunch), up to EMPTY_HISTORY_CYCLES + 1."""
    query = select(SyncLog.error_code).where(SyncLog.account_id == account_id)
    if since is not None:
        query = query.where(SyncLog.started_at > since)
    codes = session.scalars(
        query.order_by(SyncLog.started_at.desc(), SyncLog.id.desc()).limit(EMPTY_HISTORY_CYCLES + 1)
    ).all()
    count = 0
    for code in codes:
        if code not in _NOT_READY_CODES:
            break
        count += 1
    return count


def _has_trades(session: Session, account_id: int) -> bool:
    found = session.scalar(select(Trade.id).where(Trade.account_id == account_id).limit(1))
    return found is not None
