# ruff: noqa: F811  (pytest fixtures imported from test_digests_api)
"""Unviewed digests (owner 2026-12-01): `POST /api/digests/{id}/viewed`, `GET /api/digests/unviewed`
and the `unviewed` flag of the list. One digest row = one period, whatever account view."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from datetime import UTC, date, datetime
from typing import Any

import pytest
from alembic import command
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session

from app.models import Digest
from app.services import digests as service
from app.services.digests import recompute_all
from tests.conftest import alembic_config
from tests.test_digests_api import (  # noqa: F401  (fixtures are used by name)
    MONTH,
    WEEK,
    _clean,
    accounts,
    closed,
    digest,
    session,
    set_now,
)
from tests.test_trades_api import add_account

IN_WEEK = datetime(2026, 11, 12, 14, tzinfo=UTC)  # Thursday of WEEK
SUNDAY_LATE = datetime(2026, 11, 15, 22, 59, tzinfo=UTC)  # Sun 23:59 Brussels
MONDAY = datetime(2026, 11, 15, 23, 0, tzinfo=UTC)  # Mon 00:00 Brussels: the week is closed
DECEMBER = datetime(2026, 12, 1, 8, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _since(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tests use November 2026; the real start is checked apart."""
    monkeypatch.setattr(service, "UNVIEWED_SINCE", date(2026, 11, 1))


def unviewed(client: TestClient) -> int:
    response = client.get("/api/digests/unviewed")
    assert response.status_code == 200, response.text
    count: int = response.json()["count"]
    return count


def open_digest(client: TestClient, digest_id: int) -> dict[str, Any]:
    response = client.post(f"/api/digests/{digest_id}/viewed")
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def flags(client: TestClient) -> dict[tuple[str, str], bool]:
    items = client.get("/api/digests").json()["items"]
    return {(i["kind"], i["period_start"]): i["unviewed"] for i in items}


@pytest.fixture
def week_trade(session: Session, set_now: Callable[[datetime], None]) -> None:
    a, _ = accounts(session)
    closed(session, a, datetime(2026, 11, 10, 10, tzinfo=UTC), "100.00", "1.0")


def test_a_running_period_is_never_unviewed(
    client: TestClient, week_trade: None, set_now: Callable[[datetime], None]
) -> None:
    set_now(SUNDAY_LATE)
    digest(client)

    assert unviewed(client) == 0
    assert set(flags(client).values()) == {False}


def test_a_closed_week_counts_before_its_digest_exists_and_until_it_is_opened(
    client: TestClient, week_trade: None, set_now: Callable[[datetime], None]
) -> None:
    set_now(MONDAY)
    assert unviewed(client) == 1  # the week; November still runs
    assert flags(client) == {("weekly", WEEK): True, ("monthly", MONTH): False}

    created = digest(client)  # the page creates it on opening ...
    assert unviewed(client) == 1
    body = open_digest(client, created["id"])  # ... and reports it as opened

    assert body["viewed_at"] == "2026-11-15T23:00:00Z"
    assert unviewed(client) == 0
    assert flags(client)[("weekly", WEEK)] is False


def test_week_and_month_are_counted_apart(
    client: TestClient, week_trade: None, set_now: Callable[[datetime], None]
) -> None:
    set_now(DECEMBER)
    assert unviewed(client) == 2
    open_digest(client, digest(client, "monthly", MONTH)["id"])
    assert unviewed(client) == 1


def test_opening_a_running_period_does_not_count(
    client: TestClient, week_trade: None, set_now: Callable[[datetime], None]
) -> None:
    set_now(IN_WEEK)
    created = digest(client)
    assert open_digest(client, created["id"])["viewed_at"] is None

    set_now(MONDAY)
    assert unviewed(client) == 1


def test_the_first_opening_is_kept(
    client: TestClient, week_trade: None, set_now: Callable[[datetime], None]
) -> None:
    set_now(MONDAY)
    created = digest(client)
    first = open_digest(client, created["id"])["viewed_at"]
    set_now(DECEMBER)
    assert open_digest(client, created["id"])["viewed_at"] == first


def test_refreshes_never_reset_viewed(
    client: TestClient,
    session: Session,
    week_trade: None,
    set_now: Callable[[datetime], None],
) -> None:
    set_now(MONDAY)
    created = digest(client)
    viewed = open_digest(client, created["id"])["viewed_at"]
    late = closed(session, accounts_first(session), IN_WEEK, "50.00", "0.5")  # a late sync

    set_now(DECEMBER)
    assert digest(client)["viewed_at"] == viewed  # «Оновити»
    response = client.post(f"/api/trades/{late.id}/exclude", json={"reason": "тест"})
    assert response.status_code == 200, response.text  # M8-01b recompute
    recompute_all(session, DECEMBER)
    session.commit()

    assert client.get(f"/api/digests/{created['id']}").json()["viewed_at"] == viewed
    assert flags(client)[("weekly", WEEK)] is False


