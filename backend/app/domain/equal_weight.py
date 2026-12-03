"""The one definition of "%" in every statistic (owner rule 2026-12-01). Pure, Decimal.

- One account: P&L / that account's own size (``reference_balance``) x 100.
- All accounts: the equal-weighted average of the per-account percents («середнє по
  рахунках»); never the sum of money over the sum of sizes, so a 10K and a 100K account
  count the same.

    combined = (1 / N) * sum over accounts a of (pnl_a / size_a * 100)
             = (1 / N) * sum over trades t of (pnl_t / size_of(t) * 100)

so a running curve (the average of the per-account cumulative percents) adds each trade's
share ``pnl_t / size_of(t) * 100 / N``. ``N`` is the number of counted accounts: the selected
one, or those with a trade among the given ones; a day bar averages the accounts that traded
that day (``by_day``). Callers pass counted trades only (an M8-01 excluded trade = as if it did
not happen: Home, digest strategy numbers, PM 2026-12-01 / 2026-12-03); only the digest
«середнє по рахунках» passes every closed trade. Any counted account without a usable size
-> no percent (None), never a partial average.

Home, the Home charts and the digests all use this module, so they cannot diverge. The
``*_exact`` results are unrounded (the digest edge quantizes); the others are 4 dp.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from typing import Protocol

from app.domain.sessions import to_local

_STEP = Decimal("0.0001")
_ZERO = Decimal(0)
_HUNDRED = Decimal(100)


class PctTrade(Protocol):
    """A closed trade as the percent maths sees it (chart and digest trades)."""

    @property
    def id(self) -> int: ...
    @property
    def account_id(self) -> int: ...
    @property
    def close_time(self) -> datetime: ...
    @property
    def net_pnl(self) -> Decimal: ...


class RTrade(Protocol):
    @property
    def r_multiple(self) -> Decimal | None: ...


def _q(value: Decimal) -> Decimal:
    return value.quantize(_STEP, rounding=ROUND_HALF_UP)


def _usable(size: Decimal | None) -> bool:
    return size is not None and size.is_finite() and size > 0


@dataclass(frozen=True)
class Basis:
    """The counted accounts and their sizes (all usable)."""

    sizes: Mapping[int, Decimal]

    def share(self, account_id: int, pnl: Decimal) -> Decimal:
        """One trade's (or one account's) part of the combined percent, unrounded."""
        return pnl * _HUNDRED / self.sizes[account_id] / len(self.sizes)


def basis(sizes: Mapping[int, Decimal | None], counted: Collection[int]) -> Basis | None:
    """None when a counted account has no usable size; no counted account -> empty basis."""
    chosen: dict[int, Decimal] = {}
    for account_id in counted:
        size = sizes.get(account_id)
        if size is None or not _usable(size):
            return None
        chosen[account_id] = size
    return Basis(chosen)


def traded_basis(sizes: Mapping[int, Decimal], trades: Iterable[PctTrade]) -> Basis | None:
    """Basis of the accounts with a trade in ``trades``; None when there is none."""
    traded = {t.account_id for t in trades}
    return basis({**sizes}, sorted(traded)) if traded else None


def own_pct(trade: PctTrade, sizes: Mapping[int, Decimal]) -> Decimal | None:
    """One trade's result in % of its own account's size, unrounded; None without a size."""
    return total_exact([trade], traded_basis(sizes, [trade]))


def ordered[T: PctTrade](trades: Iterable[T]) -> list[T]:
    return sorted(trades, key=lambda t: (t.close_time, t.id))


def cumulative_exact(trades: Iterable[PctTrade], base: Basis) -> list[Decimal]:
    """Running combined percent, unrounded: 0 first, then one value per trade.

    Money is summed per account first, so one account gives exactly its own percent.
    """
    pnl: dict[int, Decimal] = {}
    out = [_ZERO]
    for t in ordered(trades):
        pnl[t.account_id] = pnl.get(t.account_id, _ZERO) + t.net_pnl
        out.append(sum((base.share(a, value) for a, value in pnl.items()), _ZERO))
    return out


def cumulative(trades: Iterable[PctTrade], base: Basis | None) -> list[Decimal | None]:
    """Running combined percent (4 dp); all None without a basis."""
    items = list(trades)
    if base is None:
        return [None] * (len(items) + 1)
    return [_q(value) for value in cumulative_exact(items, base)]


def total_exact(trades: Iterable[PctTrade], base: Basis | None) -> Decimal | None:
    """Combined percent of the trades = the end of the curve, unrounded; None without a
    basis."""
    return None if base is None else cumulative_exact(trades, base)[-1]


def drawdowns(curve: Iterable[Decimal]) -> list[Decimal]:
    """Each point of a running percent curve minus the peak so far (<= 0; the peak starts
    at 0)."""
    peak = _ZERO
    out: list[Decimal] = []
    for value in curve:
        peak = max(peak, value)
        out.append(value - peak)
    return out


def max_drawdown_exact(trades: Iterable[PctTrade], base: Basis | None) -> Decimal | None:
    """Largest peak-to-trough fall (>= 0) of the running combined percent; None without a
    basis."""
    if base is None:
        return None
    return abs(min(drawdowns(cumulative_exact(trades, base))))


def by_day[T: PctTrade](
    trades: Iterable[T], sizes: Mapping[int, Decimal]
) -> dict[date, Decimal | None]:
    """Combined percent per Brussels close date, each day its own average: over the accounts
    with a trade that day (a 10K account alone on a day at -1.1 % gives -1.1 %, not -1.1 / N of
    the range; PM 2026-12-03). None for a day with an account without a usable size."""
    days: dict[date, list[T]] = {}
    for t in ordered(trades):
        days.setdefault(to_local(t.close_time).date(), []).append(t)
    out: dict[date, Decimal | None] = {}
    for day, items in days.items():
        total = total_exact(items, traded_basis(sizes, items))
        out[day] = None if total is None else _q(total)
    return out


def average(
    pnl_by_account: Mapping[int, Decimal | None], sizes: Mapping[int, Decimal | None]
) -> Decimal | None:
    """Mean of the per-account percents of money amounts; None when any value is unknown."""
    if not pnl_by_account or any(v is None for v in pnl_by_account.values()):
        return None
    base = basis(sizes, list(pnl_by_account))
    if base is None:
        return None
    known = {a: v for a, v in pnl_by_account.items() if v is not None}  # all known here
    return _q(sum((base.share(a, v) for a, v in known.items()), _ZERO))


def average_pct(pcts: Iterable[tuple[int, Decimal | None]]) -> Decimal | None:
    """Mean over accounts of the per-account sums of percents that are already of each
    account's own size (open risk); None when any is unknown or there is none."""
    sums: dict[int, Decimal] = {}
    for account_id, value in pcts:
        if value is None:
            return None
        sums[account_id] = sums.get(account_id, _ZERO) + value
    return _q(sum(sums.values(), _ZERO) / len(sums)) if sums else None


def total_r(trades: Iterable[RTrade]) -> Decimal | None:
    """Plain sum of R of the trades that have one; None when none has."""
    rs = [t.r_multiple for t in trades if t.r_multiple is not None]
    return _q(sum(rs, _ZERO)) if rs else None
