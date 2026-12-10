# ruff: noqa: F811  (pytest fixtures imported from test_digests_api)
"""Owner decision 2026-12-03: every trade % is of its own account's size; «all accounts» is the
sum of the trade percents (never an average, never money over the summed sizes). A 10K and a
100K account, through every API that shows a percent."""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal as D  # noqa: N817
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Account, Digest, Trade
from app.services.digest_snapshot import PCT_BASIS, without_legacy_pct
from app.services.digests import recompute_all
from app.services.risk_base import recompute_account
from tests.test_digests_api import (  # noqa: F401  (fixtures are used by name)
    MONTH,
    WEEK,
    _clean,
    closed,
    digest,
    session,
    set_now,
)
from tests.test_trades_api import add_account

TUESDAY = datetime(2026, 11, 10, 10, tzinfo=UTC)
TODAY = datetime(2026, 11, 14, 9, tzinfo=UTC)


@pytest.fixture
def pair(session: Session, set_now: Callable[[datetime], None]) -> tuple[Account, Account]:
    small = add_account(session, "10K", 11, reference_balance=D("10000.00"))
    big = add_account(session, "100K", 12, reference_balance=D("100000.00"))
    return small, big


@pytest.fixture
def two_trades(session: Session, pair: tuple[Account, Account]) -> tuple[Trade, Trade]:
    """10K: -100 = -1 %, -1R. 100K: +3000 = +3 %, +3R. Sum +2 %; by money 2.6364 %."""
    small, big = pair
    return (
        closed(session, small, TUESDAY, "-100.00", "-1.0"),
        closed(session, big, TUESDAY.replace(hour=11), "3000.00", "3.0"),
    )


def test_digest_and_home_show_the_sum_everywhere(
    client: TestClient, two_trades: tuple[Trade, Trade]
) -> None:
    metrics = digest(client)["metrics"]
    home = client.get("/api/dashboard/charts", params={"from": WEEK, "to": "2026-11-15"}).json()
    [row] = client.get("/api/digests", params={"kind": "weekly"}).json()["items"]

    m = metrics["combined"]["metrics"]
    assert m["net_pnl_pct"]["value"] == "2.0000"  # -1 + 3
    assert m["total_r"]["value"] == "2.0000"
    assert m["max_drawdown_pct"]["value"] == "1.0000"  # the running sum: 0, -1, 2
    assert metrics["account_pct"] == {"accounts": 2, "sum_pct": "2.0000"}
    assert metrics["excluded"]["account_net_pnl_pct"] == "2.0000"
    assert row["net_pnl_pct"] == "2.0000"
    assert home["total_pct"] == home["equity"][-1]["cum_pct"] == "2.0000"
    assert home["total_r"] == "2.0000"
    assert [p["cum_r"] for p in home["equity"]] == ["0.0000", "-1.0000", "2.0000"]
    curve = metrics["charts"]["equity"]
    assert [p["cum_pct"] for p in curve["combined"]] == ["0.0000", "-1.0000", "2.0000"]
    assert [p["cum_pct"] for p in curve["combined"]] == [p["cum_pct"] for p in home["equity"]]
    by_account = [b["metrics"]["net_pnl_pct"]["value"] for b in metrics["by_account"]]
    assert by_account == ["-1.0000", "3.0000"]
    assert [c["points"][-1]["cum_pct"] for c in curve["by_account"]] == ["-1.0000", "3.0000"]
    assert "size_weighted" not in str(metrics)
    assert metrics["pct_basis"] == PCT_BASIS


def test_stored_trade_percents_are_of_the_trades_own_account(
    session: Session, two_trades: tuple[Trade, Trade], pair: tuple[Account, Account]
) -> None:
    for trade, risk in zip(two_trades, ("100", "1000"), strict=True):
        trade.risk_amount = D(risk)
    session.commit()
    for account in pair:
        recompute_account(session, account.id)

    assert [t.pnl_pct for t in two_trades] == [D("-1.0000"), D("3.0000")]
    assert [t.risk_pct for t in two_trades] == [D("1.0000"), D("1.0000")]


