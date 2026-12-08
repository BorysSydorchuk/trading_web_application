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
from dataclasses import replace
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
from app.mt5.types import RawDeal, RawOrder, RawPosition
from app.services import sl_pending as sl_pending_module
from app.services.sl_pending import (
    EMPTY_READS_MAX,
    SL_LOOKUP_PENDING,
    SlPendingStore,
    pending_path,
)
from app.services.sync import sync_account
from tests.test_sync import FIXTURES, SYMBOLS, WEEK_LOGIN, WEEK_NOW, add_account, password

PID = 2000201  # SL only from its opening order
ORDER = 2000201
OTHER_ORDER_PID = 2000601  # also SL from its order; must still get it
INVALID = (-2, "Terminal: Invalid params")


class FlakyOrders(FixtureMt5Source):
    """Fixture source whose ``opening_order`` / ``deals_for_position`` fail for chosen
    tickets / positions; ``order_sl`` and ``position_sl`` override stops of the fixture."""

    failing: dict[int, Mt5Error]
    failing_deals: dict[int, Mt5Error]
    order_sl: dict[int, Decimal]
    position_sl: dict[int, Decimal]

    def opening_order(self, order_ticket: int) -> RawOrder | None:
        error = getattr(self, "failing", {}).get(order_ticket)
        if error is not None:
            self.calls.append("opening_order")
            raise error
        order = super().opening_order(order_ticket)
        sl = getattr(self, "order_sl", {}).get(order_ticket)
        return replace(order, sl=sl) if order is not None and sl is not None else order

    def deals_for_position(self, position_id: int) -> list[RawDeal]:
        error = getattr(self, "failing_deals", {}).get(position_id)
        if error is not None:
            raise error
        return super().deals_for_position(position_id)

    def open_positions(self) -> list[RawPosition]:
        moved = getattr(self, "position_sl", {})
        return [
            replace(p, sl=moved[p.identifier]) if p.identifier in moved else p
            for p in super().open_positions()
        ]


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
    assert set(store.load(account.id)) == {PID}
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
    assert store.load(account.id) == {}


def test_a_failing_retry_stays_queued_and_warned(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: invalid_params(ORDER)})
    run(session, account, src, rules, store)

    log = run(session, account, src, rules, store, minutes=1)

    assert (log.ok, log.error_code) == (True, SL_LOOKUP_PENDING)
    assert set(store.load(account.id)) == {PID}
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
    assert store.load(account.id) == {}


