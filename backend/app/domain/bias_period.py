"""Which period a new bias note is for, from the moment it is written (owner 2026-12-07).

The trading week ends Friday 16:00 Brussels. A bias written after that close is for the next
trading period:

- weekly: Friday 16:00 .. Sunday 23:59 -> next week's Monday; otherwise this week's Monday.
- daily (pre_london / pre_ny): Friday after 16:00, Saturday, Sunday -> next Monday; otherwise
  that day.
- monthly: after the month's last trading session (its last weekday, 16:00) -> next month's
  1st; otherwise this month's 1st.

Pure: the caller passes an aware UTC instant; Brussels local time (DST included) via zoneinfo.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta

from app.domain.bias_alignment import month_start, week_start
from app.domain.sessions import DEFAULT_TZ, to_local
from app.models.enums import BiasKind

SESSION_CLOSE = time(16, 0)  # last trading session of the week / month ends (Brussels)
FRIDAY = 4
SATURDAY = 5


@dataclass(frozen=True, slots=True)
class PeriodChoice:
    previous: date
    target: date
    next: date


def _after_week_close(local: datetime) -> bool:
    weekday = local.weekday()
    return weekday >= SATURDAY or (weekday == FRIDAY and local.time() >= SESSION_CLOSE)


def _next_month(first: date) -> date:
    return (first + timedelta(days=32)).replace(day=1)


def _last_weekday_of_month(day: date) -> date:
    last = _next_month(month_start(day)) - timedelta(days=1)
    while last.weekday() >= SATURDAY:
        last -= timedelta(days=1)
    return last


def target_period(kind: BiasKind, now: datetime, tz: str = DEFAULT_TZ) -> date:
    """Stored period_date (day / Monday / 1st) a bias written at ``now`` belongs to."""
    local = to_local(now, tz).replace(tzinfo=None)
    today = local.date()
    if kind is BiasKind.MONTHLY:
        last = _last_weekday_of_month(today)
        closed = today > last or (today == last and local.time() >= SESSION_CLOSE)
        return _next_month(month_start(today)) if closed else month_start(today)
    if kind is BiasKind.WEEKLY:
        monday = week_start(today)
        return monday + timedelta(days=7) if _after_week_close(local) else monday
    if _after_week_close(local):
        return week_start(today) + timedelta(days=7)
    return today


def shift_period(kind: BiasKind, period_date: date, steps: int) -> date:
    """The period ``steps`` periods away; a daily period moves by trading days (Mon-Fri)."""
    if kind is BiasKind.MONTHLY:
        month_index = period_date.year * 12 + period_date.month - 1 + steps
        return date(month_index // 12, month_index % 12 + 1, 1)
    if kind is BiasKind.WEEKLY:
        return period_date + timedelta(days=7 * steps)
    day = period_date
    step = 1 if steps > 0 else -1
    for _ in range(abs(steps)):
        day += timedelta(days=step)
        while day.weekday() >= SATURDAY:
            day += timedelta(days=step)
    return day


def period_choice(kind: BiasKind, now: datetime, tz: str = DEFAULT_TZ) -> PeriodChoice:
    """Target period of a bias written at ``now`` with the one before and after it."""
    target = target_period(kind, now, tz)
    return PeriodChoice(shift_period(kind, target, -1), target, shift_period(kind, target, 1))