def test_home_drawdown_today_and_limits(
    client: TestClient,
    session: Session,
    pair: tuple[Account, Account],
    set_now: Callable[[datetime], None],
) -> None:
    small, big = pair
    set_now(datetime(2026, 11, 13, 12, tzinfo=UTC))  # Friday
    day = datetime(2026, 11, 13, 9, tzinfo=UTC)
    closed(session, small, day, "-310.00", "-3.1")  # -3.1 % of 10K: over the daily stop
    closed(session, big, day.replace(hour=10), "1100.00", "1.1")  # +1.1 % of 100K

    data = client.get("/api/home").json()
    dashboard = client.get("/api/dashboard").json()

    assert data["kpis"]["today"]["pct"] == "-2.0000"  # -3.1 + 1.1, not +0.7182 by money
    assert data["kpis"]["today"]["total_r"] == "-2.0000"  # -3.1R + 1.1R
    assert data["kpis"]["drawdown"]["pct"] == "-2.0000"  # running sum 0, -3.1, -2.0; peak 0
    # personal limits stay per account: the 10K account is in its own daily stop
    assert data["limits"]["account_id"] == small.id
    assert data["limits"]["day"]["pct"] == "-3.1000"
    assert (data["limits"]["day"]["loss_pct"], data["limits"]["day"]["profit_pct"]) == (
        "-3.0000",
        "5.0000",
    )
    assert (data["limits"]["week"]["loss_pct"], data["limits"]["week"]["profit_pct"]) == (
        "-6.0000",
        "10.0000",
    )
    assert data["limits"]["week"]["pct"] == "-3.1000"
    states = {a["id"]: (a["today"]["pct"], a["today_state"]) for a in dashboard["accounts"]}
    assert states[small.id][0] == "-3.1000"
    assert states[small.id][1] != "ok"
    assert states[big.id] == ("1.1000", "ok")
    assert dashboard["stop"]["today"] is True
    # the max-loss KPI is the closest account's own floor, % of its own size
    assert data["kpis"]["max_loss"]["account_id"] == small.id
    assert data["kpis"]["max_loss"]["pct"] == "6.9000"  # 10 % floor - 3.1 %
    only_big = client.get("/api/home", params={"account_id": big.id}).json()
    assert only_big["limits"]["day"]["pct"] == "1.1000"
    assert only_big["kpis"]["max_loss"]["pct"] == "11.1000"


# --- snapshots saved before the rule -----------------------------------------------------------


def _legacy(session: Session, digest_id: int) -> None:
    """Turn the stored snapshot into an old one: size-weighted percents, no mark."""
    row = session.get(Digest, digest_id)
    assert row is not None
    metrics: dict[str, Any] = {k: v for k, v in row.metrics.items() if k != "pct_basis"}
    values = dict(metrics["combined"]["metrics"])
    values["net_pnl_pct"] = {
        "value": "2.6364",
        "norm_mean": "1.0000",
        "norm_sd": "1.0000",
        "deviation": "better",
    }
    metrics["combined"] = {**metrics["combined"], "metrics": values}
    metrics["excluded"] = {**metrics["excluded"], "account_net_pnl_pct": "2.6364"}
    metrics["account_pct"] = {**metrics["account_pct"], "size_weighted": "2.6364"}
    row.metrics = metrics
    session.commit()