def test_a_timeout_during_the_lookup_still_fails_the_sync(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    account = add_account(session, WEEK_LOGIN)
    timeout = Mt5Error(Mt5ErrorCode.TIMEOUT, "MT5 history_orders_get(ticket=2000201) hung")
    src = flaky({ORDER: timeout})

    log = run(session, account, src, rules, store)

    assert (log.ok, log.error_code) == (False, "timeout")
    assert session.scalars(select(Trade)).all() == []
    assert store.load(account.id) == {}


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
    SlPendingStore(tmp_path).save(5, {3: 0, 1: 2})
    SlPendingStore(tmp_path).save(6, {9: 0})
    assert SlPendingStore(tmp_path).load(5) == {1: 2, 3: 0}
    assert SlPendingStore(tmp_path).load(6) == {9: 0}
    SlPendingStore(tmp_path).save(5, {})
    raw: dict[str, Any] = json.loads(pending_path(tmp_path).read_text(encoding="utf-8"))
    assert raw == {"accounts": {"6": {"9": 0}}}


def test_a_corrupt_file_is_quarantined_before_the_rewrite(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    pending_path(tmp_path).write_text('{"accounts": {"6": {"9": 0}}, oops', encoding="utf-8")
    with caplog.at_level(logging.ERROR, logger="app.services.sl_pending"):
        assert SlPendingStore(tmp_path).load(5) == {}
        SlPendingStore(tmp_path).save(5, {1: 0})
    bad = tmp_path / "sl_lookup_pending.json.bad"
    assert bad.read_text(encoding="utf-8").startswith('{"accounts": {"6"')  # kept for recovery
    assert SlPendingStore(tmp_path).load(5) == {1: 0}
    assert "sl_lookup_pending.json" in caplog.text


def test_an_unreadable_file_is_never_overwritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    SlPendingStore(tmp_path).save(6, {9: 0})

    def locked(path: Path) -> str:
        raise PermissionError("in use")

    monkeypatch.setattr(sl_pending_module, "_read_text", locked)
    assert SlPendingStore(tmp_path).load(6) == {}
    with pytest.raises(OSError, match="in use"):
        SlPendingStore(tmp_path).save(5, {1: 0})
    monkeypatch.undo()
    assert SlPendingStore(tmp_path).load(6) == {9: 0}
    assert SlPendingStore(tmp_path).load(5) == {}


def test_bools_and_bad_counts_are_not_positions(tmp_path: Path) -> None:
    pending_path(tmp_path).write_text(
        json.dumps({"accounts": {"5": {"1": True, "2": 0, "x": 1, "3": "a"}, "6": [4, True]}}),
        encoding="utf-8",
    )
    assert SlPendingStore(tmp_path).load(5) == {2: 0}
    assert SlPendingStore(tmp_path).load(6) == {4: 0}  # list format: counts start at 0


# --- review round 1 ----------------------------------------------------------------------


def test_a_failing_deals_read_of_a_queued_position_keeps_it_queued_and_warned(
    session: Session, rules: RulesConfig, store: SlPendingStore, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, WEEK_LOGIN)
    src = flaky({ORDER: invalid_params(ORDER)})
    run(session, account, src, rules, store)
    src.failing = {}
    src.failing_deals = {
        PID: error_from_last_error(INVALID, during=f"history_deals_get(position={PID})")
    }

    with caplog.at_level(logging.WARNING, logger="app.services"):
        log = run(session, account, src, rules, store, minutes=1)

    assert (log.ok, log.error_code) == (True, SL_LOOKUP_PENDING), log.error_message
    assert log.error_message is not None
    assert f"history_deals_get(position={PID})" in log.error_message
    assert set(store.load(account.id)) == {PID}
    line = next(r.getMessage() for r in caplog.records if "history_deals_get" in r.getMessage())
    assert f"Account {account.id}" in line
    assert str(PID) in line
    assert "-2" in line


def test_a_stored_order_sl_survives_a_failed_lookup_and_a_moved_position_sl(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    """Open sell 2000701: order SL 1.166 first; then the lookup fails while the position SL
    sits at break-even 1.163. The stored order SL, its risk and rules must not change."""
    open_pid = 2000701
    account = add_account(session, WEEK_LOGIN)
    src = flaky({})
    src.order_sl = {open_pid: Decimal("1.166")}
    run(session, account, src, rules, store)
    before = trade(session, account.id, open_pid)
    assert (before.initial_sl, before.initial_sl_source) == (Decimal("1.166"), "order")
    risk = before.risk_amount

    src.failing = {open_pid: invalid_params(open_pid)}
    src.position_sl = {open_pid: Decimal("1.163")}
    log = run(session, account, src, rules, store, minutes=1)

    assert (log.ok, log.error_code) == (True, SL_LOOKUP_PENDING), log.error_message
    after = trade(session, account.id, open_pid)
    assert (after.initial_sl, after.initial_sl_source) == (Decimal("1.166"), "order")
    assert after.risk_amount == risk
    assert after.last_sl == Decimal("1.163")  # the live stop still follows the position


def test_a_queued_position_without_deals_is_dropped_after_three_reads(
    session: Session, rules: RulesConfig, store: SlPendingStore
) -> None:
    account = add_account(session, WEEK_LOGIN)
    store.save(account.id, {999: 0})
    src = flaky({})
    for i in range(EMPTY_READS_MAX - 1):
        run(session, account, src, rules, store, minutes=i)
        assert store.load(account.id) == {999: i + 1}
    run(session, account, src, rules, store, minutes=EMPTY_READS_MAX)
    assert store.load(account.id) == {}


def test_invalid_utf8_pending_file_is_quarantined_before_the_rewrite(tmp_path: Path) -> None:
    pending_path(tmp_path).write_bytes(b"\xff\xfe\x80 not utf-8")
    assert SlPendingStore(tmp_path).load(5) == {}
    SlPendingStore(tmp_path).save(5, {1: 0})
    assert (tmp_path / "sl_lookup_pending.json.bad").read_bytes() == b"\xff\xfe\x80 not utf-8"
    assert SlPendingStore(tmp_path).load(5) == {1: 0}
