"""One failed opening-order (SL) lookup no longer fails the account sync (2026-12-08).

Owner case 2026-12-07: ``history_orders_get(ticket=…)`` answered -2 «Terminal: Invalid
params» for one trade and the whole account sync failed every cycle. Now the trade is stored
without the order SL, the sync is ok with the warning ``sl_lookup_pending``, and the position
is kept in ``DATA_DIR/sl_lookup_pending.json`` and read again next cycle, even outside the
history window. A user-entered SL is never overwritten.

basic_week: position 2000201 (Mon 2026-10-19) gets its SL 1.344 only from opening order
2000201; the second cycle's window starts 2026-10-20, so the retry is outside it.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker

from app.api import sync_status as sync_status_api
from app.config_files import get_rules
from app.config_files.rules import RulesConfig
from app.db import make_session_factory
from app.models import Account, SyncLog, Trade
from app.mt5.errors import Mt5Error, Mt5ErrorCode, error_from_last_error
from app.mt5.fixture import FixtureMt5Source
from app.mt5.types import RawOrder
from app.services.sl_pending import SL_LOOKUP_PENDING, SlPendingStore, pending_path
from app.services.sync import sync_account
from tests.test_sync import FIXTURES, SYMBOLS, WEEK_LOGIN, WEEK_NOW, add_account, password

PID = 2000201  # SL only from its opening order
ORDER = 2000201
OTHER_ORDER_PID = 2000601  # also SL from its order; must still get it
INVALID = (-2, "Terminal: Invalid params")


class FlakyOrders(FixtureMt5Source):
    """Fixture source whose ``opening_order`` fails for chosen tickets."""

    failing: dict[int, Mt5Error]

    def opening_order(self, order_ticket: int) -> RawOrder | None:
        error = getattr(self, "failing", {}).get(order_ticket)
        if error is not None:
            self.calls.append("opening_order")
            raise error
        return super().opening_order(order_ticket)


def flaky(failing: dict[int, Mt5Error]) -> FlakyOrders:
    src = FlakyOrders.from_file(FIXTURES / "basic_week.json")
    assert isinstance(src, FlakyOrders)
    src.failing = dict(failing)
    return src


def invalid_params(ticket: int) -> Mt5Error:
    return error_from_last_error(INVALID, during=f"history_orders_get(ticket={ticket})")


@pytest.fixture(autouse=True)
def _clean(db_engine: Engine) -> Iterator[None]:
    def truncate() -> None:
        with db_engine.begin() as conn:
            conn.execute(text("TRUNCATE accounts RESTART IDENTITY CASCADE"))

    truncate()
    yield
    truncate()


@pytest.fixture
def factory(db_engine: Engine) -> sessionmaker[Session]:
    return make_session_factory(db_engine)


@pytest.fixture
def session(factory: sessionmaker[Session]) -> Iterator[Session]:
    db = factory()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture
def rules() -> RulesConfig:
    return get_rules()


@pytest.fixture
def store(tmp_path: Path) -> SlPendingStore:
    return SlPendingStore(tmp_path)


def run(
    session: Session,
    account: Account,
    src: FixtureMt5Source,
    rules: RulesConfig,
    store: SlPendingStore,
    minutes: int = 0,
) -> SyncLog:
    return sync_account(
        session,
        account,
        src,
        rules,
        WEEK_NOW + timedelta(minutes=minutes),
        password_for=password,
        symbols=SYMBOLS,
        sl_pending=store,
    )


def trade(session: Session, account_id: int, pid: int) -> Trade:
    session.expire_all()
    found = session.scalar(
        select(Trade).where(Trade.account_id == account_id, Trade.position_id == pid)
    )
    assert found is not None
    return found


def test_invalid_params_on_one_lookup_keeps_the_sync_ok_with_a_warning(
    session: Session, rules: RulesConfig, store: SlPendingStore, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: invalid_params(ORDER)})

    with caplog.at_level(logging.WARNING, logger="app.services"):
        log = run(session, account, src, rules, store)

    assert log.ok is True, log.error_message
    assert log.trades_created == 7  # every other trade is stored
    assert log.error_code == SL_LOOKUP_PENDING
    assert log.error_message is not None
    assert str(PID) in log.error_message
    assert "MT5 -2" in log.error_message
    t = trade(session, account.id, PID)
    assert (t.initial_sl, t.initial_sl_source, t.status) == (None, None, "needs_sl")
    other = trade(session, account.id, OTHER_ORDER_PID)
    assert (other.initial_sl, other.initial_sl_source) == (Decimal("24170"), "order")
    assert store.load(account.id) == frozenset({PID})
    # WARNING with account id, ticket and MT5 code.
    line = next(r.getMessage() for r in caplog.records if str(ORDER) in r.getMessage())
    assert f"Account {account.id}" in line
    assert "-2" in line


def test_next_cycle_retries_outside_the_window_fills_the_sl_and_clears_the_queue(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: invalid_params(ORDER)})
    run(session, account, src, rules, store)
    src.failing = {}

    log = run(session, account, src, rules, store, minutes=1)

    assert log.ok is True, log.error_message
    assert log.error_code is None
    t = trade(session, account.id, PID)
    assert (t.initial_sl, t.initial_sl_source) == (Decimal("1.344"), "order")
    assert t.status == "needs_description"
    assert t.risk_amount is not None
    assert store.load(account.id) == frozenset()


def test_a_failing_retry_stays_queued_and_warned(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: invalid_params(ORDER)})
    run(session, account, src, rules, store)

    log = run(session, account, src, rules, store, minutes=1)

    assert (log.ok, log.error_code) == (True, SL_LOOKUP_PENDING)
    assert store.load(account.id) == frozenset({PID})
    assert src.calls.count("opening_order") >= 2


def test_a_user_sl_is_never_overwritten_by_the_retry(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: invalid_params(ORDER)})
    run(session, account, src, rules, store)
    t = trade(session, account.id, PID)
    t.initial_sl = Decimal("1.3450")
    t.initial_sl_source = "user"
    t.status = "needs_description"
    session.commit()
    src.failing = {}

    log = run(session, account, src, rules, store, minutes=1)

    assert log.ok is True, log.error_message
    t = trade(session, account.id, PID)
    assert (t.initial_sl, t.initial_sl_source) == (Decimal("1.345"), "user")
    assert store.load(account.id) == frozenset()


def test_a_timeout_during_the_lookup_still_fails_the_sync(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    account = add_account(session, WEEK_LOGIN)
    timeout = Mt5Error(Mt5ErrorCode.TIMEOUT, "MT5 history_orders_get(ticket=2000201) hung")
    src = flaky({ORDER: timeout})

    log = run(session, account, src, rules, store)

    assert (log.ok, log.error_code) == (False, "timeout")
    assert session.scalars(select(Trade)).all() == []
    assert store.load(account.id) == frozenset()


@pytest.mark.parametrize(
    "error",
    [
        Mt5Error(Mt5ErrorCode.MT5_ERROR, "not connected to an MT5 terminal"),
        error_from_last_error((-10002, "IPC recv failed"), during="history_orders_get(ticket=1)"),
        error_from_last_error((-10005, "IPC timeout"), during="history_orders_get(ticket=1)"),
    ],
)
def test_connection_level_errors_still_fail_the_sync(
    session: Session, rules: RulesConfig, store: SlPendingStore, error: Mt5Error
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: error})

    log = run(session, account, src, rules, store)

    assert log.ok is False


def test_without_a_store_the_sync_still_survives_the_lookup(
    session: Session, rules: RulesConfig
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: invalid_params(ORDER)})
    log = sync_account(
        session, account, src, rules, WEEK_NOW, password_for=password, symbols=SYMBOLS
    )
    assert (log.ok, log.error_code) == (True, SL_LOOKUP_PENDING)


def test_status_api_shows_the_warning(
    app: FastAPI,
    client: TestClient,
    session: Session,
    rules: RulesConfig,
    store: SlPendingStore,
) -> None:
    account = add_account(session, WEEK_LOGIN)
    log = run(session, account, flaky({ORDER: invalid_params(ORDER)}), rules, store)

    app.dependency_overrides[sync_status_api.utc_now] = lambda: WEEK_NOW + timedelta(seconds=5)
    try:
        item = client.get("/api/sync/status").json()["items"][0]
    finally:
        app.dependency_overrides.pop(sync_status_api.utc_now, None)
    assert item["state"] == "warning"
    assert item["error_code"] == SL_LOOKUP_PENDING
    assert item["error_message"] == log.error_message


# --- the store -----------------------------------------------------------------------------


def test_store_round_trip_survives_a_new_instance(tmp_path: Path) -> None:
    SlPendingStore(tmp_path).save(5, {3, 1})
    SlPendingStore(tmp_path).save(6, {9})
    assert SlPendingStore(tmp_path).load(5) == frozenset({1, 3})
    assert SlPendingStore(tmp_path).load(6) == frozenset({9})
    SlPendingStore(tmp_path).save(5, set())
    raw: dict[str, Any] = json.loads(pending_path(tmp_path).read_text(encoding="utf-8"))
    assert raw == {"accounts": {"6": [9]}}


def test_store_tolerates_a_broken_file(tmp_path: Path) -> None:
    pending_path(tmp_path).write_text("{not json", encoding="utf-8")
    assert SlPendingStore(tmp_path).load(5) == frozenset()
    SlPendingStore(tmp_path).save(5, {1})
    assert SlPendingStore(tmp_path).load(5) == frozenset({1})