@pytest.mark.usefixtures("frozen_digests")
def test_an_old_snapshot_never_shows_its_size_weighted_percent(
    client: TestClient, session: Session, two_trades: tuple[Trade, Trade]
) -> None:
    created = digest(client)
    _legacy(session, created["id"])

    body = client.get(f"/api/digests/{created['id']}").json()
    [row] = client.get("/api/digests", params={"kind": "weekly"}).json()["items"]

    assert "2.6364" not in str(body)
    assert row["net_pnl_pct"] is None
    shown = body["metrics"]
    assert shown["combined"]["metrics"]["net_pnl_pct"] == {
        "value": None,
        "norm_mean": None,
        "norm_sd": None,
        "deviation": None,
    }
    assert shown["combined"]["metrics"]["net_pnl"]["value"] == "2900.00"  # money is right
    for block, fresh in zip(shown["by_account"], created["metrics"]["by_account"], strict=True):
        assert block["metrics"]["net_pnl_pct"] == fresh["metrics"]["net_pnl_pct"]  # own size
    for block in (shown["combined"], *shown["by_account"]):  # were money-based
        assert block["metrics"]["profit_factor"]["value"] is None
        assert (block["best_trade"], block["worst_trade"]) == (None, None)
    assert shown["account_pct"] == {"accounts": 2}  # neither the old nor the new combined %

    again = digest(client)  # «Оновити»
    assert again["metrics"]["combined"]["metrics"]["net_pnl_pct"]["value"] == "2.0000"


@pytest.mark.usefixtures("frozen_digests")
def test_an_old_one_account_snapshot_keeps_its_percent(
    client: TestClient, session: Session, pair: tuple[Account, Account]
) -> None:
    closed(session, pair[0], TUESDAY, "100.00", "1.0")
    created = digest(client)
    _legacy(session, created["id"])

    shown = client.get(f"/api/digests/{created['id']}").json()["metrics"]

    assert shown["combined"]["metrics"]["net_pnl_pct"]["value"] == "2.6364"  # the stored value
    assert shown["combined"]["metrics"]["net_pnl_pct"]["norm_mean"] is None


def _equal_weighted(session: Session, digest_id: int) -> None:
    """Turn the stored snapshot into one of the 2026-12-01 rule: the average over the accounts."""
    row = session.get(Digest, digest_id)
    assert row is not None
    metrics: dict[str, Any] = {**row.metrics, "pct_basis": "equal_weighted"}
    values = dict(metrics["combined"]["metrics"])
    values["net_pnl_pct"] = {**values["net_pnl_pct"], "value": "1.0000"}  # (-1 + 3) / 2
    metrics["combined"] = {**metrics["combined"], "metrics": values}
    metrics["excluded"] = {**metrics["excluded"], "account_net_pnl_pct": "1.0000"}
    metrics["account_pct"] = {"accounts": 2, "equal_weighted": "1.0000"}
    row.metrics = metrics
    session.commit()


@pytest.mark.usefixtures("frozen_digests")
def test_an_equal_weighted_snapshot_never_shows_its_average(
    client: TestClient, session: Session, two_trades: tuple[Trade, Trade]
) -> None:
    created = digest(client)
    _equal_weighted(session, created["id"])

    body = client.get(f"/api/digests/{created['id']}").json()
    [row] = client.get("/api/digests", params={"kind": "weekly"}).json()["items"]

    shown = body["metrics"]
    assert row["net_pnl_pct"] is None
    assert shown["combined"]["metrics"]["net_pnl_pct"]["value"] is None
    assert shown["excluded"]["account_net_pnl_pct"] is None
    assert shown["account_pct"] == {"accounts": 2}
    assert "equal_weighted" not in str(shown["account_pct"])
    # the old average curve is not drawn: the UI asks for «Оновити»
    combined_curve = shown["charts"]["equity"]["combined"]
    assert combined_curve
    assert all("cum_pct" not in p for p in combined_curve)
    assert all("cum_pct" in p for c in shown["charts"]["equity"]["by_account"] for p in c["points"])
    # R-based ratios were already right in these snapshots: kept
    fresh = created["metrics"]["combined"]
    assert shown["combined"]["metrics"]["profit_factor"] == fresh["metrics"]["profit_factor"]
    assert shown["combined"]["best_trade"] == fresh["best_trade"]

    again = digest(client)  # «Оновити»
    assert again["metrics"]["combined"]["metrics"]["net_pnl_pct"]["value"] == "2.0000"
    assert again["metrics"]["account_pct"] == {"accounts": 2, "sum_pct": "2.0000"}