def accounts_first(session: Session) -> Any:
    from app.models import Account

    return session.query(Account).order_by(Account.id).first()


def test_old_periods_without_a_digest_do_not_flood_the_badge(
    client: TestClient,
    week_trade: None,
    set_now: Callable[[datetime], None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_now(DECEMBER)
    assert unviewed(client) == 2
    monkeypatch.setattr(service, "UNVIEWED_SINCE", date(2026, 12, 1))
    assert unviewed(client) == 0
    digest(client)  # a saved digest always counts
    assert unviewed(client) == 1


def test_a_two_currency_period_that_cannot_be_created_is_not_counted(
    client: TestClient,
    session: Session,
    week_trade: None,
    set_now: Callable[[datetime], None],
) -> None:
    euro = accounts_first(session)
    closed(session, euro, datetime(2026, 11, 3, 10, tzinfo=UTC), "5.00", "0.1")  # week of 2 Nov
    other = add_account(session, "Euro", 3)
    other.currency = "EUR"
    session.commit()
    closed(session, other, IN_WEEK, "10.00", "0.1")
    set_now(MONDAY)

    assert flags(client)[("weekly", WEEK)] is False  # 409 mixed_currency: cannot be opened
    assert flags(client)[("weekly", "2026-11-02")] is True
    assert unviewed(client) == 1


def test_an_excluded_trade_in_another_currency_also_blocks_creation(
    client: TestClient,
    session: Session,
    week_trade: None,
    set_now: Callable[[datetime], None],
) -> None:
    euro = add_account(session, "Euro", 3)
    euro.currency = "EUR"
    session.commit()
    only = closed(session, euro, IN_WEEK, "10.00", "0.1")
    old = closed(session, euro, datetime(2026, 10, 6, 10, tzinfo=UTC), "10.00", "0.1")
    for trade in (only, old):
        response = client.post(f"/api/trades/{trade.id}/exclude", json={"reason": "тест"})
        assert response.status_code == 200, response.text
    set_now(MONDAY)

    assert flags(client)[("weekly", WEEK)] is False
    assert ("weekly", "2026-10-05") not in flags(client)  # only an excluded trade: no row
    row = next(i for i in client.get("/api/digests").json()["items"] if i["period_start"] == WEEK)
    assert (row["trades"], row["net_pnl"]) == (1, "100.00")


def test_unknown_digest_is_404(client: TestClient, set_now: Callable[..., None]) -> None:
    assert client.post("/api/digests/999/viewed").status_code == 404


# --- migration -------------------------------------------------------------------------------

BEFORE = "f1a2b3c4d5e6"


@pytest.fixture
def restore_head(db_engine: Engine) -> Iterator[None]:
    yield
    with db_engine.begin() as conn:
        conn.execute(text("TRUNCATE digests RESTART IDENTITY CASCADE"))
    command.upgrade(alembic_config(), "head")


def test_migration_marks_closed_periods_viewed_and_downgrade_drops(
    db_engine: Engine, restore_head: None
) -> None:
    command.downgrade(alembic_config(), BEFORE)
    with db_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO digests (kind, period_start, period_end, generated_at, reviewed_at,"
                " updated_at) VALUES"
                " ('weekly', '2025-11-03', '2025-11-09', '2025-11-10T10:00Z', NULL,"
                "  '2025-11-11T00:00Z'),"
                " ('weekly', '2025-11-10', '2025-11-16', '2025-11-20T10:00Z', '2025-11-17T09:00Z',"
                "  '2025-11-21Z'),"
                " ('weekly', '2025-11-17', '2025-11-23', '2025-11-20T10:00Z', NULL, '2025-11-21Z'),"
                " ('weekly', '2025-11-24', '2025-11-30', NULL, NULL, '2025-11-21Z'),"
                " ('weekly', '2099-11-02', '2099-11-08', '2025-11-20T10:00Z', NULL, '2025-11-21Z')"
            )
        )

    command.upgrade(alembic_config(), "head")

    with db_engine.connect() as conn:
        rows = conn.execute(
            text("SELECT viewed_at, updated_at FROM digests ORDER BY period_start")
        ).all()
    assert [r[0] for r in rows] == [
        datetime(2025, 11, 10, 10, tzinfo=UTC),
        datetime(2025, 11, 20, 10, tzinfo=UTC),
        None,  # last touched while the week was running
        None,  # never generated
        None,  # still running: its final digest was not seen
    ]
    assert rows[0][1] == datetime(2025, 11, 11, tzinfo=UTC)  # not bumped by the backfill

    command.downgrade(alembic_config(), BEFORE)

    assert "viewed_at" not in {c["name"] for c in inspect(db_engine).get_columns("digests")}


def test_model_has_a_nullable_viewed_at() -> None:
    assert Digest.__table__.c.viewed_at.nullable is True
