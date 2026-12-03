"""app.domain.pct_sum: every % is the SUM of the trade % of their own account (owner 2026-12-03)."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal as D  # noqa: N817

import pytest

from app.domain import pct_sum as ps
from app.domain.home_charts import ChartTrade

T0 = datetime(2026, 11, 12, 9, tzinfo=UTC)  # Thu 10:00 Brussels (CET)
SIZES: dict[int, D | None] = {1: D("10000"), 2: D("100000")}


def _t(i: int, account: int, pnl: str, r: str | None = None, minutes: int = 0) -> ChartTrade:
    return ChartTrade(
        i, account, T0 + timedelta(minutes=minutes), D(pnl), D(r) if r else None, False
    )


def _small_and_big() -> list[ChartTrade]:
    """10K: +300 (+3 %), -400 (-4 %); 100K: +5000 (+5 %), +1000 (+1 %)."""
    return [_t(1, 1, "300"), _t(2, 2, "5000", minutes=1), _t(3, 1, "-400", minutes=2),
            _t(4, 2, "1000", minutes=3)]  # fmt: skip


# --- trade % ---------------------------------------------------------------------------------


def test_trade_pct_is_of_its_own_account_size() -> None:
    assert ps.trade_pct(_t(1, 1, "-100"), SIZES) == D(-1)  # -100 / 10 000
    assert ps.trade_pct(_t(2, 2, "3000"), SIZES) == D(3)  # 3000 / 100 000


@pytest.mark.parametrize("size", [None, D(0), D(-1), D("NaN"), D("Infinity")])
def test_trade_pct_without_a_usable_size_is_none(size: D | None) -> None:
    assert not ps.usable(size)
    assert ps.trade_pct(_t(1, 1, "100"), {1: size}) is None
    assert ps.money_pct(D(100), size) is None


def test_trade_pct_of_an_unknown_account_is_none() -> None:
    assert ps.trade_pct(_t(1, 9, "100"), SIZES) is None


# --- total and running sum -------------------------------------------------------------------


def test_10k_minus_1_and_100k_plus_3_sum_to_plus_2() -> None:
    trades = [_t(1, 1, "-100"), _t(2, 2, "3000", minutes=1)]
    # -1 + 3 = +2 %: not the average +1 %, not money over sizes 2900 / 110 000 = 2.6364 %
    assert ps.total_exact(trades, SIZES) == D(2)
    assert ps.cumulative(trades, SIZES) == [D(0), D(-1), D(2)]


def test_one_account_sum_is_its_own_percent() -> None:
    trades = [_t(1, 2, "1500"), _t(2, 2, "-500", minutes=1)]
    assert ps.total_exact(trades, SIZES) == D(1)  # 1000 / 100 000


def test_running_sum_is_in_close_time_then_id_order() -> None:
    same = [_t(2, 1, "-50"), _t(1, 1, "100"), _t(3, 2, "1000", minutes=-1)]
    # order: id 3 (earlier), id 1, id 2 -> +1, +1, -0.5 -> 1, 2, 1.5
    assert ps.cumulative(same, SIZES) == [D(0), D(1), D(2), D("1.5")]


def test_cumulative_is_rounded_to_4_dp_but_the_exact_total_is_not() -> None:
    trades = [_t(1, 1, "0.33333")]  # 0.0033333 %
    assert ps.cumulative(trades, SIZES) == [D(0), D("0.0033")]
    assert ps.total_exact(trades, SIZES) == D("0.0033333")


def test_a_sizeless_account_makes_the_whole_result_unknown_never_a_partial_sum() -> None:
    trades = [_t(1, 1, "100"), _t(2, 3, "50", minutes=1)]
    sizes: dict[int, D | None] = {1: D("10000"), 3: D(0)}
    assert ps.cumulative_exact(trades, sizes) is None
    assert ps.cumulative(trades, sizes) == [None, None, None]
    assert ps.total_exact(trades, sizes) is None
    assert ps.max_drawdown_exact(trades, sizes) is None


def test_no_trade_is_zero() -> None:
    assert ps.cumulative([], SIZES) == [D(0)]
    assert ps.total_exact([], SIZES) == D(0)
    assert ps.max_drawdown_exact([], SIZES) == D(0)


# --- drawdown --------------------------------------------------------------------------------


def test_drawdowns_are_each_point_minus_the_peak_so_far() -> None:
    assert ps.drawdowns([D(0), D(3), D(8), D(4), D(5)]) == [D(0), D(0), D(0), D(-4), D(-3)]


def test_drawdown_peak_starts_at_zero() -> None:
    assert ps.drawdowns([D(-1), D(2), D(1)]) == [D(-1), D(0), D(-1)]


def test_max_drawdown_is_on_the_running_sum() -> None:
    # running sum 0, 3, 8, 4, 5 -> 8 - 4 = 4 %; money 5300 -> 4900 would be 400 / 110 000
    assert ps.max_drawdown_exact(_small_and_big(), SIZES) == D(4)
    assert ps.cumulative(_small_and_big(), SIZES)[-1] == D(5)


# --- by day ----------------------------------------------------------------------------------


def test_by_day_sums_per_brussels_close_date_and_adds_up_to_the_total() -> None:
    late = T0.replace(hour=23, minute=30)  # 00:30 Brussels on Fri the 13th
    trades = [
        _t(1, 1, "-100"),  # Thu: -1 %
        _t(2, 2, "3000", minutes=60),  # Thu: +3 %
        ChartTrade(3, 1, late, D("50"), None, False),  # Fri: +0.5 %
    ]

    days = ps.by_day(trades, SIZES)

    assert days == {date(2026, 11, 12): D("2.0000"), date(2026, 11, 13): D("0.5000")}
    total = ps.total_exact(trades, SIZES)
    assert sum(v for v in days.values() if v is not None) == total == D("2.5")


def test_by_day_marks_only_the_day_with_a_sizeless_trade_unknown() -> None:
    trades = [_t(1, 1, "100"), ChartTrade(2, 3, T0 + timedelta(days=1), D("5"), None, False)]

    days = ps.by_day(trades, {1: D("10000")})

    assert days == {date(2026, 11, 12): D("1.0000"), date(2026, 11, 13): None}


def test_by_day_of_nothing_is_empty() -> None:
    assert ps.by_day([], SIZES) == {}


# --- sums of percents already of their own account -------------------------------------------


def test_sum_pcts_adds_every_value() -> None:
    assert ps.sum_pcts([D(1), D(1), D("0.5")]) == D("2.5")  # not the per-account average


def test_sum_pcts_is_none_when_any_is_unknown_and_zero_for_none() -> None:
    assert ps.sum_pcts([D(1), None]) is None
    assert ps.sum_pcts([]) == D(0)


def test_sum_pcts_is_rounded_to_4_dp() -> None:
    assert ps.sum_pcts([D("0.33333"), D("0.33333")]) == D("0.6667")


# --- R ---------------------------------------------------------------------------------------


def test_total_r_is_the_plain_sum_of_the_trades_with_r() -> None:
    trades = [_t(1, 1, "200", "2"), _t(2, 2, "50"), _t(3, 2, "-500", "-0.5")]
    assert ps.total_r(trades) == D("1.5")  # 2 - 0.5; the trade without R is left out


def test_total_r_without_any_r_is_none() -> None:
    assert ps.total_r([_t(1, 1, "200")]) is None
    assert ps.total_r([]) is None


def test_cumulative_r_runs_in_order_and_a_trade_without_r_adds_zero() -> None:
    trades = [_t(3, 2, "-500", "-0.5", minutes=2), _t(1, 1, "200", "2"), _t(2, 2, "50", minutes=1)]
    assert ps.cumulative_r(trades) == [D(0), D(2), D(2), D("1.5")]


def test_cumulative_r_of_nothing_is_zero() -> None:
    assert ps.cumulative_r([]) == [D(0)]
