"""The `mt5_sync` worker job: every minute, sync each due active account in turn (PRD 6.2).

Cadence per account comes from config/rules.yaml `sync` (60 s in trading hours, 15 min
otherwise) measured from the account's last attempt. Accounts are isolated: one failure is
recorded in its sync_log row and logged, the others still run. After each attempt the
terminal watchdog (real terminals only) may relaunch that account's terminal; it never
raises into this loop.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from app.config import REPO_ROOT, Settings
from app.config_files import ConfigError, get_rules
from app.config_files.firms import FirmsConfig, get_firms_config
from app.config_files.rules import RulesConfig
from app.config_files.symbols import SymbolsConfig, get_symbols_config
from app.models import Account, SyncLog
from app.models.enums import AccountPlatform, AccountStatus
from app.mt5.fixture import FixtureMt5Source
from app.mt5.real import RealMt5Source
from app.mt5.source import Mt5Source
from app.mt5.types import RawPosition
from app.services import open_positions_snapshot
from app.services import starting_balance_suggestion as suggestion
from app.services.sl_pending import SlPendingStore
from app.services.symbol_map import apply_symbol_map
from app.services.sync import (
    DepositSink,
    PositionsSink,
    close_orphaned_runs,
    is_due,
    sync_account,
)
from app.system.terminals import terminal_windows
from app.system.win32 import native_processes
from app.worker.terminal_watchdog import TerminalWatchdog, Watchdog

logger = logging.getLogger(__name__)

SYNC_JOB_ID = "mt5_sync"
SYNC_JOB_INTERVAL_S = 60
FIXTURE_PREFIX = "fixture:"


def uses_real_terminals(settings: Settings) -> bool:
    return settings.mt5_source.strip().lower() in ("", "real")


def make_watchdog(settings: Settings) -> Watchdog | None:
    """The terminal watchdog for real terminals on Windows; None otherwise."""
    if not uses_real_terminals(settings):
        return None
    procs = native_processes()
    return None if procs is None else TerminalWatchdog(settings.data_dir, procs)


def make_source(settings: Settings) -> Mt5Source:
    """`MT5_SOURCE`: "real" (default) or "fixture:<path>" (relative to the repo root)."""
    spec = settings.mt5_source.strip()
    if uses_real_terminals(settings):
        # M8-12: terminals the worker starts run with hidden windows.
        return RealMt5Source(windows=terminal_windows(settings.data_dir))
    if spec.lower().startswith(FIXTURE_PREFIX):
        path = Path(spec[len(FIXTURE_PREFIX) :].strip())
        if not path.is_absolute():
            path = REPO_ROOT / path
        logger.warning("MT5_SOURCE uses fixture data from %s (no real terminal)", path)
        return FixtureMt5Source.from_file(path)
    raise ValueError(f"MT5_SOURCE must be 'real' or 'fixture:<path>', got {spec!r}")


def reapply_symbol_map(
    session_factory: sessionmaker[Session],
    *,
    symbols_getter: Callable[[], SymbolsConfig] = get_symbols_config,
) -> int | None:
    """Give stored rows their canonical names from symbols.yaml and commit (M5-08).

    Never raises. Returns the number of changed rows, or None when the map was not applied
    (broken symbols/bias/rules YAML or a DB error; logged at ERROR, rows unchanged, retried
    on the next attempt).
    """
    try:
        symbols = symbols_getter()
    except ConfigError as exc:
        logger.error("Symbol map not applied: %s", exc)
        return None
    try:
        with session_factory() as session:
            changed = apply_symbol_map(session, symbols)
            if changed is None:
                session.rollback()
                return None
            session.commit()
    except Exception as exc:
        # Traceback included; type and message on the line itself for a quick diagnosis.
        logger.exception("Symbol map not applied: %s: %s", type(exc).__name__, exc)
        return None
    if changed:
        logger.info("Symbol map applied: %s stored rows renamed", changed)
    return changed


def run_sync_cycle(
    session_factory: sessionmaker[Session],
    source: Mt5Source,
    *,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    rules_getter: Callable[[], RulesConfig] = get_rules,
    symbols_getter: Callable[[], SymbolsConfig] = get_symbols_config,
    firms_getter: Callable[[], FirmsConfig] = get_firms_config,
    lock: threading.Lock | None = None,
    snapshot_path: Path | None = None,
    suggestions_path: Path | None = None,
    sl_pending: SlPendingStore | None = None,
    watchdog: Watchdog | None = None,
) -> list[int]:
    """Re-apply the symbol map, then sync every due active account sequentially. Returns
    the ids of synced accounts. A broken rules.yaml, symbols.yaml or firms.yaml, or a symbol
    map that could not be applied, skips the cycle (ERROR "MT5 sync skipped"): stored names and new
    rows would otherwise disagree.

    ``lock`` (shared with the margin job, `app.worker.mt5_shared`) is acquired blocking and
    held for the whole cycle: sync has priority and waits for a running margin lookup.

    ``snapshot_path``: after each successful account sync its open positions are written
    there (M8-10b `open_positions.json`); None = no snapshot.

    ``suggestions_path``: accounts without an entry in this file (starting balance
    suggestion) also read their full deal history once; None = never.

    ``sl_pending``: failed SL lookups are retried from there (`app.services.sl_pending`).
    ``watchdog``: called with each account's finished attempt (`terminal_watchdog`).
    """
    try:
        rules = rules_getter()
        symbols = symbols_getter()
        firms_getter()  # firm rules are read while rules are recomputed: fail before any write
    except ConfigError as exc:
        logger.error("MT5 sync skipped: %s", exc)
        return []
    if reapply_symbol_map(session_factory, symbols_getter=lambda: symbols) is None:
        logger.error("MT5 sync skipped: the symbol map could not be applied (see above)")
        return []
    with lock if lock is not None else nullcontext():
        sink = snapshot_sink(snapshot_path) if snapshot_path is not None else None
        deposits = _DepositTarget(suggestions_path) if suggestions_path is not None else None
        return _sync_due_accounts(
            session_factory,
            source,
            rules,
            symbols,
            now,
            sink,
            deposits,
            _AfterSync(sl_pending, watchdog),
        )


def snapshot_sink(path: Path) -> PositionsSink:
    """Write each synced account's open positions into the snapshot file (M8-10b)."""

    def sink(account_id: int, positions: Sequence[RawPosition], at: datetime) -> None:
        open_positions_snapshot.write_account(path, account_id, positions, at)

    return sink


