"""The one definition of "%" in every statistic (owner decision 2026-12-03). Pure, Decimal.

Every trade is independent (no copy trades across accounts), so P&L % is additive:

    trade %  = trade net P&L / its own account's size (``reference_balance``) x 100
    period % = the SUM of the trade % of the period's trades (any accounts)

One account: the sum of its trades' % = its P&L %. All accounts: the same sum over every
account; days add up to the week, weeks to the month. Nothing is averaged across accounts.
A curve is the running sum; a drawdown is measured on that running sum. A trade whose account
has no usable size makes the whole result unknown (None), never a partial sum.

Callers pass the trades of the statistics only (an M8-01 excluded trade is as if it did not
happen), except where a line says it reconciles with the accounts («Разом по рахунках (з
виключеними)»). R is the plain sum of the trades' R (``total_r`` / ``cumulative_r``).
Personal and firm limits are per account and do not use this module.

Home, the Home charts and the digests all use this module, so they cannot diverge. The
``*_exact`` results are unrounded (the digest edge quantizes); the others are 4 dp.
Supersedes ``equal_weight`` (2026-11-27 / 2026-12-01, deleted).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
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


class TimedRTrade(Protocol):
    @property
    def id(self) -> int: ...
    @property
    def close_time(self) -> datetime: ...
    @property
    def r_multiple(self) -> Decimal | None: ...


def _q(value: Decimal) -> Decimal:
    return value.quantize(_STEP, rounding=ROUND_HALF_UP)


def usable(size: Decimal | None) -> bool:
    return size is not None and size.is_finite() and size > 0


def money_pct(pnl: Decimal, size: Decimal | None) -> Decimal | None:
    """``pnl`` in % of ``size``, unrounded; None without a usable size."""
    if size is None or not usable(size):
        return None
    return pnl * _HUNDRED / size


def trade_pct(trade: PctTrade, sizes: Mapping[int, Decimal | None]) -> Decimal | None:
    """One trade's result in % of its own account's size, unrounded; None without a size."""
    return money_pct(trade.net_pnl, sizes.get(trade.account_id))


def ordered[T: PctTrade](trades: Iterable[T]) -> list[T]:
    return sorted(trades, key=lambda t: (t.close_time, t.id))


def cumulative_exact(
    trades: Iterable[PctTrade], sizes: Mapping[int, Decimal | None]
) -> list[Decimal] | None:
    """Running sum of the trade %, unrounded: 0 first, then one value per trade in
    (close_time, id) order; None when a trade's account has no usable size."""
    out = [_ZERO]
    for t in ordered(trades):
        pct = trade_pct(t, sizes)
        if pct is None:
            return None
        out.append(out[-1] + pct)
    return out


def cumulative(
    trades: Iterable[PctTrade], sizes: Mapping[int, Decimal | None]
) -> list[Decimal | None]:
    """Running sum (4 dp); all None when a trade's account has no usable size."""
    items = list(trades)
    exact = cumulative_exact(items, sizes)
    if exact is None:
        return [None] * (len(items) + 1)
    return [_q(value) for value in exact]


def total_exact(trades: Iterable[PctTrade], sizes: Mapping[int, Decimal | None]) -> Decimal | None:
    """Sum of the trade %, unrounded; None when a trade's account has no usable size."""
    exact = cumulative_exact(trades, sizes)
    return None if exact is None else exact[-1]


def drawdowns(curve: Iterable[Decimal]) -> list[Decimal]:
    """Each point of a running % curve minus the peak so far (<= 0; the peak starts at 0)."""
    peak = _ZERO
    out: list[Decimal] = []
    for value in curve:
        peak = max(peak, value)
        out.append(value - peak)
    return out


def max_drawdown_exact(
    trades: Iterable[PctTrade], sizes: Mapping[int, Decimal | None]
) -> Decimal | None:
    """Largest peak-to-trough fall (>= 0) of the running sum; None when unknown."""
    exact = cumulative_exact(trades, sizes)
    return None if exact is None else abs(min(drawdowns(exact)))


def by_day(
    trades: Iterable[PctTrade], sizes: Mapping[int, Decimal | None]
) -> dict[date, Decimal | None]:
    """Sum of the trade % per Brussels close date (4 dp); a day with a trade of an account
    without a usable size is None. The days add up to the range total (up to 4 dp rounding)."""
    days: dict[date, Decimal] = {}
    unknown: set[date] = set()
    for t in ordered(trades):
        day = to_local(t.close_time).date()
        pct = trade_pct(t, sizes)
        if pct is None:
            unknown.add(day)
        days[day] = days.get(day, _ZERO) + (pct or _ZERO)
    return {day: None if day in unknown else _q(value) for day, value in days.items()}


def sum_pcts(pcts: Iterable[Decimal | None]) -> Decimal | None:
    """Sum of percents that are already of each own account's size (open P&L, open risk),
    4 dp; None when any is unknown; 0 for none."""
    total = _ZERO
    for value in pcts:
        if value is None:
            return None
        total += value
    return _q(total)


def total_r(trades: Iterable[RTrade]) -> Decimal | None:
    """Plain sum of R of the trades that have one; None when none has."""
    rs = [t.r_multiple for t in trades if t.r_multiple is not None]
    return _q(sum(rs, _ZERO)) if rs else None


def cumulative_r(trades: Iterable[TimedRTrade]) -> list[Decimal]:
    """Running sum of R (4 dp): 0 first, then one value per trade in (close_time, id) order; a
    trade without R adds 0."""
    out = [_ZERO]
    for t in sorted(trades, key=lambda t: (t.close_time, t.id)):
        out.append(out[-1] + (t.r_multiple or _ZERO))
    return [_q(value) for value in out]
