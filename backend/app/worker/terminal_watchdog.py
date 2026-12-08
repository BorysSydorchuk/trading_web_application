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

A timeout while a call of ANOTHER (or an unknown) terminal hangs in the shared source is not
held against the account: the source-wide hung-call guard refused its connect.

Relaunch = stop the terminal process(es) at that exact path, reset the connection state of
the source (so the hung-call guard does not block the next connect), and let the next sync
start it hidden through the existing path. SAFETY: only terminals the app started
(``mt5_terminals.json``, PID + creation time) are ever stopped; a terminal the owner opened is
never touched (``skipped_not_ours``). At most 3 relaunches that stopped a process per account
in a rolling hour (``DATA_DIR/terminal_watchdog.json``); beyond that ``limit_reached``. An
unreadable state file blocks relaunches for that cycle; a corrupt one is quarantined and
blocks them for an hour (fail closed, ERROR). Skip / limit / dead events are logged at
WARNING once per reason and hour. The watchdog never raises into the sync loop.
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
from app.mt5.real import HungCall
from app.mt5.source import resolve_terminal
from app.services.terminal_restarts import (
    AccountRestarts,
    RestartEvent,
    RestartReason,
    StateCorruptError,
    StateUnreadableError,
    WatchdogState,
    quarantine,
    read_state,
    save_account,
    start_fresh,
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
# A dead reset already blocked by a call that never returned: repeats wait only briefly.
DEAD_REPEAT_JOIN_S = 0.5
# A foreign / unknown hung call refusing this account's connect in MORE cycles than this in a
# row: one WARNING that the worker needs a restart (never reset automatically).
ELSEWHERE_WARN_AFTER = 5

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
    """`RealMt5Source`: its connection state can be reset, and it knows which call hangs."""

    def reset_connection(self, join_timeout_s: float = ..., abandon: bool = ...) -> bool: ...

    def hung_call(self) -> HungCall | None: ...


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
        # Fail closed even when the state file cannot be written: stop attempts and the
        # quarantine deadline are also kept in memory; the limit uses file + memory.
        self._attempts: dict[int, list[datetime]] = {}
        self._quarantine_until: datetime | None = None
        self._stop_failed: dict[int, datetime] = {}  # last failed stop per account
        self._dead_blocked: dict[int, datetime] = {}  # last dead reset refused per account
        self._elsewhere: dict[int, tuple[HungCall, int]] = {}  # foreign hang streak per account

    def after_sync(
        self, session: Session, account: Account, log: SyncLog, source: object, at: datetime
    ) -> None:
        """Check one finished attempt; never raises."""
        if self._procs is None or log.ok is not False:
            return
        account_id = account.id
        try:
            self._check(self._procs, session, account, log, source, at)
        except Exception:
            logger.exception(
                "Terminal watchdog failed for account %s; the sync continues", account_id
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
        account_id = account.id
        exe = _terminal_exe(account)
        if exe is None:
            return
        hung = _hung_elsewhere(source, exe, log)
        if hung is not None:
            self._note_elsewhere(account_id, hung)
            return
        self._elsewhere.pop(account_id, None)
        running = procs.processes_of(exe)
        loaded = self._load(at)
        state = loaded.accounts.get(account_id, AccountRestarts()) if loaded else AccountRestarts()
        trigger = self._trigger(session, account_id, log, running, state)
        if trigger is None:
            return
        path = str(exe)
        blocked = self._blocked(account_id, loaded, running, state, trigger, at)
        if blocked is not None:
            reason, why = blocked
            event = RestartEvent(at, reason, path, trigger.detail)
            self._skip(account_id, loaded, state, event, why)
            return
        session.rollback()  # no transaction idles through stopping and reset_connection
        event = RestartEvent(at, trigger.reason, path, trigger.detail)
        self._relaunch(procs, account_id, running, source, event, state)

    def _load(self, at: datetime) -> WatchdogState | None:
        """The state; None when it cannot be read now (fail closed, never rewritten)."""
        try:
            return read_state(self._data_dir)
        except StateUnreadableError as exc:
            logger.error("Terminal watchdog state unreadable (%s); no relaunch this cycle", exc)
            return None
        except StateCorruptError as exc:
            self._quarantine_until = at + RELAUNCH_WINDOW
            logger.error("Terminal watchdog state corrupt (%s); no relaunch for an hour", exc)
            try:
                bad = quarantine(self._data_dir)
                start_fresh(self._data_dir, at)
                logger.error("Terminal watchdog: corrupt state copied to %s", bad)
            except OSError:
                logger.exception("Terminal watchdog: corrupt state not replaced; retried later")
            return WatchdogState({}, at)

    def _trigger(
        self,
        session: Session,
        account_id: int,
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
            last = state.last_relaunch
            cycles = _not_ready_streak(session, account_id, last.at if last else None)
            if cycles > EMPTY_HISTORY_CYCLES and _has_trades(session, account_id):
                return _Trigger(RestartReason.EMPTY_HISTORY, f"empty history {cycles} cycles")
        return None

    def _blocked(
        self,
        account_id: int,
        loaded: WatchdogState | None,
        running: set[ProcessId],
        state: AccountRestarts,
        trigger: _Trigger,
        at: datetime,
    ) -> tuple[RestartReason, str] | None:
        """Why a due relaunch must not happen, or None. A dead reset stops nothing: only
        the ownership rule could apply to it, and there is no process."""
        if running and not running <= self._owned():
            return RestartReason.SKIPPED_NOT_OURS, "terminal not started by the app; not restarted"
        if trigger.reason is RestartReason.DEAD:
            return None
        if loaded is None:
            return RestartReason.LIMIT_REACHED, "not relaunched: state unreadable this cycle"
        quarantined = loaded.quarantined_at
        in_file = quarantined is not None and at - quarantined < RELAUNCH_WINDOW
        in_memory = self._quarantine_until is not None and at < self._quarantine_until
        if in_file or in_memory:
            return RestartReason.LIMIT_REACHED, "not relaunched: state was corrupt (quarantined)"
        if len(self._recent(account_id, state, at)) >= RELAUNCH_LIMIT:
            return (
                RestartReason.LIMIT_REACHED,
                f"not relaunched: limit of {RELAUNCH_LIMIT} per hour reached",
            )
        return None

    def _recent(
        self, account_id: int, state: AccountRestarts, at: datetime
    ) -> tuple[datetime, ...]:
        """Stop attempts in the rolling hour: the file's and this process's (union)."""
        known = set(state.relaunches) | set(self._attempts.get(account_id, ()))
        return tuple(sorted(t for t in known if at - t < RELAUNCH_WINDOW))

    def _owned(self) -> set[ProcessId]:
        return {t.process for t in load_owned(self._data_dir)}

    def _note_elsewhere(self, account_id: int, hung: HungCall) -> None:
        """Another or an unknown terminal's call hangs: this account is not judged. After
        more than ELSEWHERE_WARN_AFTER cycles in a row of the same hang: one WARNING."""
        previous = self._elsewhere.get(account_id)
        count = previous[1] + 1 if previous is not None and previous[0] == hung else 1
        self._elsewhere[account_id] = (hung, count)
        if count == ELSEWHERE_WARN_AFTER + 1:
            logger.warning(
                "Account %s: connects refused for %s cycles by the hung MT5 call %s of terminal "
                "%s; the worker needs a restart (no automatic reset)",
                account_id,
                count,
                hung.what,
                hung.exe if hung.exe is not None else "unknown",
            )
        else:
            logger.debug(
                "Account %s: timeout while another terminal's call hangs; not judged", account_id
            )

    # -- actions --------------------------------------------------------------------------

    def _save(self, account_id: int, state: AccountRestarts) -> None:
        """Never raises: the in-memory attempts keep the limit when the file cannot be written."""
        try:
            save_account(self._data_dir, account_id, state)
        except (OSError, StateUnreadableError, StateCorruptError):
            logger.exception("Account %s: terminal watchdog state not saved", account_id)

    def _skip(
        self,
        account_id: int,
        loaded: WatchdogState | None,
        state: AccountRestarts,
        event: RestartEvent,
        why: str,
    ) -> None:
        """skipped_not_ours / limit_reached: WARNING and stored once per reason and hour
        (DEBUG after); ``last_relaunch`` is kept. Never written when the state is unreadable."""
        args = (account_id, event.terminal_path, event.detail, why)
        if _repeats(state.last_event, event):
            logger.debug("Account %s: MT5 terminal %s %s; %s", *args)
            return
        logger.warning("Account %s: MT5 terminal %s %s; %s", *args)
        if loaded is not None:
            self._save(account_id, AccountRestarts(state.relaunches, state.last_relaunch, event))

    def _relaunch(
        self,
        procs: ProcessControl,
        account_id: int,
        running: set[ProcessId],
        source: object,
        event: RestartEvent,
        state: AccountRestarts,
    ) -> None:
        if not running:
            self._reset_dead(account_id, source, event, state)
            return
        # Every stop attempt counts, recorded BEFORE stopping (memory first, then the file).
        recent = (*self._recent(account_id, state, event.at), event.at)
        self._attempts[account_id] = list(recent)
        # last_relaunch only once the stop worked (the status bar must not say «перезапущено»).
        self._save(account_id, AccountRestarts(recent, state.last_relaunch, event))
        procs_sorted = sorted(running, key=lambda p: p.pid)
        stopped = [self._stop(procs, proc) for proc in procs_sorted]
        if all(stopped):
            self._stop_failed.pop(account_id, None)
            self._save(account_id, AccountRestarts(recent, event, event))
            if isinstance(source, WatchedSource):
                source.reset_connection()
            logger.warning(
                "Account %s: MT5 terminal %s relaunched (%s); the next sync starts it hidden",
                account_id,
                event.terminal_path,
                event.detail,
            )
            return
        # The terminal still runs: never abandon its hung thread (MetaTrader5 is not
        # reentrant), so no reset_connection.
        failed = RestartEvent(
            event.at, RestartReason.STOP_FAILED, event.terminal_path, event.detail
        )
        self._save(account_id, AccountRestarts(recent, state.last_relaunch, failed))
        last_failed = self._stop_failed.get(account_id)
        self._stop_failed[account_id] = event.at
        repeated = last_failed is not None and event.at - last_failed < RELAUNCH_WINDOW
        logger.log(
            logging.DEBUG if repeated else logging.ERROR,
            "Account %s: MT5 terminal %s did not stop (pids %s, %s); connection not reset",
            account_id,
            event.terminal_path,
            [p.pid for p in procs_sorted],
            event.detail,
        )

    def _reset_dead(
        self, account_id: int, source: object, event: RestartEvent, state: AccountRestarts
    ) -> None:
        """Nothing runs at the path: reset the connection; not counted in the budget. A call
        still inside the module is never abandoned here (the list could be wrong): then nothing
        is reset or shown as relaunched, and the worker needs a restart (logged once an hour)."""
        last_blocked = self._dead_blocked.get(account_id)
        repeated = last_blocked is not None and event.at - last_blocked < RELAUNCH_WINDOW
        if isinstance(source, WatchedSource):
            joined = (
                source.reset_connection(join_timeout_s=DEAD_REPEAT_JOIN_S, abandon=False)
                if repeated
                else source.reset_connection(abandon=False)
            )
            if not joined:
                self._dead_blocked[account_id] = event.at
                if not repeated:
                    logger.error(
                        "Account %s: MT5 terminal %s %s, but its MT5 call is still running; "
                        "connection not reset, the worker needs a restart",
                        account_id,
                        event.terminal_path,
                        event.detail,
                    )
                    failed = RestartEvent(
                        event.at, RestartReason.STOP_FAILED, event.terminal_path, event.detail
                    )
                    self._save(
                        account_id, AccountRestarts(state.relaunches, state.last_relaunch, failed)
                    )
                return
        self._dead_blocked.pop(account_id, None)
        if _repeats(state.last_event, event):
            logger.debug("Account %s: MT5 connection reset again (%s)", account_id, event.detail)
            return
        logger.warning(
            "Account %s: MT5 terminal %s %s; connection reset, the next sync starts it",
            account_id,
            event.terminal_path,
            event.detail,
        )
        self._save(account_id, AccountRestarts(state.relaunches, event, event))

    def _stop(self, procs: ProcessControl, proc: ProcessId) -> bool:
        if not procs.terminate(proc):
            return not procs.alive(proc)  # it may have exited on its own meanwhile
        waited = 0.0
        while procs.alive(proc) and waited < self._stop_wait_s:
            self._sleep(STOP_POLL_S)
            waited += STOP_POLL_S
        return not procs.alive(proc)


def _repeats(last: RestartEvent | None, event: RestartEvent) -> bool:
    """Same reason as the latest stored event, within the hour."""
    return last is not None and last.reason is event.reason and event.at - last.at < RELAUNCH_WINDOW


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return str(a).casefold() == str(b).casefold()


def _hung_elsewhere(source: object, exe: Path, log: SyncLog) -> HungCall | None:
    """The hung call of another or an unknown terminal when this attempt timed out while it
    hangs in the shared source (the hung-call guard refused this account's connect), else
    None."""
    if log.error_code != Mt5ErrorCode.TIMEOUT.value or not isinstance(source, WatchedSource):
        return None
    hung = source.hung_call()
    if hung is None:
        return None
    if hung.exe is not None and _same_path(hung.exe, exe):
        return None
    return hung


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
