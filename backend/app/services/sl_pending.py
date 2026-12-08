"""Opening-order (initial SL) lookups that may fail for one trade (2026-12-08).

Owner case 2026-12-07: ``history_orders_get(ticket=…)`` answered -2 «Terminal: Invalid
params» for one trade, and that one lookup failed the whole account sync every cycle. Now:

- A lookup the terminal answers with an error (`is_single_call_failure`) is skipped: the trade
  is built without the order SL (deal / position fallbacks still apply), a WARNING names the
  account, position, order ticket and MT5 code, and the sync ends ok with the warning code
  ``sl_lookup_pending``. Timeouts, IPC failures and "not connected" still fail the sync.
- The position id goes to ``DATA_DIR/sl_lookup_pending.json`` (``{"accounts": {"5": [pid]}}``,
  atomic write). The next sync reads those positions again by position id, even outside the
  history window, and repeats the lookup; an answer (order found or not) removes them.
- A trade whose SL the user entered is dropped from the queue; the trade writer never
  overwrites a user SL anyway.

A broken or unreadable file is treated as empty (logged); a failed write is logged and never
fails the sync (that sync's data is already committed).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Trade
from app.models.enums import InitialSlSource
from app.mt5.errors import Mt5Error, is_single_call_failure
from app.mt5.source import Mt5Source
from app.mt5.types import RawDeal, RawOrder
from app.services.open_positions_snapshot import write_json_atomic

logger = logging.getLogger(__name__)

SL_LOOKUP_PENDING = "sl_lookup_pending"
PENDING_FILE = "sl_lookup_pending.json"


def pending_path(data_dir: Path) -> Path:
    return data_dir / PENDING_FILE


class SlPendingStore:
    """Positions per account whose opening-order lookup is to be retried."""

    def __init__(self, data_dir: Path) -> None:
        self._path = pending_path(data_dir)

    def _read(self) -> dict[str, list[int]]:
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logger.warning("%s unreadable, treated as empty: %s", self._path.name, exc)
            return {}
        accounts = raw.get("accounts") if isinstance(raw, dict) else None
        if not isinstance(accounts, dict):
            return {}
        found: dict[str, list[int]] = {}
        for key, pids in accounts.items():
            if isinstance(pids, list):
                found[str(key)] = [int(p) for p in pids if isinstance(p, int)]
        return found

    def load(self, account_id: int) -> frozenset[int]:
        return frozenset(self._read().get(str(account_id), ()))

    def save(self, account_id: int, pids: Iterable[int]) -> None:
        """Replace this account's entry (others kept); an empty set removes it. Raises OSError."""
        accounts = self._read()
        values = sorted(set(pids))
        if values:
            accounts[str(account_id)] = values
        else:
            accounts.pop(str(account_id), None)
        write_json_atomic(self._path, {"accounts": accounts})


@dataclass(frozen=True)
class FailedLookup:
    position_id: int
    order_ticket: int
    error: Mt5Error


@dataclass(frozen=True)
class OrderLookups:
    orders: dict[int, RawOrder]  # opening orders by ticket
    failed: tuple[FailedLookup, ...]
    answered: frozenset[int]  # positions whose lookup got an answer (order or none)


def read_opening_orders(
    source: Mt5Source, account_id: int, opening: Mapping[int, int]
) -> OrderLookups:
    """``opening``: position id -> its opening order ticket. Raises connection-level errors."""
    orders: dict[int, RawOrder] = {}
    failed: list[FailedLookup] = []
    answered: set[int] = set()
    for pid, ticket in sorted(opening.items()):
        if ticket in orders:
            answered.add(pid)
            continue
        try:
            order = source.opening_order(ticket)
        except Mt5Error as exc:
            if not is_single_call_failure(exc):
                raise
            logger.warning(
                "Account %s: SL lookup failed for position %s (order ticket %s, MT5 %s): %s; "
                "trade stored without the order SL, retried next sync",
                account_id,
                pid,
                ticket,
                exc.mt5_code,
                exc.message,
            )
            failed.append(FailedLookup(pid, ticket, exc))
            continue
        answered.add(pid)
        if order is not None:
            orders[order.ticket] = order
    return OrderLookups(orders, tuple(failed), frozenset(answered))


def read_retry_positions(source: Mt5Source, pids: Iterable[int]) -> dict[int, Sequence[RawDeal]]:
    """Every deal of each queued position (no time window); empty answers are left out."""
    found = {pid: source.deals_for_position(pid) for pid in sorted(set(pids))}
    return {pid: deals for pid, deals in found.items() if deals}


def retry_positions(
    session: Session, account_id: int, store: SlPendingStore | None
) -> frozenset[int]:
    """Queued positions of the account, minus trades whose SL the user entered."""
    if store is None:
        return frozenset()
    queued = store.load(account_id)
    if not queued:
        return queued
    user_sl = set(
        session.scalars(
            select(Trade.position_id).where(
                Trade.account_id == account_id,
                Trade.position_id.in_(queued),
                Trade.initial_sl_source == InitialSlSource.USER.value,
            )
        )
    )
    return queued - user_sl


def save_pending(
    store: SlPendingStore | None,
    account_id: int,
    previous: frozenset[int],
    settled: frozenset[int],
    failed: Sequence[FailedLookup],
) -> None:
    """After a committed sync: keep unsettled retries, add this cycle's failures. Never raises."""
    if store is None:
        return
    pending = (previous - settled) | {f.position_id for f in failed}
    try:
        if pending != store.load(account_id):
            store.save(account_id, pending)
    except OSError:
        logger.exception("Account %s: SL lookup retry list not saved", account_id)


def failed_message(failed: Sequence[FailedLookup]) -> str:
    details = "; ".join(f"position {f.position_id}: {f.error.message}" for f in failed)
    return f"SL lookup failed for {len(failed)} trade(s), retried next sync: {details}"
