"""Cross-endpoint consistency on the golden dataset (owner plan C, 2026-12-10; review Q-06).

For the same week, Home («Ліміти» week bar), the Home charts, the weekly digest (detail and
list row) and the journal (`/api/trades`) must show the same % and R. Every number is checked
against the hand-computed values in tests/golden_dataset.py, not only against each other.
"""

from __future__ import annotations

from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

from app.clock import utc_now
from app.db import make_session_factory
from tests import golden_dataset as g

D = Decimal
# Strategy view (excluded trades left out): (% , R) per account, hand-computed.
STRATEGY = {"A": (D("0.5"), D("0.5")), "B": (D("0.5"), D("1.0")), "C": (D("0.5"), D("0.5"))}
ARCHIVED_D = (D("-1.0"), D("-1.0"))
ACTIVE_TOTAL = (D("1.5"), D("2.0"))  # A + B + C
ALL_TOTAL = (D("0.5"), D("1.0"))  # A + B + C + archived D
# Money view (excluded trades count): week % per account, hand-computed.
MONEY_WEEK = {"A": D("-1.5"), "B": D("0.5"), "C": D("0.3")}


@pytest.fixture(autouse=True)
def _clean(db_engine: Engine) -> None:
    with db_engine.begin() as conn:
        conn.execute(text("TRUNCATE accounts, digests, bias_notes RESTART IDENTITY CASCADE"))


@pytest.fixture
def session(db_engine: Engine) -> Iterator[Session]:
    db = make_session_factory(db_engine)()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def gold(app: FastAPI, session: Session) -> g.Golden:
    app.dependency_overrides[utc_now] = lambda: g.NOW
    return g.build(session)


def ok(response: Any) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


def charts(client: TestClient, account_id: int | None = None) -> dict[str, Any]:
    params: dict[str, str | int] = {"from": g.WEEK_FROM, "to": g.WEEK_TO}
    if account_id is not None:
        params["account_id"] = account_id
    return ok(client.get("/api/dashboard/charts", params=params))


@pytest.fixture
def digest(client: TestClient, gold: g.Golden) -> dict[str, Any]:
    response = client.post("/api/digests", json={"kind": "weekly", "date": g.WEEK_FROM})
    assert response.status_code in (200, 201), response.text
    data: dict[str, Any] = response.json()
    return data


def value(metrics: dict[str, Any], name: str) -> Decimal:
    return D(metrics[name]["value"])


def journal(client: TestClient) -> list[dict[str, Any]]:
    params: dict[str, str | int] = {"from": g.WEEK_FROM, "to": g.WEEK_TO, "limit": 500}
    items: list[dict[str, Any]] = ok(client.get("/api/trades", params=params))["items"]
    return [t for t in items if t["status"] != "open"]


def journal_sums(rows: list[dict[str, Any]], account_id: int, *, strategy: bool) -> tuple[D, D]:
    mine = [t for t in rows if t["account_id"] == account_id]
    if strategy:
        mine = [t for t in mine if not t["excluded_from_stats"]]
    pct = sum((D(t["pnl_pct"]) for t in mine), D(0))
    r = sum((D(t["r_multiple"]) for t in mine if t["r_multiple"] is not None), D(0))
    return pct, r


def by_account(digest: dict[str, Any], account_id: int) -> dict[str, Any]:
    rows = [b for b in digest["metrics"]["by_account"] if b["account_id"] == account_id]
    assert len(rows) == 1
    metrics: dict[str, Any] = rows[0]["metrics"]
    return metrics


@pytest.mark.parametrize("name", sorted(STRATEGY))
def test_per_account_percent_and_r_agree_everywhere(
    client: TestClient, gold: g.Golden, digest: dict[str, Any], name: str
) -> None:
    account = gold.accounts[name]
    expected = STRATEGY[name]
    chart = charts(client, account.id)
    block = by_account(digest, account.id)

    assert (D(chart["total_pct"]), D(chart["total_r"])) == expected  # Home charts
    assert (value(block, "net_pnl_pct"), value(block, "total_r")) == expected  # digest
    assert journal_sums(journal(client), account.id, strategy=True) == expected  # journal
    last = chart["equity"][-1]
    assert (D(last["cum_pct"]), D(last["cum_r"])) == expected  # end of the equity curve


