"""Target period of a new bias note (owner 2026-12-07): Friday 16:00 Brussels close, DST."""

from __future__ import annotations

from datetime import UTC, date, datetime

import pytest

from app.domain.bias_period import PeriodChoice, period_choice, shift_period, target_period
from app.models.enums import BiasKind

DAILY = (BiasKind.PRE_LONDON, BiasKind.PRE_NY)


def utc(y: int, mo: int, d: int, h: int, mi: int = 0) -> datetime:
    return datetime(y, mo, d, h, mi, tzinfo=UTC)


# December 2026 is CET (UTC+1): Fri 04.12, Sat 05.12, Sun 06.12, Mon 07.12.
WEEKLY_CASES = [
    ("Mon 00:00", utc(2026, 12, 6, 23, 0), date(2026, 12, 7)),
    ("Wed 12:00", utc(2026, 12, 2, 11), date(2026, 11, 30)),
    ("Fri 15:59", utc(2026, 12, 4, 14, 59), date(2026, 11, 30)),
    ("Fri 16:00", utc(2026, 12, 4, 15, 0), date(2026, 12, 7)),
    ("Sat 10:00", utc(2026, 12, 5, 9), date(2026, 12, 7)),
    ("Sun 23:59", utc(2026, 12, 6, 22, 59), date(2026, 12, 7)),
    # Summer time (CEST, UTC+2): 14:30 UTC is 16:30 local, after the close.
    ("CEST Fri 15:59", utc(2027, 4, 2, 13, 59), date(2027, 3, 29)),
    ("CEST Fri 16:30", utc(2027, 4, 2, 14, 30), date(2027, 4, 5)),
    # DST starts Sun 28.03.2027: 23:59 CEST = 21:59 UTC; Mon 00:00 CEST = Sun 22:00 UTC.
    ("DST start Sun 23:59", utc(2027, 3, 28, 21, 59), date(2027, 3, 29)),
    ("DST start Mon 00:00", utc(2027, 3, 28, 22, 0), date(2027, 3, 29)),
    # DST ends Sun 25.10.2026: 23:59 CET = 22:59 UTC; Mon 00:00 CET = 23:00 UTC.
    ("DST end Sun 23:59", utc(2026, 10, 25, 22, 59), date(2026, 10, 26)),
    ("DST end Mon 00:00", utc(2026, 10, 25, 23, 0), date(2026, 10, 26)),
]


@pytest.mark.parametrize(
    ("label", "now", "expected"), WEEKLY_CASES, ids=[c[0] for c in WEEKLY_CASES]
)
def test_weekly_target(label: str, now: datetime, expected: date) -> None:
    assert target_period(BiasKind.WEEKLY, now) == expected


DAILY_CASES = [
    ("Mon 00:00", utc(2026, 12, 6, 23, 0), date(2026, 12, 7)),
    ("Thu 18:00 stays that day", utc(2026, 12, 3, 17), date(2026, 12, 3)),
    ("Fri 15:59", utc(2026, 12, 4, 14, 59), date(2026, 12, 4)),
    ("Fri 16:00", utc(2026, 12, 4, 15, 0), date(2026, 12, 7)),
    ("Sat", utc(2026, 12, 5, 12), date(2026, 12, 7)),
    ("Sun 23:59", utc(2026, 12, 6, 22, 59), date(2026, 12, 7)),
    ("CEST Fri 16:30", utc(2027, 4, 2, 14, 30), date(2027, 4, 5)),
]


@pytest.mark.parametrize("kind", DAILY)
@pytest.mark.parametrize(("label", "now", "expected"), DAILY_CASES, ids=[c[0] for c in DAILY_CASES])
def test_daily_target(kind: BiasKind, label: str, now: datetime, expected: date) -> None:
    assert target_period(kind, now) == expected


MONTHLY_CASES = [
    ("mid-month", utc(2026, 12, 7, 9), date(2026, 12, 1)),
    # November 2026 ends on Monday 30.11 (CET).
    ("weekday end 15:59", utc(2026, 11, 30, 14, 59), date(2026, 11, 1)),
    ("weekday end 16:00", utc(2026, 11, 30, 15, 0), date(2026, 12, 1)),
    # January 2027 ends on Sunday 31.01; the last session is Friday 29.01.
    ("weekend end Fri 15:59", utc(2027, 1, 29, 14, 59), date(2027, 1, 1)),
    ("weekend end Fri 16:00", utc(2027, 1, 29, 15, 0), date(2027, 2, 1)),
    ("weekend end Sat", utc(2027, 1, 30, 10), date(2027, 2, 1)),
    ("weekend end Sun 23:59", utc(2027, 1, 31, 22, 59), date(2027, 2, 1)),
    ("next month Mon 00:00", utc(2027, 1, 31, 23, 0), date(2027, 2, 1)),
    # October 2026 ends on Saturday 31.10, after DST ended (25.10): Fri 30.10 16:00 CET = 15:00 UTC.
    ("DST month end Fri 15:59", utc(2026, 10, 30, 14, 59), date(2026, 10, 1)),
    ("DST month end Fri 16:00", utc(2026, 10, 30, 15, 0), date(2026, 11, 1)),
    # December -> January rolls the year.
    ("year end Thu 16:00", utc(2026, 12, 31, 15, 0), date(2027, 1, 1)),
]


@pytest.mark.parametrize(
    ("label", "now", "expected"), MONTHLY_CASES, ids=[c[0] for c in MONTHLY_CASES]
)
def test_monthly_target(label: str, now: datetime, expected: date) -> None:
    assert target_period(BiasKind.MONTHLY, now) == expected


def test_naive_datetime_is_rejected() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        target_period(BiasKind.WEEKLY, datetime(2026, 12, 4, 16))  # noqa: DTZ001


@pytest.mark.parametrize(
    ("kind", "start", "steps", "expected"),
    [
        (BiasKind.PRE_LONDON, date(2026, 12, 7), -1, date(2026, 12, 4)),  # Mon -> Fri
        (BiasKind.PRE_NY, date(2026, 12, 4), 1, date(2026, 12, 7)),  # Fri -> Mon
        (BiasKind.PRE_NY, date(2026, 12, 2), 1, date(2026, 12, 3)),
        (BiasKind.PRE_NY, date(2026, 12, 2), 0, date(2026, 12, 2)),
        (BiasKind.WEEKLY, date(2026, 12, 7), -1, date(2026, 11, 30)),
        (BiasKind.WEEKLY, date(2026, 12, 28), 1, date(2027, 1, 4)),
        (BiasKind.MONTHLY, date(2026, 12, 1), 1, date(2027, 1, 1)),
        (BiasKind.MONTHLY, date(2027, 1, 1), -1, date(2026, 12, 1)),
    ],
)
def test_shift_period(kind: BiasKind, start: date, steps: int, expected: date) -> None:
    assert shift_period(kind, start, steps) == expected


def test_period_choice_on_saturday() -> None:
    now = utc(2026, 12, 5, 10)
    assert period_choice(BiasKind.WEEKLY, now) == PeriodChoice(
        date(2026, 11, 30), date(2026, 12, 7), date(2026, 12, 14)
    )
    assert period_choice(BiasKind.PRE_LONDON, now) == PeriodChoice(
        date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8)
    )
    assert period_choice(BiasKind.MONTHLY, now) == PeriodChoice(
        date(2026, 11, 1), date(2026, 12, 1), date(2027, 1, 1)
    )
