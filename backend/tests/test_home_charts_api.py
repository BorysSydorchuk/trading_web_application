"""M8-14: GET /api/dashboard/charts (Home charts)."""

# ruff: noqa: F811  (pytest fixtures imported from test_trade_exclusion)
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Account, Trade
from tests.test_trade_exclusion import (  # noqa: F401 (fixtures)
    TODAY,
    WED,
    _clean,
    _now,
    account,
    closed,
    digest,
    exclude,
    ok,
    session,
    week,
)
from tests.test_trades_api import add_account

WEEK_FROM, WEEK_TO = "2026-11-09", "2026-11-15"


def charts(client: TestClient, **params: Any) -> dict[str, Any]:
    query = {"from": WEEK_FROM, "to": WEEK_TO} | params
    return ok(client.get("/api/dashboard/charts", params=query))


def test_equity_and_daily_pnl_match_the_digest_strategy_numbers(
    client: TestClient, week: dict[str, Trade]
) -> None:
    ok(exclude(client, week["test"].id))  # as if it did not happen (PM 2026-12-03)

    data = charts(client)
    combined = digest(client)["combined"]["metrics"]

    assert data["equity"][-1]["cum_pnl"] == combined["net_pnl"]["value"] == "100.00"
    assert data["equity"][-1]["cum_pct"] == combined["net_pnl_pct"]["value"] == "1.0000"
    assert data["equity"][0]["cum_pnl"] == "0.00"
    assert [(d["day"], d["net_pnl"], d["pct"], d["trades"]) for d in data["daily"]] == [
        ("2026-11-12", "100.00", "1.0000", 2),
    ]
    assert (data["currency"], data["trades"], data["rolling_window"]) == ("USD", 2, 20)


def test_rolling_skips_excluded_trades(client: TestClient, week: dict[str, Trade]) -> None:
    ok(exclude(client, week["test"].id))

    rolling = charts(client)["rolling"]

    assert [p["n"] for p in rolling] == [1, 2]  # the two strategy trades only
    assert rolling[-1]["win_rate"] == "50.0000"
    assert rolling[-1]["avg_r"] == "0.5000"