@pytest.mark.parametrize("name", sorted(MONEY_WEEK))
def test_home_week_bar_is_the_journal_sum_with_excluded_trades(
    client: TestClient, gold: g.Golden, name: str
) -> None:
    """Money view: limits count excluded trades (real money), as the journal rows do."""
    account = gold.accounts[name]
    week = ok(client.get("/api/home", params={"account_id": account.id}))["limits"]["week"]

    assert D(week["pct"]) == MONEY_WEEK[name]
    assert journal_sums(journal(client), account.id, strategy=False)[0] == MONEY_WEEK[name]


def test_active_accounts_total_on_home_charts(client: TestClient, gold: g.Golden) -> None:
    chart = charts(client)

    assert (D(chart["total_pct"]), D(chart["total_r"])) == ACTIVE_TOTAL
    assert chart["trades"] == 6  # A 2, B 3 (one breakeven without R), C 1; excluded and D out
    last = chart["equity"][-1]
    assert (D(last["cum_pct"]), D(last["cum_r"])) == ACTIVE_TOTAL


def test_digest_combined_equals_its_accounts_and_the_list_row(
    client: TestClient, gold: g.Golden, digest: dict[str, Any]
) -> None:
    combined = digest["metrics"]["combined"]["metrics"]
    ids = [a.id for a in gold.accounts.values()]
    blocks = [by_account(digest, i) for i in ids]

    assert (value(combined, "net_pnl_pct"), value(combined, "total_r")) == ALL_TOTAL
    assert sum(value(b, "net_pnl_pct") for b in blocks) == ALL_TOTAL[0]
    assert sum(value(b, "total_r") for b in blocks) == ALL_TOTAL[1]
    assert (
        value(by_account(digest, gold.accounts["D"].id), "net_pnl_pct"),
        value(by_account(digest, gold.accounts["D"].id), "total_r"),
    ) == ARCHIVED_D
    row = next(
        i for i in ok(client.get("/api/digests"))["items"] if i["period_start"] == g.WEEK_FROM
    )
    assert (D(row["net_pnl_pct"]), D(row["total_r"]), row["trades"]) == (*ALL_TOTAL, 7)
    assert value(combined, "trades") == 7


def test_digest_money_line_is_every_trade_of_every_account(
    client: TestClient, gold: g.Golden, digest: dict[str, Any]
) -> None:
    """«Сума % угод»: excluded trades and the archived account count (real money)."""
    rows = journal(client)
    expected = sum(
        (journal_sums(rows, a.id, strategy=False)[0] for a in gold.accounts.values()), D(0)
    )

    assert expected == D("-1.7")
    assert D(digest["metrics"]["excluded"]["account_net_pnl_pct"]) == expected
    assert digest["metrics"]["excluded"]["trades"] == 2


@pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "Architecture review R-05 (PM question 3, open): «all accounts» on Home/charts = active "
        "accounts, in digests = every account incl. archived. Archived D traded this week, so "
        "Home shows +1.5 % / +2.0R and the digest +0.5 % / +1.0R. Remove the mark once decided."
    ),
)
def test_home_charts_and_digest_agree_on_all_accounts(
    client: TestClient, gold: g.Golden, digest: dict[str, Any]
) -> None:
    chart = charts(client)
    combined = digest["metrics"]["combined"]["metrics"]

    assert (D(chart["total_pct"]), D(chart["total_r"])) == (
        value(combined, "net_pnl_pct"),
        value(combined, "total_r"),
    )


def test_archived_account_and_open_positions(client: TestClient, gold: g.Golden) -> None:
    archived = gold.accounts["D"].id
    assert client.get("/api/home", params={"account_id": archived}).status_code == 404
    assert (
        client.get(
            "/api/dashboard/charts",
            params={"from": g.WEEK_FROM, "to": g.WEEK_TO, "account_id": archived},
        ).status_code
        == 404
    )
    home = ok(client.get("/api/home"))
    opened = {p["trade_id"] for p in home["open_positions"]}

    assert opened == {gold.trades["a_open"].id, gold.trades["c_open"].id}
    assert all(t["status"] != "open" for t in journal(client))  # open trades add no % or R


def test_max_loss_of_a_uses_its_settings_limit(client: TestClient, gold: g.Golden) -> None:
    """A: the 8 % max loss set in Settings (not the rules.yaml fallback), far from the floor."""
    data = ok(client.get("/api/home", params={"account_id": gold.accounts["A"].id}))
    max_loss = data["kpis"]["max_loss"]

    assert D(max_loss["limit_pct"]) == D("-8")
    assert max_loss["near"] is False