class _DepositTarget:
    """The suggestions file of this cycle and the accounts already in it."""

    def __init__(self, path: Path) -> None:
        self.known = set(suggestion.read_suggestions(path))
        self.sink = deposit_sink(path)

    def sink_for(self, account_id: int) -> DepositSink | None:
        return None if account_id in self.known else self.sink


def deposit_sink(path: Path) -> DepositSink:
    """Write each checked account's first deposit (or "none") into the suggestions file."""

    def sink(account_id: int, deposit: suggestion.FirstDeposit | None, at: datetime) -> None:
        suggestion.write_account(path, account_id, deposit, at)

    return sink


class _AfterSync:
    """Per-cycle extras of the sync loop: SL retry store and the terminal watchdog."""

    def __init__(self, sl_pending: SlPendingStore | None, watchdog: Watchdog | None) -> None:
        self.sl_pending = sl_pending
        self._watchdog = watchdog

    def watch(
        self, session: Session, account: Account, log: SyncLog, source: Mt5Source, at: datetime
    ) -> None:
        if self._watchdog is None:
            return
        try:
            self._watchdog.after_sync(session, account, log, source, at)
        except Exception:  # the watchdog logs its own errors; this is the last guard
            logger.exception("Terminal watchdog failed for account %s; continuing", account.id)


def _sync_due_accounts(
    session_factory: sessionmaker[Session],
    source: Mt5Source,
    rules: RulesConfig,
    symbols: SymbolsConfig,
    now: Callable[[], datetime],
    sink: PositionsSink | None = None,
    deposits: _DepositTarget | None = None,
    after: _AfterSync | None = None,
) -> list[int]:
    extras = after if after is not None else _AfterSync(None, None)
    with session_factory() as session:
        account_ids = list(
            session.scalars(
                select(Account.id)
                .where(
                    Account.status == AccountStatus.ACTIVE.value,
                    Account.platform == AccountPlatform.MT5.value,
                )
                .order_by(Account.id)
            )
        )
    synced: list[int] = []
    for account_id in account_ids:
        try:
            with session_factory() as session:
                account = session.get(Account, account_id)
                if account is None or account.status != AccountStatus.ACTIVE.value:
                    continue  # deleted/archived since the list was read
                started = now()
                if not is_due(session, account_id, rules, started):
                    continue
                log = sync_account(
                    session,
                    account,
                    source,
                    rules,
                    started,
                    symbols=symbols,
                    positions_sink=sink,
                    deposit_sink=deposits.sink_for(account_id) if deposits else None,
                    sl_pending=extras.sl_pending,
                )
                synced.append(account_id)
                extras.watch(session, account, log, source, started)
        except Exception:
            # sync_account records MT5/data errors itself; this catches e.g. a DB outage.
            logger.exception("MT5 sync of account %s failed; continuing with the next", account_id)
    return synced


def mark_interrupted_runs(session_factory: sessionmaker[Session]) -> None:
    """At worker start: sync_log rows still "running" belong to a stopped worker."""
    try:
        with session_factory() as session:
            count = close_orphaned_runs(session, datetime.now(UTC))
        if count:
            logger.warning("Marked %s interrupted sync(s) from a previous run as failed", count)
    except Exception:
        logger.exception("Could not clean up interrupted syncs")