def test_the_rolling_window_reaches_back_before_the_range(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    closed(session, account, WED - timedelta(days=10), "300.00", "3.0")  # outside the range

    rolling = charts(client)["rolling"]

    assert [p["n"] for p in rolling] == [2, 3, 4]  # the older trade is in every window
    assert len(charts(client)["daily"]) == 2


def test_one_account_and_percent_of_its_size(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    other = add_account(session, "Beta", 2, reference_balance="5000.00")
    closed(session, other, TODAY, "-25.00", "-0.25")

    beta = charts(client, account_id=other.id)

    assert beta["equity"][-1]["cum_pnl"] == "-25.00"
    assert beta["equity"][-1]["cum_pct"] == "-0.5000"


def test_empty_range_and_errors(client: TestClient, account: Account) -> None:
    empty = charts(client)
    assert (empty["trades"], empty["daily"], empty["rolling"]) == (0, [], [])
    assert empty["equity"] == [
        {"time": "2026-11-08T23:00:00Z", "cum_pnl": "0.00", "cum_pct": "0.0000", "cum_r": "0.0000"}
    ]
    assert (empty["total_pct"], empty["total_r"]) == ("0.0000", None)
    assert "accounts_counted" not in empty

    bad = client.get("/api/dashboard/charts", params={"from": WEEK_TO, "to": WEEK_FROM})
    assert bad.status_code == 422
    missing = client.get(
        "/api/dashboard/charts", params={"from": WEEK_FROM, "to": WEEK_TO, "account_id": 999}
    )
    assert missing.status_code == 404


def test_archived_accounts_stay_in_the_period(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    """Owner decision R-05 (2026-12-10): archiving never removes trades from a period."""
    before = charts(client)
    account.status = "archived"
    session.commit()

    assert charts(client) == before
    assert charts(client, account_id=account.id)["trades"] == before["trades"]


# --- review fixes ----------------------------------------------------------------------------


def test_all_accounts_in_two_currencies_are_refused_like_the_digest(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    euro = add_account(session, "Euro", 3)
    euro.currency = "EUR"
    session.commit()
    closed(session, euro, TODAY, "10.00", "0.1")

    response = client.get("/api/dashboard/charts", params={"from": WEEK_FROM, "to": WEEK_TO})

    assert response.status_code == 409
    assert response.json()["error"]["code"] == "mixed_currency"
    assert charts(client, account_id=euro.id)["currency"] == "EUR"  # one account works


@pytest.mark.parametrize("size", ["0", "NaN"])
def test_a_traded_account_without_a_usable_size_gives_no_percent(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade], size: str
) -> None:
    other = add_account(session, "Beta", 2, reference_balance=Decimal(size))
    closed(session, other, TODAY, "-25.00", "-0.25")

    data = charts(client)

    assert data["equity"][-1]["cum_pct"] is None
    assert data["equity"][-1]["cum_pnl"] == "25.00"


@pytest.mark.parametrize(("start", "end"), [("0001-01-01", WEEK_TO), (WEEK_FROM, "9999-12-31")])
def test_dates_outside_the_supported_window_are_422(
    client: TestClient, account: Account, start: str, end: str
) -> None:
    response = client.get("/api/dashboard/charts", params={"from": start, "to": end})
    assert response.status_code == 422


def test_a_range_across_the_dst_change_uses_brussels_midnights(
    client: TestClient, session: Session, account: Account
) -> None:
    # Brussels leaves summer time on Sun 2026-10-25 (03:00 -> 02:00).
    closed(session, account, datetime(2026, 10, 25, 22, 30, tzinfo=UTC), "10.00", "0.1")
    closed(session, account, datetime(2026, 10, 25, 23, 30, tzinfo=UTC), "20.00", "0.2")  # 26.10

    data = charts(client, **{"from": "2026-10-25", "to": "2026-10-25"})

    assert data["trades"] == 1  # 25.10 22:30 UTC = 23:30 Brussels (winter time)
    assert data["equity"][0]["time"] == "2026-10-24T22:00:00Z"  # 00:00 summer time


# --- M8-10b fixes: one period P&L / % definition (PM 2026-11-20) -----------------------------


def monthly_digest(client: TestClient) -> dict[str, Any]:
    response = client.post("/api/digests", json={"kind": "monthly", "date": "2026-11-01"})
    assert response.status_code in (200, 201), response.text
    metrics: dict[str, Any] = response.json()["metrics"]
    return metrics


def test_home_month_equals_the_digest_month_for_the_same_selection(
    client: TestClient, session: Session
) -> None:
    """November: strategy trades on two accounts, the third has only an excluded trade."""
    size = {"reference_balance": Decimal("10000.00")}
    one, two, three = (add_account(session, f"Acc {n}", n, **size) for n in (1, 2, 3))
    closed(session, one, WED, "1000.00", "2.0")
    closed(session, two, TODAY, "457.57", "1.0")
    closed(session, three, TODAY, "-13.95", "-0.2", excluded_from_stats=True,
           excluded_reason="test", excluded_at=TODAY)  # fmt: skip

    metrics = monthly_digest(client)
    month = {"from": "2026-11-01", "to": "2026-11-30"}
    every = charts(client, **month)
    only_one = charts(client, account_id=one.id, **month)

    combined = metrics["combined"]["metrics"]
    assert combined["net_pnl"]["value"] == "1457.57"  # strategy money
    # 1000 / 10000 = 10 % + 457.57 / 10000 = 4.5757 % = 14.5757 %; not the third's -0.1395 %
    assert combined["net_pnl_pct"]["value"] == "14.5757"
    last = every["equity"][-1]
    assert (last["cum_pnl"], last["cum_pct"], last["cum_r"]) == ("1457.57", "14.5757", "3.0000")
    assert (every["total_pct"], every["total_r"]) == ("14.5757", "3.0000")
    [block] = [b for b in metrics["by_account"] if b["account_id"] == one.id]
    last_one = only_one["equity"][-1]
    assert (
        (last_one["cum_pnl"], last_one["cum_pct"])
        == (
            block["metrics"]["net_pnl"]["value"],
            block["metrics"]["net_pnl_pct"]["value"],
        )
        == ("1000.00", "10.0000")
    )


# --- «Головна» %-only: the sum of the trade % (owner decision 2026-12-03) --------------------


def test_10k_and_100k_accounts_with_the_same_percent_add_up(
    client: TestClient, session: Session
) -> None:
    small = add_account(session, "10K", 11, reference_balance=Decimal("10000.00"))
    big = add_account(session, "100K", 12, reference_balance=Decimal("100000.00"))
    closed(session, small, TODAY, "200.00", "2.0")  # +2 %
    closed(session, big, TODAY + timedelta(minutes=5), "2000.00", "1.5")  # +2 %

    data = charts(client)

    assert data["total_pct"] == "4.0000"  # 2 + 2
    assert [p["cum_pct"] for p in data["equity"]] == ["0.0000", "2.0000", "4.0000"]
    assert [d["pct"] for d in data["daily"]] == ["4.0000"]
    assert data["total_r"] == "3.5000"  # plain sum
    assert [p["cum_r"] for p in data["equity"]] == ["0.0000", "2.0000", "3.5000"]


def test_the_sum_is_not_money_over_sizes(client: TestClient, session: Session) -> None:
    small = add_account(session, "10K", 11, reference_balance=Decimal("10000.00"))
    big = add_account(session, "100K", 12, reference_balance=Decimal("100000.00"))
    closed(session, small, TODAY, "-100.00", "-1.0")  # -1 %
    closed(session, big, TODAY + timedelta(minutes=5), "3000.00", "3.0")  # +3 %

    data = charts(client)

    # -1 + 3 = +2 %: not the average +1 %, not 2900 / 110000 = 2.6364 %
    assert data["total_pct"] == "2.0000"
    one = charts(client, account_id=small.id)
    assert one["total_pct"] == "-1.0000"


def test_a_day_bar_and_the_today_kpi_sum_only_that_days_counted_trades(
    client: TestClient, session: Session
) -> None:
    """PM 2026-12-03 regression, under the sum rule: three accounts traded this week, only one
    today (-1.1 %): the «Сьогодні» KPI and today's «P&L по днях» bar are both -1.1 %, never
    diluted by the other accounts. An excluded trade today does not count. The day bars add up
    to the week total."""
    size = {"reference_balance": Decimal("10000.00")}
    one, two, three = (add_account(session, f"Acc {n}", n, **size) for n in (1, 2, 3))
    closed(session, one, WED, "300.00", "1.0")
    closed(session, two, WED, "-200.00", "-1.0")
    closed(session, three, TODAY, "-110.00", "-1.1")
    closed(session, one, TODAY, "-50.00", "-0.5", excluded_from_stats=True,
           excluded_reason="test", excluded_at=TODAY)  # fmt: skip

    data = charts(client)
    kpi = ok(client.get("/api/home"))["kpis"]["today"]

    days = {d["day"]: (d["pct"], d["trades"]) for d in data["daily"]}
    # Wed: +3 % - 2 % = +1 %; today: -1.1 % (the excluded -0.5 % is out)
    assert days == {"2026-11-11": ("1.0000", 2), "2026-11-12": ("-1.1000", 1)}
    assert (kpi["pct"], kpi["trades"]) == ("-1.1000", 1)
    # the week: 3 - 2 - 1.1 = -0.1 %, the same as 1 + (-1.1) from the day bars
    assert data["total_pct"] == "-0.1000"
    assert sum(Decimal(d["pct"]) for d in data["daily"]) == Decimal(data["total_pct"])


def test_golden_week_three_accounts_sum_days_add_up_and_r_view(
    client: TestClient, session: Session
) -> None:
    """Owner 2026-12-03 golden case, the week 30.11-06.12: Key 100k +1.77 %, FN Stellar Funded
    +2.32 %, FN Stellar Funded 2 -1.07 % -> the week +3.02 % (never the average 1.01 %). The day
    bars add up to the week; the R view is the sum of the same trades' R."""
    key = add_account(session, "Key 100k", 21, reference_balance=Decimal("100000.00"))
    fn1 = add_account(session, "FN Stellar Funded", 22, reference_balance=Decimal("10000.00"))
    fn2 = add_account(session, "FN Stellar Funded 2", 23, reference_balance=Decimal("10000.00"))
    day = datetime(2026, 11, 30, 9, tzinfo=UTC)
    closed(session, key, day, "3985.00", "2.0")  # +3.985 %
    closed(session, key, day + timedelta(days=1), "-964.50", "-1.0")  # -0.9645 %
    closed(session, key, day + timedelta(days=2), "-1250.50", "-1.0")  # -1.2505 %
    closed(session, fn1, day + timedelta(days=2, hours=1), "232.00", "1.5")  # +2.32 %
    closed(session, fn2, day + timedelta(days=3), "-107.00", "-1.0")  # -1.07 %
    closed(session, fn2, day + timedelta(days=3, hours=1), "0.00", None)  # no R: adds 0R

    data = charts(client, **{"from": "2026-11-30", "to": "2026-12-06"})

    # Key 3.985 - 0.9645 - 1.2505 = 1.77; + 2.32 - 1.07 = 3.02
    assert data["total_pct"] == data["equity"][-1]["cum_pct"] == "3.0200"
    days = [d["pct"] for d in data["daily"]]
    assert days == ["3.9850", "-0.9645", "1.0695", "-1.0700"]
    assert sum(Decimal(d) for d in days) == Decimal(data["total_pct"])
    assert data["total_r"] == data["equity"][-1]["cum_r"] == "0.5000"  # 2 - 1 - 1 + 1.5 - 1
    assert [p["cum_r"] for p in data["equity"]] == [
        "0.0000", "2.0000", "1.0000", "0.0000", "1.5000", "0.5000", "0.5000",
    ]  # fmt: skip
    assert "accounts_counted" not in data


def test_no_trade_and_an_account_without_a_size_gives_no_percent_as_home(
    client: TestClient, session: Session
) -> None:
    add_account(session, "Sized", 31, reference_balance=Decimal("10000.00"))
    add_account(session, "Sizeless", 32, reference_balance=Decimal("0"))

    data = charts(client)
    kpis = ok(client.get("/api/home"))["kpis"]

    assert data["total_pct"] is None
    assert kpis["drawdown"]["pct"] is None
