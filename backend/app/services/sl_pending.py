"""Opening-order (initial SL) lookups that may fail for one trade (2026-12-08).

Owner case 2026-12-07: ``history_orders_get(ticket=…)`` answered -2 «Terminal: Invalid
params» for one trade, and that one lookup failed the whole account sync every cycle. Now:

- A lookup the terminal answers with an error (`is_single_call_failure`) is skipped: the trade
  is built without the order SL (deal / position fallbacks still apply), a WARNING names the
  account, position, order ticket and MT5 code, and the sync ends ok with the warning code
  ``sl_lookup_pending``. Timeouts, IPC failures and "not connected" still fail the sync.
- A stored SL from the order (or the user) is kept while the order is unread: the writer gets
  those positions (`SlRead.order_failed`), so risk, R and rules do not move to a fallback.
- The position id goes to ``DATA_DIR/sl_lookup_pending.json``
  (``{"accounts": {"5": {"<pid>": <empty reads>}}}``, atomic write). The next sync reads those
  positions again by position id, even outside the history window, and repeats the lookup;
  an answer (order found or not) removes them. Reading the deals of a queued position may
  fail the same way (kept, reported in the warning). A position whose deals come back empty
  ``EMPTY_READS_MAX`` times is dropped (logged).
- A trade whose SL the user entered is dropped from the queue.

File errors: an unreadable file (I/O) reads as empty for that cycle and is never rewritten; a
corrupt one is moved to ``*.bad`` before the rewrite, so other accounts' queues can be
recovered by hand. Only the worker's sync thread reads and writes this file (under the MT5
lock). A failed write is logged and never fails the sync (its data is already committed).
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Collection, Mapping, Sequence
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
EMPTY_READS_MAX = 3  # a queued position without any deal is dropped after this many reads


def pending_path(data_dir: Path) -> Path:
    return data_dir / PENDING_FILE


def _read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _count(value: object) -> int | None:
    """A non-negative int, never a bool."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _entries(key: str, raw: object) -> dict[int, int]:
    """One account's queue; a bad pid or count is dropped alone (logged). A list (older
    format) holds pids with zero reads."""
    if isinstance(raw, list):
        pids = [p for p in raw if _count(p) is not None]
        if len(pids) != len(raw):
            logger.warning("%s: account %s: non-integer positions dropped", PENDING_FILE, key)
        return {int(p): 0 for p in pids}
    if not isinstance(raw, dict):
        raise ValueError(f"account {key}: queue is not an object")
    found: dict[int, int] = {}
    for pid, reads in raw.items():
        count = _count(reads)
        if count is None or not str(pid).isdigit():
            logger.warning("%s: account %s: entry %r dropped", PENDING_FILE, key, pid)
            continue
        found[int(pid)] = count
    return found


class SlPendingStore:
    """Positions per account whose opening-order lookup is to be retried, with the number of
    times their deals came back empty."""

    def __init__(self, data_dir: Path) -> None:
        self._path = pending_path(data_dir)

    def _read(self) -> dict[str, dict[int, int]]:
        """Raises OSError (unreadable now) or ValueError (corrupt)."""
        try:
            text = _read_text(self._path)
        except FileNotFoundError:
            return {}
        raw = json.loads(text)
        accounts = raw.get("accounts") if isinstance(raw, dict) else None
        if not isinstance(accounts, dict):
            raise ValueError("no accounts object")
        return {str(key): _entries(str(key), value) for key, value in accounts.items()}

    def load(self, account_id: int) -> dict[int, int]:
        """Never raises: an unreadable or corrupt file gives {} (ERROR)."""
        try:
            return self._read().get(str(account_id), {})
        except (OSError, ValueError) as exc:
            logger.error("%s not read, no SL retry this sync: %s", self._path.name, exc)
            return {}

    def save(self, account_id: int, pending: Mapping[int, int]) -> None:
        """Replace this account's entry (others kept); empty removes it. Raises OSError and
        never overwrites a file it could not read; a corrupt one is quarantined first."""
        try:
            accounts = self._read()
        except ValueError as exc:
            bad = self._path.with_name(self._path.name + ".bad")
            os.replace(self._path, bad)
            name = self._path.name
            logger.error("%s corrupt (%s); moved to %s before the rewrite", name, exc, bad)
            accounts = {}
        if pending:
            accounts[str(account_id)] = dict(pending)
        else:
            accounts.pop(str(account_id), None)
        data = {
            "accounts": {
                key: {str(pid): reads for pid, reads in sorted(queue.items())}
                for key, queue in accounts.items()
            }
        }
        write_json_atomic(self._path, data)


@dataclass(frozen=True)
class FailedLookup:
    position_id: int
    order_ticket: int | None  # None: the position's deals could not be read
    error: Mt5Error


@dataclass(frozen=True)
class OrderLookups:
    orders: dict[int, RawOrder]  # opening orders by ticket
    failed: tuple[FailedLookup, ...]
    answered: frozenset[int]  # positions whose lookup got an answer (order or none)