@pytest.mark.usefixtures("frozen_digests")
def test_an_equal_weighted_one_account_snapshot_keeps_its_percent(
    client: TestClient, session: Session, pair: tuple[Account, Account]
) -> None:
    closed(session, pair[0], TUESDAY, "100.00", "1.0")
    created = digest(client)
    row = session.get(Digest, created["id"])
    assert row is not None
    row.metrics = {**row.metrics, "pct_basis": "equal_weighted"}
    session.commit()

    shown = client.get(f"/api/digests/{created['id']}").json()["metrics"]

    assert shown["combined"]["metrics"]["net_pnl_pct"]["value"] == "1.0000"  # one account: same
    assert shown["account_pct"] == {"accounts": 1}


@pytest.mark.parametrize("metrics", [{}, {"combined": None}, {"by_account": "x", "excluded": 3}])
def test_a_malformed_snapshot_is_not_an_error(metrics: dict[str, Any]) -> None:
    assert isinstance(without_legacy_pct(metrics), dict)


# --- archiving never rewrites the past (PM 2026-12-01) -----------------------------------------


def test_archiving_an_account_keeps_its_trades_in_past_digests(
    client: TestClient,
    session: Session,
    two_trades: tuple[Trade, Trade],
    pair: tuple[Account, Account],
) -> None:
    """10K -1 %, 100K +3 % in a past week; the 10K account is archived afterwards."""
    created = digest(client)
    monthly = digest(client, "monthly", MONTH)
    small, big = pair
    response = client.delete(f"/api/accounts/{small.id}")  # has trades: archived
    assert response.status_code == 204, response.text
    session.refresh(small)
    assert small.status == "archived"

    assert digest(client)["metrics"] == created["metrics"]  # «Оновити»
    assert digest(client, "monthly", MONTH)["metrics"] == monthly["metrics"]
    result = recompute_all(session, TODAY)  # recompute_digests
    session.commit()
    assert [changed for _, changed in result] == [False, False]

    metrics = client.get(f"/api/digests/{created['id']}").json()["metrics"]
    assert [b["account_id"] for b in metrics["by_account"]] == [small.id, big.id]
    assert metrics["trade_ids"] == sorted(t.id for t in two_trades)
    assert metrics["combined"]["metrics"]["net_pnl_pct"]["value"] == "2.0000"  # -1 + 3
    # current views and the default account list hide it; «Головна» shows it for viewing (R-05)
    selector = client.get("/api/accounts").json()["items"]
    assert [a["id"] for a in selector] == [big.id]
    viewed = client.get("/api/home", params={"account_id": small.id}).json()
    assert (viewed["account_archived"], viewed["limits"]) == (True, None)


def test_an_archived_account_stays_in_the_norm_history(
    client: TestClient,
    session: Session,
    pair: tuple[Account, Account],
    set_now: Callable[[datetime], None],
) -> None:
    small, _ = pair
    for day in (5, 12, 19, 26):  # four October weeks of one account
        closed(session, small, datetime(2026, 10, day, 10, tzinfo=UTC), "100.00", "1.0")
    closed(session, small, TUESDAY, "200.00", "2.0")
    before = digest(client)["metrics"]
    small.status = "archived"
    session.commit()

    assert digest(client)["metrics"] == before
    assert before["combined"]["metrics"]["total_r"]["norm_mean"] == "1.0000"


