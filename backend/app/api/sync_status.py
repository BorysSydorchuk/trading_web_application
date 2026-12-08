"""GET /api/sync/status: one row per active account (the only ones the worker
syncs), from the worker's sync_log."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.orm import Session

from app.config import get_settings
from app.config_files import ConfigError, config_not_applied, get_rules
from app.ctrader.errors import CtraderErrorCode
from app.db import get_db
from app.domain.sessions import is_trading_time
from app.models import Account, SyncLog
from app.models.enums import AccountStatus
from app.mt5.errors import Mt5ErrorCode
from app.schemas.sync_status import AccountSyncStatus, SyncState, SyncStatusList
from app.services.terminal_restarts import AccountRestarts, load_state, shown_event

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sync", tags=["sync"])

STALE_FACTOR = 3
# Used only when config/rules.yaml is broken: the idle interval avoids false "stale".
FALLBACK_INTERVAL_S = 900
# Failed attempts that retry by themselves: shown as a warning, not as an error.
_RETRYING_CODES = frozenset(
    {Mt5ErrorCode.TERMINAL_LOADING.value, CtraderErrorCode.RATE_LIMITED.value}
)


def utc_now() -> datetime:
    """Dependency so tests can pin the clock."""
    return datetime.now(UTC)


def terminal_restart_states() -> dict[int, AccountRestarts]:
    """Dependency: the terminal watchdog's state per account (DATA_DIR file). A file being
    replaced or broken reads as empty (logged at DEBUG); the worker owns its repair."""
    return load_state(get_settings().data_dir)


def expected_interval(at: datetime) -> timedelta:
    """Worker cadence that applies at `at` (PRD 6.2, rules.yaml `sync`)."""
    try:
        rules = get_rules()
    except ConfigError as exc:
        logger.error(
            "Sync status uses a %s s interval, rules.yaml is invalid: %s", FALLBACK_INTERVAL_S, exc
        )
        return timedelta(seconds=FALLBACK_INTERVAL_S)
    sync = rules.sync
    trading = is_trading_time(
        at, sync.trading_days, sync.trading_hours.start, sync.trading_hours.end, rules.timezone
    )
    seconds = sync.interval_trading_seconds if trading else sync.interval_idle_seconds
    return timedelta(seconds=seconds)


def stale_after(now: datetime, last_attempt: datetime) -> timedelta:
    """3x the longer of the interval now and at the last attempt: the worker scheduled its
    next run with the interval that applied then (e.g. a 15-min idle gap right at 08:00)."""
    return STALE_FACTOR * max(expected_interval(now), expected_interval(last_attempt))


def sync_state(latest: SyncLog | None, now: datetime) -> SyncState:
    """never | running | error | warning | ok while the worker is active; stale once
    nothing (not even a failed or running attempt) happened for 3x the expected interval.
    `warning` = the sync succeeded but recorded a problem (e.g. positions_skipped), or the
    terminal was still loading / cTrader rate limited (retried on the next cycle)."""
    if latest is None:
        return "never"
    last_attempt = latest.finished_at or latest.started_at
    if now - last_attempt > stale_after(now, last_attempt):
        return "stale"
    if latest.ok is None:
        return "running"
    if not latest.ok:
        return "warning" if latest.error_code in _RETRYING_CODES else "error"
    return "warning" if latest.error_code else "ok"


@router.get("/status", response_model=SyncStatusList)
def sync_status(
    db: Session = Depends(get_db),
    now: datetime = Depends(utc_now),
    restarts: dict[int, AccountRestarts] = Depends(terminal_restart_states),
) -> SyncStatusList:
    accounts = db.scalars(
        select(Account)
        .where(Account.status == AccountStatus.ACTIVE.value)
        .order_by(func.lower(Account.name), Account.id)
    ).all()
    ids = [a.id for a in accounts]
    newest_first = (SyncLog.account_id, SyncLog.started_at.desc(), SyncLog.id.desc())
    latest = {
        row.account_id: row
        for row in db.scalars(
            select(SyncLog)
            .where(SyncLog.account_id.in_(ids))
            .ext(distinct_on(SyncLog.account_id))
            .order_by(*newest_first)
        )
    }
    last_ok = {
        row.account_id: row
        for row in db.scalars(
            select(SyncLog)
            .where(SyncLog.account_id.in_(ids), SyncLog.ok.is_(True))
            .ext(distinct_on(SyncLog.account_id))
            .order_by(*newest_first)
        )
    }

    items: list[AccountSyncStatus] = []
    for account in accounts:
        row = latest.get(account.id)
        success = last_ok.get(account.id)
        # Error details of a failed attempt or of a successful one with a warning.
        failed = row is not None and row.ok is not None and row.error_code is not None
        state = restarts.get(account.id)
        restart = shown_event(state, now) if state is not None else None
        items.append(
            AccountSyncStatus(
                account_id=account.id,
                account_name=account.name,
                state=sync_state(row, now),
                last_attempt_utc=row.started_at if row is not None else None,
                last_success_utc=(success.finished_at or success.started_at) if success else None,
                error_code=row.error_code if failed and row is not None else None,
                error_message=row.error_message if failed and row is not None else None,
                server_offset_hours=account.server_offset_hours,
                # Only a successful sync knows the positions; a running row has no count yet.
                open_positions=success.open_positions if success is not None else 0,
                terminal_restarted_at=restart.at if restart is not None else None,
                terminal_restart_reason=restart.reason.value if restart is not None else None,
            )
        )
    return SyncStatusList(items=items, config_not_applied=config_not_applied())