@dataclass(frozen=True)
class RetryRead:
    own: dict[int, Sequence[RawDeal]]  # queued positions with deals
    empty: frozenset[int]  # queued positions whose deals came back empty
    failed: tuple[FailedLookup, ...]  # queued positions whose deals read failed


@dataclass(frozen=True)
class SlRead:
    """What `read_sl` read: deals of every position to build, opening orders, failures."""

    own: Mapping[int, Sequence[RawDeal]]
    pids: frozenset[int]
    orders: dict[int, RawOrder]
    failed: tuple[FailedLookup, ...]
    order_failed: frozenset[int]  # built this sync without their opening order
    settled: frozenset[int]  # answered, or no entry deal to look up
    empty: frozenset[int]


def _warn_failed(account_id: int, what: str, pid: int, exc: Mt5Error) -> None:
    logger.warning(
        "Account %s: %s failed for position %s (MT5 %s): %s; retried next sync",
        account_id,
        what,
        pid,
        exc.mt5_code,
        exc.message,
    )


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
            _warn_failed(account_id, f"SL lookup (order ticket {ticket})", pid, exc)
            failed.append(FailedLookup(pid, ticket, exc))
            continue
        answered.add(pid)
        if order is not None:
            orders[order.ticket] = order
    return OrderLookups(orders, tuple(failed), frozenset(answered))


def read_retry_positions(source: Mt5Source, account_id: int, pids: Collection[int]) -> RetryRead:
    """Every deal of each queued position (no time window); a single-call failure keeps the
    position queued, connection-level errors raise."""
    own: dict[int, Sequence[RawDeal]] = {}
    empty: set[int] = set()
    failed: list[FailedLookup] = []
    for pid in sorted(set(pids)):
        try:
            deals = source.deals_for_position(pid)
        except Mt5Error as exc:
            if not is_single_call_failure(exc):
                raise
            _warn_failed(account_id, "deals read of a queued position", pid, exc)
            failed.append(FailedLookup(pid, None, exc))
            continue
        if deals:
            own[pid] = deals
        else:
            empty.add(pid)
    return RetryRead(own, frozenset(empty), tuple(failed))


def read_sl(
    source: Mt5Source,
    account_id: int,
    own: Mapping[int, Sequence[RawDeal]],
    pids: Collection[int],
    retry: Collection[int],
    is_entry: Callable[[RawDeal], bool],
) -> SlRead:
    """Add the queued positions to the build set, then look up every opening order."""
    retried = read_retry_positions(source, account_id, set(retry) - set(pids))
    all_own = {**own, **retried.own}
    all_pids = frozenset(pids) | retried.own.keys()
    opening: dict[int, int] = {}
    for pid in sorted(all_pids):
        entries = sorted((d for d in all_own[pid] if is_entry(d)), key=lambda d: (d.time, d.ticket))
        if entries:
            opening[pid] = entries[0].order
    lookups = read_opening_orders(source, account_id, opening)
    return SlRead(
        own=all_own,
        pids=all_pids,
        orders=lookups.orders,
        failed=lookups.failed + retried.failed,
        order_failed=frozenset(f.position_id for f in lookups.failed),
        settled=lookups.answered | (all_pids - opening.keys()),
        empty=retried.empty,
    )


def retry_positions(
    session: Session, account_id: int, store: SlPendingStore | None
) -> dict[int, int]:
    """Queued positions of the account (with their empty reads), minus user-SL trades."""
    if store is None:
        return {}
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
    return {pid: reads for pid, reads in queued.items() if pid not in user_sl}


def save_pending(
    store: SlPendingStore | None, account_id: int, previous: Mapping[int, int], sl: SlRead | None
) -> None:
    """After a committed sync: keep unsettled retries, add this cycle's failures. Never raises."""
    if store is None or sl is None:
        return
    pending: dict[int, int] = {}
    for pid, reads in previous.items():
        if pid in sl.settled:
            continue
        count = reads + 1 if pid in sl.empty else reads
        if count >= EMPTY_READS_MAX:
            logger.warning(
                "Account %s: position %s has no deals after %s reads; dropped from the SL "
                "retry list",
                account_id,
                pid,
                count,
            )
            continue
        pending[pid] = count
    for failed in sl.failed:
        pending.setdefault(failed.position_id, 0)
    try:
        if pending != store.load(account_id):
            store.save(account_id, pending)
    except OSError:
        logger.exception("Account %s: SL lookup retry list not saved", account_id)


def failed_message(failed: Sequence[FailedLookup]) -> str:
    details = "; ".join(f"position {f.position_id}: {f.error.message}" for f in failed)
    return f"SL lookup failed for {len(failed)} trade(s), retried next sync: {details}"


def warning_of(skipped: tuple[str, str] | None, sl: SlRead | None) -> tuple[str, str] | None:
    """(code, message) of a successful sync that needs attention; skipped positions win the
    code, both messages are joined. The caller caps the message length."""
    parts = [skipped[1]] if skipped is not None else []
    if sl is not None and sl.failed:
        parts.append(failed_message(sl.failed))
    if not parts:
        return None
    return (skipped[0] if skipped is not None else SL_LOOKUP_PENDING), "; ".join(parts)
