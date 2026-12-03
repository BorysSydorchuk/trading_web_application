"""app.domain.equal_weight: each account counts the same (owner 2026-11-27)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal as D  # noqa: N817

from app.domain import equal_weight as ew
from app.domain.home_charts import ChartTrade

T0 = datetime(2026, 11, 12, 9, tzinfo=UTC)
SIZES = {1: D("10000"), 2: D("100000")}


def _t(i: int, account: int, pnl: str, r: str | None = None, minutes: int = 0) -> ChartTrade:
    return ChartTrade(
        i, account, T0 + timedelta(minutes=minutes), D(pnl), D(r) if r else None, False
    )


def test_same_percent_on_two_sizes_is_that_percent() -> None:
    trades = [_t(1, 1, "200"), _t(2, 2, "2000", minutes=1)]
    base = ew.basis(SIZES, [1, 2])
    assert ew.cumulative(trades, base) == [D("0"), D("1.0000"), D("2.0000")]
    assert list(ew.by_day(trades, SIZES).values()) == [D("2.0000")]


def test_one_account_is_its_own_percent() -> None:
    trades = [_t(1, 2, "1500")]
    assert ew.cumulative(trades, ew.basis(SIZES, [2]))[-1] == D("1.5000")


def test_missing_size_gives_no_percent() -> None:
    assert ew.basis({1: D("10000"), 2: D("0")}, [1, 2]) is None
    assert ew.basis({1: D("10000")}, [1, 3]) is None
    assert ew.cumulative([_t(1, 1, "5")], None) == [None, None]
    assert list(ew.by_day([_t(1, 1, "5")], {}).values()) == [None]


def test_no_counted_account_is_zero() -> None:
    assert ew.cumulative([], ew.basis(SIZES, [])) == [D("0")]


def test_average_of_open_pnl() -> None:
    assert ew.average({1: D("-100"), 2: D("3000")}, SIZES) == D("1.0000")
    assert ew.average({1: None, 2: D("3000")}, SIZES) is None
    assert ew.average({}, SIZES) is None


def test_total_r_is_a_plain_sum() -> None:
    assert ew.total_r([_t(1, 1, "1", "2.0"), _t(2, 2, "1", "-0.5"), _t(3, 1, "1")]) == D("1.5000")
    assert ew.total_r([_t(1, 1, "1")]) is None


def test_total_is_the_last_point_of_the_curve_and_the_average() -> None:
    trades = [_t(1, 1, "-100"), _t(2, 2, "3000", minutes=1)]
    base = ew.traded_basis(SIZES, trades)
    assert base is not None
    assert ew.total_exact(trades, base) == ew.cumulative_exact(trades, base)[-1] == D("1")
    assert ew.total_exact(trades, None) is None
    assert ew.max_drawdown_exact(trades, None) is None


def test_traded_basis_counts_every_account_and_is_none_without_trades() -> None:
    base = ew.traded_basis(SIZES, [_t(1, 1, "100"), _t(2, 2, "0")])
    assert base is not None
    assert set(base.sizes) == {1, 2}
    assert ew.traded_basis(SIZES, []) is None
    assert ew.traded_basis({1: D("10000")}, [_t(1, 1, "1"), _t(2, 2, "1")]) is None


def test_drawdowns_start_from_zero() -> None:
    assert ew.drawdowns([D("0"), D("-1"), D("2"), D("0.5")]) == [D("0"), D("-1"), D("0"), D("-1.5")]


def test_open_risk_is_summed_per_account_then_averaged() -> None:
    assert ew.average_pct([(1, D("1")), (1, D("0.5")), (2, D("0.5"))]) == D("1.0000")
    assert ew.average_pct([(1, D("1")), (2, None)]) is None
    assert ew.average_pct([]) is None


def test_each_day_averages_only_the_accounts_that_traded_that_day() -> None:
    """PM 2026-12-03: three accounts in the range, one trades on Thursday at -1.1 % -> the
    Thursday bar is -1.1 %, not -1.1 / 3."""
    sizes = {1: D("10000"), 2: D("100000"), 3: D("10000")}
    day = timedelta(days=1)
    trades = [
        _t(1, 1, "300"),
        _t(2, 2, "-2000", minutes=1),
        _t(3, 3, "-110", minutes=int(2 * day.total_seconds() // 60)),
    ]
    by_day = ew.by_day(trades, sizes)
    assert list(by_day.values()) == [D("0.5000"), D("-1.1000")]  # (3 - 2) / 2, then alone


def test_a_day_with_a_sizeless_account_has_no_percent_other_days_keep_theirs() -> None:
    sizes = {1: D("10000"), 2: D("0")}
    trades = [_t(1, 1, "100"), _t(2, 2, "50", minutes=24 * 60)]
    assert list(ew.by_day(trades, sizes).values()) == [D("1.0000"), None]
