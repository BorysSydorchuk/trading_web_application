# ruff: noqa: F811  (pytest fixtures imported from test_trade_exclusion)
"""Live digest numbers (owner 2026-12-10, architecture review R-02/B-05).

A saved digest's numbers follow every change that affects its period: an SL entered (R), an
account size change (%), a late sync (a new trade), an exclusion. They are recomputed when the
digest is opened and by the worker job; nothing is written when nothing changed. The AI review
and summary are never regenerated automatically: they get the stale mark («Підсумок
застарів») and are refreshed only by the owner's click.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.errors import ApiError
from app.models import Account, Digest, Trade
from app.services import digests as service
from tests.test_trade_exclusion import (  # noqa: F401  (fixtures)
    NOW,
    TODAY,
    _clean,
    _now,
    account,
    closed,
    exclude,
    ok,
    session,
    week,
)

D = Decimal
WEEK = "2026-11-09"
MONTH = "2026-11-01"
EARLIER = datetime(2026, 11, 12, 13, 0, tzinfo=UTC)
REVIEW = {"status": "ok", "answer": {"headline": "x"}}


def create(client: TestClient, kind: str = "weekly", day: str = WEEK) -> dict[str, Any]:
    response = client.post("/api/digests", json={"kind": kind, "date": day})
    assert response.status_code in (200, 201), response.text
    data: dict[str, Any] = response.json()
    return data


def stored(session: Session, digest_id: int) -> Digest:
    session.expire_all()
    digest = session.get(Digest, digest_id)
    assert digest is not None
    return digest


def opened(client: TestClient, digest_id: int) -> dict[str, Any]:
    response = client.get(f"/api/digests/{digest_id}")
    assert response.status_code == 200, response.text
    data: dict[str, Any] = response.json()
    return data


def combined(data: dict[str, Any], name: str) -> Any:
    return data["metrics"]["combined"]["metrics"][name]["value"]


def with_ai(session: Session, digest_id: int) -> None:
    digest = stored(session, digest_id)
    digest.ai_summary, digest.ai_review = "Факт: 3 угоди.", REVIEW
    digest.generated_at = EARLIER
    session.commit()


def test_unchanged_data_writes_nothing(
    client: TestClient, session: Session, week: dict[str, Trade]
) -> None:
    made = create(client)
    with_ai(session, made["id"])

    data = opened(client, made["id"])

    digest = stored(session, made["id"])
    assert digest.generated_at == EARLIER  # nothing changed -> nothing written
    assert digest.ai_summary_stale_at is None
    assert data["metrics"] == made["metrics"]


def test_sl_entered_later_updates_r_and_marks_the_ai_review_stale(
    client: TestClient, session: Session, account: Account
) -> None:
    trade = closed(session, account, TODAY, "-100.00", None)
    made = create(client)
    with_ai(session, made["id"])
    assert D(combined(made, "total_r")) == 0  # no trade with an R yet

    trade.r_multiple = D("-1.0")  # the SL was entered: the trade now has an R
    session.commit()
    data = opened(client, made["id"])

    assert D(combined(data, "total_r")) == D("-1")
    digest = stored(session, made["id"])
    assert digest.ai_summary_stale_at == NOW
    assert digest.ai_review == REVIEW  # never regenerated automatically
    assert digest.ai_summary == "Факт: 3 угоди."
    assert data["ai_summary_stale_at"] is not None


def test_account_size_change_updates_the_percent(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    made = create(client)
    before = made["metrics"]["excluded"]["account_net_pnl_pct"]

    account.reference_balance = D("20000.00")
    session.commit()
    data = opened(client, made["id"])

    after = data["metrics"]["excluded"]["account_net_pnl_pct"]
    assert D(after) == D(before) / 2


def test_late_sync_adds_the_trade(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    made = create(client)
    assert combined(made, "trades") == 3

    late = closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")
    data = opened(client, made["id"])

    assert combined(data, "trades") == 4
    assert late.id in data["metrics"]["trade_ids"]


def test_by_period_is_live_too(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    create(client)
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")

    response = client.get("/api/digests/by-period", params={"kind": "weekly", "date": WEEK})

    assert response.status_code == 200
    assert response.json()["metrics"]["combined"]["metrics"]["trades"]["value"] == 4


def test_refresh_all_updates_changed_digests_once(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    weekly, monthly = create(client), create(client, "monthly", MONTH)
    other = create(client, "weekly", "2026-11-02")  # a week without changes
    untouched = stored(session, other["id"])
    untouched.generated_at = EARLIER
    session.commit()
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")

    # period order: the month (01.11) before the week (09.11)
    assert service.refresh_all(session, NOW) == [monthly["id"], weekly["id"]]
    assert service.refresh_all(session, NOW) == []  # second pass: nothing left to do
    assert stored(session, other["id"]).generated_at == EARLIER  # unchanged: never rewritten


def test_refresh_all_skips_a_failing_digest_and_does_the_rest(
    client: TestClient,
    session: Session,
    account: Account,
    week: dict[str, Trade],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    weekly, monthly = create(client), create(client, "monthly", MONTH)
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")
    real = service._snapshot

    def failing_weekly(db: Session, kind: Any, start: Any, end: Any) -> Any:
        if kind == "weekly":
            raise ApiError(409, "mixed_currency", "Accounts use different currencies")
        return real(db, kind, start, end)

    monkeypatch.setattr(service, "_snapshot", failing_weekly)
    with caplog.at_level("WARNING"):
        assert service.refresh_all(session, NOW) == [monthly["id"]]
    # a known refusal is one warning line, no traceback every 5 minutes
    assert f"Digest {weekly['id']} live refresh failed" in caplog.text
    assert "mixed_currency" in caplog.text
    assert "Traceback" not in caplog.text


def test_open_shows_the_stored_numbers_when_the_recompute_fails(
    client: TestClient,
    session: Session,
    account: Account,
    week: dict[str, Trade],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    made = create(client)
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")

    def broken(*_a: Any) -> Any:
        raise ApiError(409, "mixed_currency", "Accounts use different currencies")

    monkeypatch.setattr(service, "_snapshot", broken)
    with caplog.at_level("WARNING"):
        data = opened(client, made["id"])

    assert combined(data, "trades") == 3  # stored numbers, never a failed page
    assert "not recomputed" in caplog.text


def test_exclusion_still_recomputes_at_once(
    client: TestClient, session: Session, week: dict[str, Trade]
) -> None:
    made = create(client)
    ok(exclude(client, week["test"].id))

    assert stored(session, made["id"]).metrics["combined"]["metrics"]["trades"]["value"] == 2


def test_an_unexpected_error_on_open_still_shows_the_stored_numbers(
    client: TestClient,
    session: Session,
    account: Account,
    week: dict[str, Trade],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made = create(client)
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")

    def broken(*_a: Any) -> Any:
        raise ValueError("odd data")

    monkeypatch.setattr(service, "_snapshot", broken)
    assert combined(opened(client, made["id"]), "trades") == 3


def test_a_digest_without_ai_text_never_gets_the_stale_mark(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    made = create(client)
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")

    assert service.refresh_all(session, NOW) == [made["id"]]
    assert stored(session, made["id"]).ai_summary_stale_at is None


def test_a_change_outside_the_shown_numbers_is_stored_but_not_stale(
    client: TestClient,
    session: Session,
    account: Account,
    week: dict[str, Trade],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a change of the numbers the review talks about (``shown_numbers``) marks it stale;
    any other snapshot change (chart points, ...) is stored silently."""
    made = create(client)
    with_ai(session, made["id"])
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")
    monkeypatch.setattr(service, "shown_numbers", lambda _metrics: {"same": True})

    assert service.refresh_all(session, NOW) == [made["id"]]
    assert stored(session, made["id"]).ai_summary_stale_at is None


def test_ai_review_request_refreshes_the_numbers_first(
    client: TestClient, session: Session, account: Account, week: dict[str, Trade]
) -> None:
    """Review HIGH: «Оновити» after an SL edit must not leave stored numbers behind the data the
    AI sees; otherwise the next refresh would mark the fresh review stale."""
    made = create(client)
    closed(session, account, TODAY - timedelta(hours=2), "30.00", "0.3")

    response = client.post(f"/api/digests/{made['id']}/ai-review")  # no AI key in tests: 503

    assert response.status_code == 503
    assert stored(session, made["id"]).metrics["combined"]["metrics"]["trades"]["value"] == 4
    assert service.refresh_all(session, NOW) == []  # nothing left to recompute