def test_excluding_a_trade_of_an_archived_account_recomputes_with_it(
    client: TestClient,
    session: Session,
    two_trades: tuple[Trade, Trade],
    pair: tuple[Account, Account],
) -> None:
    created = digest(client)
    pair[0].status = "archived"
    session.commit()

    response = client.post(f"/api/trades/{two_trades[0].id}/exclude", json={"reason": "тест"})
    assert response.status_code == 200, response.text

    metrics = client.get(f"/api/digests/{created['id']}").json()["metrics"]
    assert metrics["excluded"]["account_net_pnl_pct"] == "2.0000"  # still both: -1 + 3
    assert metrics["excluded"]["items"][0]["account_name"] == "10K"


# --- an account whose trades are all excluded (PM 2026-12-01) ----------------------------------


def _exclude(client: TestClient, trade: Trade) -> None:
    response = client.post(f"/api/trades/{trade.id}/exclude", json={"reason": "тест"})
    assert response.status_code == 200, response.text


def test_an_account_with_only_excluded_trades_is_left_out_of_the_strategy_percent(
    client: TestClient,
    session: Session,
    pair: tuple[Account, Account],
) -> None:
    """The owner's week 09-15.11: +3.1037 %, +4.5252 % and an account with one excluded trade:
    3.1037 + 4.5252 = 7.6289; «сума % угод» (з виключеними) still counts the third account."""
    small, big = pair
    third = add_account(session, "Third", 13, reference_balance=D("10000.00"))
    closed(session, small, TUESDAY, "310.37", "3.1")
    closed(session, big, TUESDAY.replace(hour=11), "4525.20", "4.5")
    _exclude(client, closed(session, third, TUESDAY.replace(hour=12), "-13.95", "-0.1"))

    metrics = digest(client)["metrics"]

    combined = metrics["combined"]["metrics"]
    assert combined["net_pnl_pct"]["value"] == "7.6289"
    assert combined["max_drawdown_pct"]["value"] == "0.0000"
    assert metrics["charts"]["equity"]["combined"][-1]["cum_pct"] == "7.6289"
    assert [b["account_id"] for b in metrics["by_account"]] == [small.id, big.id]
    # 3.1037 + 4.5252 - 0.1395 (the excluded -13.95 of 10K)
    assert metrics["account_pct"] == {"accounts": 3, "sum_pct": "7.4894"}
    assert metrics["excluded"]["account_net_pnl_pct"] == "7.4894"


def test_a_period_with_only_excluded_trades_has_no_strategy_percent(
    client: TestClient, session: Session, pair: tuple[Account, Account]
) -> None:
    _exclude(client, closed(session, pair[0], TUESDAY, "-100.00", "-1.0"))

    metrics = digest(client)["metrics"]

    assert metrics["combined"]["metrics"]["net_pnl_pct"]["value"] is None
    assert metrics["account_pct"] == {"accounts": 1, "sum_pct": "-1.0000"}


def test_drawdown_leaves_out_an_account_with_only_excluded_trades(
    client: TestClient, session: Session, pair: tuple[Account, Account]
) -> None:
    closed(session, pair[0], TUESDAY, "-100.00", "-1.0")
    _exclude(client, closed(session, pair[1], TUESDAY.replace(hour=11), "-500.00", "-0.5"))

    metrics = digest(client)["metrics"]["combined"]["metrics"]

    assert metrics["max_drawdown_pct"]["value"] == "1.0000"  # 1.5 if the excluded -0.5 % counted


def test_the_norm_leaves_out_an_account_with_only_excluded_trades(
    client: TestClient, session: Session, pair: tuple[Account, Account]
) -> None:
    small, big = pair
    for day in (5, 12, 19, 26):
        closed(session, small, datetime(2026, 10, day, 10, tzinfo=UTC), "100.00", "1.0")
        _exclude(
            client, closed(session, big, datetime(2026, 10, day, 11, tzinfo=UTC), "50.00", "0.1")
        )
    closed(session, small, TUESDAY, "200.00", "2.0")

    norm = digest(client)["metrics"]["combined"]["metrics"]["net_pnl_pct"]
    assert norm["norm_mean"] == "1.0000"  # 1.0500 if the excluded +50 of 100K (+0.05 %) counted
