"""Terminal watchdog (2026-12-08): relaunch a dead / hung / never-loading MT5 terminal.

Fake process helpers only: no real process is ever started or stopped here.
Owner case 2026-12-07 (account 5): two hung calls, then -10005 on initialize, then
terminal_loading / terminal_not_ready until the next morning.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.api import sync_status as sync_status_api
from app.config_files import get_rules
from app.db import make_session_factory
from app.models import Account, SyncLog, Trade
from app.models.enums import AccountPhase
from app.mt5 import real
from app.mt5.errors import Mt5Error, Mt5ErrorCode
from app.mt5.fixture import FixtureMt5Source
from app.mt5.real import HungCall
from app.services import terminal_restarts
from app.services.terminal_restarts import (
    RestartReason,
    latest_events,
    load_state,
    restarts_path,
)
from app.system.terminals import OWNED_FILE
from app.system.win32 import ProcessId
from app.worker import sync_job, terminal_watchdog
from app.worker.terminal_watchdog import RELAUNCH_LIMIT, TerminalWatchdog
from tests.mt5.test_real import LOGIN, SERVER, FakeMt5, make_source
from tests.test_sync import FIXTURES, SYMBOLS, password

AT = datetime(2026, 12, 7, 10, 0, tzinfo=UTC)
OURS = ProcessId(200, 2)
OWNER = ProcessId(100, 1)


@dataclass
class FakeProcs:
    """Processes at the terminal path; ``terminate`` only edits this set."""

    procs: set[ProcessId] = field(default_factory=set)
    terminated: list[ProcessId] = field(default_factory=list)
    fail_list: bool = False
    stuck: bool = False  # terminate fails: the process keeps running
    session: Session | None = None  # records whether a transaction is open while stopping
    in_transaction: list[bool] = field(default_factory=list)

    def processes_of(self, exe: Path) -> set[ProcessId]:
        if self.fail_list:
            raise OSError("process list unavailable")
        return set(self.procs)

    def alive(self, proc: ProcessId) -> bool:
        return proc in self.procs

    def terminate(self, proc: ProcessId) -> bool:
        if self.session is not None:
            self.in_transaction.append(self.session.in_transaction())
        if self.stuck:
            return False
        self.terminated.append(proc)
        self.procs.discard(proc)
        return True


@dataclass
class FakeSource:
    resets: int = 0
    hung: HungCall | None = None  # the call that hangs in the shared source
    abandon_flags: list[bool] = field(default_factory=list)
    joins: list[float] = field(default_factory=list)
    reset_ok: bool = True  # False: a call is still inside the module (not abandoned)

    def reset_connection(self, join_timeout_s: float = 10.0, abandon: bool = True) -> bool:
        self.resets += 1
        self.abandon_flags.append(abandon)
        self.joins.append(join_timeout_s)
        return self.reset_ok

    def hung_call(self) -> HungCall | None:
        return self.hung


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
def exe(tmp_path: Path) -> Path:
    path = tmp_path / "Challenge P1 100K" / "terminal64.exe"
    path.parent.mkdir()
    path.write_bytes(b"")
    return path


@pytest.fixture
def data_dir(tmp_path: Path) -> Path:
    path = tmp_path / "data"
    path.mkdir()
    return path


def own(data_dir: Path, exe: Path, *procs: ProcessId) -> None:
    """Record ``procs`` as started by the app (mt5_terminals.json, as mark_started does)."""
    terminals = [{"exe": str(exe), "pid": p.pid, "created": p.created, "hidden": []} for p in procs]
    (data_dir / OWNED_FILE).write_text(json.dumps({"terminals": terminals}), encoding="utf-8")


def add_account(session: Session, exe: Path, login: int = 7000) -> Account:
    account = Account(
        name=f"Challenge {login}",
        firm="FundedNext",
        program="Stellar 2-Step",
        phase=AccountPhase.PHASE_1.value,
        login=login,
        server="FundedNext-Server",
        terminal_path=str(exe),
        starting_balance=Decimal("100000.00"),
        currency="USD",
    )
    session.add(account)
    session.commit()
    return account


def add_trade(session: Session, account: Account) -> None:
    session.add(
        Trade(
            account_id=account.id,
            position_id=1,
            symbol="EURUSD",
            direction="buy",
            open_time=AT - timedelta(days=1),
            entry_price=Decimal("1.1"),
            volume=Decimal("0.1"),
            status="open",
        )
    )
    session.commit()


def add_log(
    session: Session,
    account: Account,
    at: datetime,
    *,
    ok: bool,
    code: str | None = None,
    message: str | None = None,
) -> SyncLog:
    log = SyncLog(
        account_id=account.id,
        started_at=at,
        finished_at=at + timedelta(seconds=2),
        ok=ok,
        error_code=code,
        error_message=message,
    )
    session.add(log)
    session.commit()
    return log


def loading_streak(session: Session, account: Account, cycles: int, end: datetime) -> SyncLog:
    """``cycles`` terminal_loading attempts one minute apart, the last at ``end``."""
    log: SyncLog | None = None
    for i in reversed(range(cycles)):
        log = add_log(
            session,
            account,
            end - timedelta(minutes=i),
            ok=False,
            code="terminal_loading",
            message="no deal history yet although the account has a balance (history empty)",
        )
    assert log is not None
    return log


def watchdog(data_dir: Path, procs: FakeProcs) -> TerminalWatchdog:
    return TerminalWatchdog(data_dir, procs, stop_wait_s=0, sleep=lambda _: None)


def timeout_log(session: Session, account: Account, at: datetime = AT) -> SyncLog:
    return add_log(
        session,
        account,
        at,
        ok=False,
        code="timeout",
        message="previous MT5 call history_orders_get(ticket=1) still running",
    )


# --- triggers --------------------------------------------------------------------------------


def test_relaunch_on_timeout_stops_our_terminal_and_resets_the_connection(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    src = FakeSource()

    with caplog.at_level(logging.WARNING, logger="app.worker.terminal_watchdog"):
        dog = watchdog(data_dir, procs)
        dog.after_sync(session, account, timeout_log(session, account), src, AT)

    assert procs.terminated == [OURS]
    assert src.resets == 1
    event = latest_events(data_dir)[account.id]
    assert (event.reason, event.at) == (RestartReason.UNRESPONSIVE, AT)
    assert f"Account {account.id}" in caplog.text
    assert str(exe) in caplog.text
    assert "unresponsive: timeout" in caplog.text


def test_a_timeout_caused_by_another_terminals_hung_call_triggers_nothing(
    session: Session, exe: Path, data_dir: Path, tmp_path: Path
) -> None:
    """The hung-call guard is source-wide: account B fails with «previous MT5 call still
    running» while account A's terminal hangs. B's healthy terminal must not be stopped."""
    account = add_account(session, exe)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    src = FakeSource(hung=HungCall(tmp_path / "other" / "terminal64.exe", "shutdown"))

    watchdog(data_dir, procs).after_sync(session, account, timeout_log(session, account), src, AT)

    assert (procs.terminated, src.resets) == ([], 0)
    assert account.id not in latest_events(data_dir)


def test_a_timeout_of_this_terminals_own_hung_call_relaunches(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    src = FakeSource(hung=HungCall(exe, "history_deals_get(position=1)"))

    watchdog(data_dir, procs).after_sync(session, account, timeout_log(session, account), src, AT)

    assert procs.terminated == [OURS]


def test_ipc_timeout_on_initialize_is_unresponsive(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    log = add_log(
        session,
        account,
        AT,
        ok=False,
        code="timeout",
        message="initialize failed: IPC timeout (MT5 -10005)",
    )

    watchdog(data_dir, procs).after_sync(session, account, log, FakeSource(), AT)

    assert procs.terminated == [OURS]
    assert latest_events(data_dir)[account.id].reason == RestartReason.UNRESPONSIVE


@pytest.mark.parametrize("code", ["timeout", "terminal_start_failed", "mt5_error"])
def test_dead_terminal_is_not_killed_only_reset(
    session: Session, exe: Path, data_dir: Path, code: str
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs()  # nothing runs at the path
    src = FakeSource()
    log = add_log(session, account, AT, ok=False, code=code, message="x")

    watchdog(data_dir, procs).after_sync(session, account, log, src, AT)

    assert procs.terminated == []
    assert src.resets == 1
    assert latest_events(data_dir)[account.id].reason == RestartReason.DEAD


def test_relaunch_on_empty_history_for_more_than_three_cycles_with_db_trades(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    add_trade(session, account)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    log = loading_streak(session, account, 4, AT)

    watchdog(data_dir, procs).after_sync(session, account, log, FakeSource(), AT)

    assert procs.terminated == [OURS]
    assert latest_events(data_dir)[account.id].reason == RestartReason.EMPTY_HISTORY


def test_terminal_not_ready_counts_as_empty_history(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    add_trade(session, account)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    loading_streak(session, account, 3, AT - timedelta(minutes=1))
    log = add_log(session, account, AT, ok=False, code="terminal_not_ready", message="x")

    watchdog(data_dir, procs).after_sync(session, account, log, FakeSource(), AT)

    assert procs.terminated == [OURS]


def test_no_relaunch_at_three_empty_cycles(session: Session, exe: Path, data_dir: Path) -> None:
    account = add_account(session, exe)
    add_trade(session, account)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    add_log(session, account, AT - timedelta(minutes=5), ok=True)
    log = loading_streak(session, account, 3, AT)

    watchdog(data_dir, procs).after_sync(session, account, log, FakeSource(), AT)

    assert procs.terminated == []
    assert account.id not in latest_events(data_dir)


def test_no_relaunch_on_empty_history_without_db_trades(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    log = loading_streak(session, account, 8, AT)

    watchdog(data_dir, procs).after_sync(session, account, log, FakeSource(), AT)

    assert procs.terminated == []
    assert account.id not in latest_events(data_dir)


def test_the_empty_history_streak_restarts_after_a_relaunch(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    add_trade(session, account)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    dog = watchdog(data_dir, procs)
    dog.after_sync(session, account, loading_streak(session, account, 4, AT), FakeSource(), AT)
    assert procs.terminated == [OURS]

    procs.procs = {ProcessId(300, 3)}
    own(data_dir, exe, ProcessId(300, 3))
    later = AT + timedelta(minutes=1)
    log = add_log(session, account, later, ok=False, code="terminal_loading", message="x")
    dog.after_sync(session, account, log, FakeSource(), later)

    assert procs.terminated == [OURS]  # 1 cycle since the relaunch, not 5


def test_a_successful_sync_triggers_nothing(session: Session, exe: Path, data_dir: Path) -> None:
    account = add_account(session, exe)
    procs = FakeProcs()
    src = FakeSource()
    log = add_log(session, account, AT, ok=True)

    watchdog(data_dir, procs).after_sync(session, account, log, src, AT)

    assert (procs.terminated, src.resets) == ([], 0)
    assert account.id not in latest_events(data_dir)


@pytest.mark.parametrize("code", ["login_failed", "password_missing", "terminal_not_found"])
def test_configuration_errors_trigger_nothing(
    session: Session, exe: Path, data_dir: Path, code: str
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs()
    src = FakeSource()
    log = add_log(session, account, AT, ok=False, code=code, message="x")

    watchdog(data_dir, procs).after_sync(session, account, log, src, AT)

    assert (procs.terminated, src.resets) == ([], 0)


# --- safety ----------------------------------------------------------------------------------


def test_a_terminal_not_started_by_the_app_is_never_killed(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OWNER})
    own(data_dir, exe, OURS)  # an older terminal of ours, gone; the owner's runs now
    src = FakeSource()

    with caplog.at_level(logging.WARNING, logger="app.worker.terminal_watchdog"):
        dog = watchdog(data_dir, procs)
        dog.after_sync(session, account, timeout_log(session, account), src, AT)

    assert procs.terminated == []
    assert src.resets == 0
    assert "terminal not started by the app; not restarted" in caplog.text
    assert latest_events(data_dir)[account.id].reason == RestartReason.SKIPPED_NOT_OURS
    assert load_state(data_dir)[account.id].relaunches == ()


def test_a_mixed_set_with_an_owner_terminal_is_never_killed(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OWNER, OURS})
    own(data_dir, exe, OURS)

    watchdog(data_dir, procs).after_sync(
        session, account, timeout_log(session, account), FakeSource(), AT
    )

    assert procs.terminated == []


def test_the_watchdog_never_raises(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs(fail_list=True)

    with caplog.at_level(logging.ERROR, logger="app.worker.terminal_watchdog"):
        watchdog(data_dir, procs).after_sync(
            session, account, timeout_log(session, account), FakeSource(), AT
        )

    assert "watchdog" in caplog.text.lower()


def test_without_process_access_nothing_happens(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    src = FakeSource()
    TerminalWatchdog(data_dir, None).after_sync(
        session, account, timeout_log(session, account), src, AT
    )
    assert src.resets == 0


# --- rate limit and persistence ----------------------------------------------------------------


def _trigger(
    dog: TerminalWatchdog, session: Session, account: Account, procs: FakeProcs, data_dir: Path,
    exe: Path, at: datetime, pid: int,
) -> None:  # fmt: skip
    proc = ProcessId(pid, pid)
    procs.procs = {proc}
    own(data_dir, exe, proc)
    dog.after_sync(session, account, timeout_log(session, account, at), FakeSource(), at)


def test_a_fourth_trigger_within_an_hour_is_not_relaunched_and_the_window_rolls(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    assert RELAUNCH_LIMIT == 3
    account = add_account(session, exe)
    procs = FakeProcs()
    dog = watchdog(data_dir, procs)
    for i in range(3):
        _trigger(dog, session, account, procs, data_dir, exe, AT + timedelta(minutes=10 * i), i + 1)
    assert len(procs.terminated) == 3

    with caplog.at_level(logging.WARNING, logger="app.worker.terminal_watchdog"):
        _trigger(dog, session, account, procs, data_dir, exe, AT + timedelta(minutes=40), 10)
        _trigger(dog, session, account, procs, data_dir, exe, AT + timedelta(minutes=45), 11)
    assert len(procs.terminated) == 3
    assert latest_events(data_dir)[account.id].reason == RestartReason.LIMIT_REACHED
    assert caplog.text.count("limit") == 1  # logged once

    # 61 minutes after the first relaunch only two remain in the rolling hour.
    _trigger(dog, session, account, procs, data_dir, exe, AT + timedelta(minutes=61), 12)
    assert procs.terminated[-1] == ProcessId(12, 12)
    assert latest_events(data_dir)[account.id].reason == RestartReason.UNRESPONSIVE


def test_the_limit_survives_a_worker_restart(session: Session, exe: Path, data_dir: Path) -> None:
    account = add_account(session, exe)
    procs = FakeProcs()
    for i in range(3):
        # A new watchdog each time: like a worker restart between the relaunches.
        _trigger(
            watchdog(data_dir, procs), session, account, procs, data_dir, exe,
            AT + timedelta(minutes=i), i + 1,
        )  # fmt: skip
    reloaded = load_state(data_dir)[account.id]
    assert len(reloaded.relaunches) == 3

    _trigger(
        watchdog(data_dir, procs), session, account, procs, data_dir, exe,
        AT + timedelta(minutes=5), 9,
    )  # fmt: skip
    assert len(procs.terminated) == 3


def test_a_broken_state_file_is_treated_as_empty(data_dir: Path) -> None:
    restarts_path(data_dir).write_text("{oops", encoding="utf-8")
    assert load_state(data_dir) == {}
    assert latest_events(data_dir) == {}


# --- the sync loop -----------------------------------------------------------------------------


@dataclass
class SpyWatchdog:
    seen: list[tuple[int, bool | None, str | None]] = field(default_factory=list)
    explode: bool = False

    def after_sync(
        self, session: Session, account: Account, log: SyncLog, source: Any, at: datetime
    ) -> None:
        self.seen.append((account.id, log.ok, log.error_code))
        if self.explode:
            raise RuntimeError("boom")


def _fixture_accounts(session: Session) -> tuple[Account, Account]:
    common: dict[str, Any] = {
        "firm": "FundedNext",
        "program": "Stellar 2-Step",
        "phase": AccountPhase.PHASE_1.value,
        "server": "FundedNext-Server",
        "terminal_path": "D:\\MT5\\fn\\terminal64.exe",
        "starting_balance": Decimal("100000.00"),
        "currency": "USD",
    }
    ok = Account(name="A ok", login=51234567, **common)
    failing = Account(name="B fail", login=51234569, **common)
    session.add_all([ok, failing])
    session.commit()
    return ok, failing


def test_the_sync_loop_hands_each_attempt_to_the_watchdog(
    factory: sessionmaker[Session], session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok, failing = _fixture_accounts(session)
    monkeypatch.setattr(sync_job, "sync_account", _sync_with_password)
    spy = SpyWatchdog()
    src = FixtureMt5Source.from_file(FIXTURES / "basic_week.json")

    synced = sync_job.run_sync_cycle(
        factory,
        src,
        now=lambda: datetime(2026, 10, 23, 10, 0, tzinfo=UTC),
        symbols_getter=lambda: SYMBOLS,
        rules_getter=get_rules,
        watchdog=spy,
    )

    assert synced == [ok.id, failing.id]
    assert [s[0] for s in spy.seen] == [ok.id, failing.id]
    assert spy.seen[0][1] is True
    assert spy.seen[1][1] is False  # login mismatch with the fixture account


def test_a_raising_watchdog_never_stops_the_sync_loop(
    factory: sessionmaker[Session], session: Session, monkeypatch: pytest.MonkeyPatch
) -> None:
    ok, failing = _fixture_accounts(session)
    monkeypatch.setattr(sync_job, "sync_account", _sync_with_password)
    spy = SpyWatchdog(explode=True)

    synced = sync_job.run_sync_cycle(
        factory,
        FixtureMt5Source.from_file(FIXTURES / "basic_week.json"),
        now=lambda: datetime(2026, 10, 23, 10, 0, tzinfo=UTC),
        symbols_getter=lambda: SYMBOLS,
        watchdog=spy,
    )

    assert synced == [ok.id, failing.id]
    assert len(spy.seen) == 2


def _sync_with_password(*args: Any, **kwargs: Any) -> SyncLog:
    from app.services.sync import sync_account

    return sync_account(*args, **kwargs, password_for=password)


# --- status API --------------------------------------------------------------------------------


def test_status_api_exposes_the_latest_restart(
    app: FastAPI, client: TestClient, session: Session, exe: Path, data_dir: Path
) -> None:
    restarted = add_account(session, exe, login=7001)
    quiet = add_account(session, exe, login=7002)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    watchdog(data_dir, procs).after_sync(
        session, restarted, timeout_log(session, restarted), FakeSource(), AT
    )
    add_log(session, quiet, AT, ok=True)

    app.dependency_overrides[sync_status_api.utc_now] = lambda: AT + timedelta(seconds=5)
    app.dependency_overrides[sync_status_api.terminal_restart_states] = lambda: load_state(data_dir)
    try:
        items = {i["account_id"]: i for i in client.get("/api/sync/status").json()["items"]}
    finally:
        app.dependency_overrides.pop(sync_status_api.utc_now, None)
        app.dependency_overrides.pop(sync_status_api.terminal_restart_states, None)

    assert items[restarted.id]["terminal_restarted_at"] == "2026-12-07T10:00:00Z"
    assert items[restarted.id]["terminal_restart_reason"] == "unresponsive"
    assert items[quiet.id]["terminal_restarted_at"] is None
    assert items[quiet.id]["terminal_restart_reason"] is None


def test_status_api_reads_the_data_dir_by_default(
    app: FastAPI, client: TestClient, session: Session, exe: Path
) -> None:
    add_account(session, exe, login=7003)
    item = client.get("/api/sync/status").json()["items"][0]
    assert "terminal_restarted_at" in item
    assert "terminal_restart_reason" in item


# --- review round 1 ------------------------------------------------------------------------------


class HangingShutdownMt5(FakeMt5):
    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def shutdown(self) -> None:
        self.release.wait(5)
        super().shutdown()


def test_a_hung_shutdown_of_terminal_a_never_relaunches_terminal_b(
    session: Session, data_dir: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """CRITICAL review 1: a shutdown hangs in A's terminal (through ``_run`` directly); B's
    connect is refused by the hung-call guard with a timeout; B's terminal must stay."""
    monkeypatch.setattr(real, "SHUTDOWN_TIMEOUT_S", 0.05)
    exe_a = tmp_path / "A" / "terminal64.exe"
    exe_b = tmp_path / "B" / "terminal64.exe"
    for path in (exe_a, exe_b):
        path.parent.mkdir()
        path.write_bytes(b"")
    fake = HangingShutdownMt5()
    src, _ = make_source(fake)
    try:
        src.connect(str(exe_a), LOGIN, SecretStr("pw"), SERVER, timeout_s=1)
        src.shutdown()  # hangs inside A's terminal; shutdown never raises
        with pytest.raises(Mt5Error) as refused:
            src.connect(str(exe_b), LOGIN, SecretStr("pw"), SERVER, timeout_s=1)
        assert refused.value.code is Mt5ErrorCode.TIMEOUT
        hung = src.hung_call()
        assert hung is not None
        assert hung.exe == exe_a

        account_b = add_account(session, exe_b)
        procs = FakeProcs({OURS})
        own(data_dir, exe_b, OURS)
        message = refused.value.message
        log = add_log(session, account_b, AT, ok=False, code="timeout", message=message)
        watchdog(data_dir, procs).after_sync(session, account_b, log, src, AT)

        assert procs.terminated == []
        assert account_b.id not in latest_events(data_dir)
    finally:
        fake.release.set()


def test_a_hung_call_of_an_unknown_terminal_counts_as_elsewhere(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    src = FakeSource(hung=HungCall(None, "shutdown"))

    watchdog(data_dir, procs).after_sync(session, account, timeout_log(session, account), src, AT)

    assert (procs.terminated, src.resets) == ([], 0)


def test_no_transaction_stays_open_while_the_terminal_is_stopped(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    add_trade(session, account)
    procs = FakeProcs({OURS}, session=session)
    own(data_dir, exe, OURS)
    log = loading_streak(session, account, 4, AT)

    watchdog(data_dir, procs).after_sync(session, account, log, FakeSource(), AT)

    assert procs.in_transaction == [False]


def _write_state(data_dir: Path, account_id: int, relaunches: list[Any]) -> None:
    data = {"accounts": {str(account_id): {"relaunches": relaunches}}}
    restarts_path(data_dir).write_text(json.dumps(data), encoding="utf-8")


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


def test_bad_relaunch_timestamps_are_dropped_one_by_one(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    times = [_iso(AT - timedelta(minutes=m)) for m in (30, 20, 10)]
    _write_state(data_dir, account.id, ["not a time", 17, *times])
    assert len(load_state(data_dir)[account.id].relaunches) == 3

    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    dog = watchdog(data_dir, procs)
    dog.after_sync(session, account, timeout_log(session, account), FakeSource(), AT)

    assert procs.terminated == []  # still 3 valid relaunches in the hour
    assert latest_events(data_dir)[account.id].reason == RestartReason.LIMIT_REACHED


def test_a_corrupt_state_file_fails_closed_and_is_quarantined(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, exe)
    restarts_path(data_dir).write_text('{"accounts": [oops', encoding="utf-8")
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    dog = watchdog(data_dir, procs)

    with caplog.at_level(logging.ERROR, logger="app.worker.terminal_watchdog"):
        dog.after_sync(session, account, timeout_log(session, account), FakeSource(), AT)

    assert procs.terminated == []
    bad = data_dir / "terminal_watchdog.json.bad"
    assert bad.read_text(encoding="utf-8") == '{"accounts": [oops'
    assert "terminal_watchdog.json" in caplog.text
    # Still closed within the hour after the quarantine, open again after it.
    later = AT + timedelta(minutes=30)
    dog.after_sync(session, account, timeout_log(session, account, later), FakeSource(), later)
    assert procs.terminated == []
    after = AT + timedelta(minutes=61)
    dog.after_sync(session, account, timeout_log(session, account, after), FakeSource(), after)
    assert procs.terminated == [OURS]


def test_an_unreadable_state_file_fails_closed_without_a_rewrite(
    session: Session,
    exe: Path,
    data_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    account = add_account(session, exe)
    _write_state(data_dir, account.id, [])
    before = restarts_path(data_dir).read_text(encoding="utf-8")

    def locked(path: Path) -> str:
        raise PermissionError("in use")

    monkeypatch.setattr(terminal_restarts, "_read_text", locked)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    with caplog.at_level(logging.ERROR, logger="app.worker.terminal_watchdog"):
        watchdog(data_dir, procs).after_sync(
            session, account, timeout_log(session, account), FakeSource(), AT
        )

    assert procs.terminated == []
    assert "unreadable" in caplog.text
    monkeypatch.undo()
    assert restarts_path(data_dir).read_text(encoding="utf-8") == before


def test_a_dead_reset_does_not_use_the_relaunch_budget(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs()
    dog = watchdog(data_dir, procs)
    for i in range(4):
        at = AT + timedelta(minutes=i)
        dog.after_sync(session, account, timeout_log(session, account, at), FakeSource(), at)
    state = load_state(data_dir)[account.id]
    assert state.relaunches == ()
    assert state.last_relaunch is not None
    assert state.last_relaunch.reason == RestartReason.DEAD

    procs.procs = {OURS}
    own(data_dir, exe, OURS)
    at = AT + timedelta(minutes=5)
    dog.after_sync(session, account, timeout_log(session, account, at), FakeSource(), at)
    assert procs.terminated == [OURS]


def test_a_stuck_process_counts_gets_no_reset_and_an_error(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Round 2: every stop attempt counts; while the terminal still runs, the hung thread is
    never abandoned (no reset_connection)."""
    account = add_account(session, exe)
    procs = FakeProcs({OURS}, stuck=True)
    own(data_dir, exe, OURS)
    src = FakeSource()

    with caplog.at_level(logging.WARNING, logger="app.worker.terminal_watchdog"):
        watchdog(data_dir, procs).after_sync(
            session, account, timeout_log(session, account), src, AT
        )

    assert src.resets == 0
    assert load_state(data_dir)[account.id].relaunches == (AT,)
    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert "did not stop" in errors[0].getMessage()


def test_failed_stops_use_the_budget_and_repeat_quietly(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs({OURS}, stuck=True)
    own(data_dir, exe, OURS)
    dog = watchdog(data_dir, procs)

    with caplog.at_level(logging.WARNING, logger="app.worker.terminal_watchdog"):
        for i in range(4):
            at = AT + timedelta(minutes=i)
            dog.after_sync(session, account, timeout_log(session, account, at), FakeSource(), at)

    assert len(load_state(data_dir)[account.id].relaunches) == 3
    assert latest_events(data_dir)[account.id].reason == RestartReason.LIMIT_REACHED
    stop_errors = [r for r in caplog.records if "did not stop" in r.getMessage()]
    assert len(stop_errors) == 1  # repeated failures within the hour log at DEBUG


def test_the_attempt_is_recorded_before_the_stop(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    seen: list[tuple[datetime, ...]] = []

    class Recording(FakeProcs):
        def terminate(self, proc: ProcessId) -> bool:
            seen.append(load_state(data_dir)[account.id].relaunches)
            return super().terminate(proc)

    procs = Recording({OURS})
    own(data_dir, exe, OURS)
    watchdog(data_dir, procs).after_sync(
        session, account, timeout_log(session, account), FakeSource(), AT
    )

    assert seen == [(AT,)]


def test_a_failing_save_never_reopens_the_budget(
    session: Session, exe: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = add_account(session, exe)
    procs = FakeProcs()
    dog = watchdog(data_dir, procs)

    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(terminal_watchdog, "save_account", broken)
    for i in range(3):
        _trigger(dog, session, account, procs, data_dir, exe, AT + timedelta(minutes=i), i + 1)
    assert len(procs.terminated) == 3
    for i in range(3, 6):
        _trigger(dog, session, account, procs, data_dir, exe, AT + timedelta(minutes=i), i + 1)
    assert len(procs.terminated) == 3


def test_a_failing_fresh_start_after_quarantine_still_blocks(
    session: Session, exe: Path, data_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    account = add_account(session, exe)
    restarts_path(data_dir).write_text("{oops", encoding="utf-8")
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    dog = watchdog(data_dir, procs)

    def broken(*args: object, **kwargs: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(terminal_watchdog, "start_fresh", broken)
    dog.after_sync(session, account, timeout_log(session, account), FakeSource(), AT)
    monkeypatch.undo()
    later = AT + timedelta(minutes=5)
    dog.after_sync(session, account, timeout_log(session, account, later), FakeSource(), later)

    assert procs.terminated == []
    assert (data_dir / "terminal_watchdog.json.bad").read_text(encoding="utf-8") == "{oops"


def test_invalid_utf8_state_is_quarantined_by_the_watchdog(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    restarts_path(data_dir).write_bytes(b"\xff\xfe\x80 not utf-8")
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)

    watchdog(data_dir, procs).after_sync(
        session, account, timeout_log(session, account), FakeSource(), AT
    )

    assert procs.terminated == []  # fail closed: the budget is unknown
    bad = data_dir / "terminal_watchdog.json.bad"
    assert bad.read_bytes() == b"\xff\xfe\x80 not utf-8"
    assert latest_events(data_dir)[account.id].reason == RestartReason.LIMIT_REACHED


def test_invalid_utf8_state_never_breaks_the_status_api(
    app: FastAPI, client: TestClient, session: Session, exe: Path, data_dir: Path
) -> None:
    add_account(session, exe, login=7020)
    restarts_path(data_dir).write_bytes(b"\xff\xfe\x80 not utf-8")
    app.dependency_overrides[sync_status_api.terminal_restart_states] = lambda: load_state(data_dir)
    try:
        response = client.get("/api/sync/status")
    finally:
        app.dependency_overrides.pop(sync_status_api.terminal_restart_states, None)
    assert response.status_code == 200
    assert response.json()["items"][0]["terminal_restart_reason"] is None


def test_a_foreign_hung_call_refusing_many_cycles_is_reported_once(
    session: Session, exe: Path, data_dir: Path, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    account = add_account(session, exe)
    other = tmp_path / "other" / "terminal64.exe"
    src = FakeSource(hung=HungCall(other, "shutdown"))
    procs = FakeProcs({OURS})
    dog = watchdog(data_dir, procs)

    with caplog.at_level(logging.WARNING, logger="app.worker.terminal_watchdog"):
        for i in range(5):
            at = AT + timedelta(minutes=i)
            dog.after_sync(session, account, timeout_log(session, account, at), src, at)
        assert "restart" not in caplog.text
        for i in range(5, 9):
            at = AT + timedelta(minutes=i)
            dog.after_sync(session, account, timeout_log(session, account, at), src, at)

    lines = [r.getMessage() for r in caplog.records if "worker" in r.getMessage()]
    assert len(lines) == 1
    assert str(other) in lines[0]
    assert (procs.terminated, src.resets) == ([], 0)


def test_skip_and_limit_events_keep_the_last_real_relaunch(
    app: FastAPI, client: TestClient, session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe, login=7010)
    procs = FakeProcs({OURS})
    own(data_dir, exe, OURS)
    dog = watchdog(data_dir, procs)
    dog.after_sync(session, account, timeout_log(session, account), FakeSource(), AT)
    procs.procs = {OWNER}  # the owner opened the terminal himself
    skip_at = AT + timedelta(minutes=5)
    dog.after_sync(session, account, timeout_log(session, account, skip_at), FakeSource(), skip_at)

    state = load_state(data_dir)[account.id]
    assert state.last_relaunch is not None
    assert (state.last_relaunch.reason, state.last_relaunch.at) == (RestartReason.UNRESPONSIVE, AT)
    assert state.last_event is not None
    assert state.last_event.reason == RestartReason.SKIPPED_NOT_OURS

    def status_at(now: datetime) -> dict[str, Any]:
        app.dependency_overrides[sync_status_api.utc_now] = lambda: now
        app.dependency_overrides[sync_status_api.terminal_restart_states] = lambda: load_state(
            data_dir
        )
        try:
            items = client.get("/api/sync/status").json()["items"]
        finally:
            app.dependency_overrides.pop(sync_status_api.utc_now, None)
            app.dependency_overrides.pop(sync_status_api.terminal_restart_states, None)
        item: dict[str, Any] = next(i for i in items if i["account_id"] == account.id)
        return item

    within = status_at(AT + timedelta(minutes=10))
    assert (within["terminal_restart_reason"], within["terminal_restarted_at"]) == (
        "unresponsive",
        "2026-12-07T10:00:00Z",
    )
    later = status_at(AT + timedelta(minutes=31))
    assert (later["terminal_restart_reason"], later["terminal_restarted_at"]) == (
        "skipped_not_ours",
        "2026-12-07T10:05:00Z",
    )


# --- review round 3 (2026-12-08) ---------------------------------------------------------------


def test_a_failed_stop_is_not_shown_as_a_relaunch(
    session: Session, exe: Path, data_dir: Path
) -> None:
    """The stop is denied: the budget is used, but the status bar must not say «перезапущено»."""
    account = add_account(session, exe)
    procs = FakeProcs({OURS}, stuck=True)
    own(data_dir, exe, OURS)

    watchdog(data_dir, procs).after_sync(
        session, account, timeout_log(session, account), FakeSource(), AT
    )

    state = load_state(data_dir)[account.id]
    assert state.relaunches == (AT,)
    assert state.last_relaunch is None
    assert latest_events(data_dir)[account.id].reason == RestartReason.STOP_FAILED
    shown = terminal_restarts.shown_event(state, AT)
    assert shown is not None
    assert shown.reason == RestartReason.STOP_FAILED


def test_a_successful_stop_is_shown_as_a_relaunch(
    session: Session, exe: Path, data_dir: Path
) -> None:
    account = add_account(session, exe)
    own(data_dir, exe, OURS)

    watchdog(data_dir, FakeProcs({OURS})).after_sync(
        session, account, timeout_log(session, account), FakeSource(), AT
    )

    last = load_state(data_dir)[account.id].last_relaunch
    assert last is not None
    assert last.reason == RestartReason.UNRESPONSIVE


def test_a_dead_reset_never_abandons_a_running_call(
    session: Session, exe: Path, data_dir: Path
) -> None:
    """No process seen (maybe the list was wrong): a still-running call must be kept."""
    account = add_account(session, exe)
    src = FakeSource()

    watchdog(data_dir, FakeProcs()).after_sync(
        session, account, timeout_log(session, account), src, AT
    )

    assert src.abandon_flags == [False]


def test_a_process_gone_before_the_stop_counts_as_stopped(
    session: Session, exe: Path, data_dir: Path
) -> None:
    """It exited between the listing and TerminateProcess: the connection is reset."""
    account = add_account(session, exe)

    class Gone(FakeProcs):
        def terminate(self, proc: ProcessId) -> bool:
            self.procs.discard(proc)
            return False

    own(data_dir, exe, OURS)
    src = FakeSource()
    watchdog(data_dir, Gone({OURS})).after_sync(
        session, account, timeout_log(session, account), src, AT
    )

    assert src.resets == 1
    last = load_state(data_dir)[account.id].last_relaunch
    assert last is not None
    assert last.reason == RestartReason.UNRESPONSIVE


def test_a_dead_reset_blocked_by_a_running_call_is_not_shown_as_a_relaunch(
    session: Session, exe: Path, data_dir: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The process is gone but its call never returned: not reset, not «перезапущено»; logged
    once per hour, and repeats wait only briefly."""
    account = add_account(session, exe)
    src = FakeSource(reset_ok=False)
    dog = watchdog(data_dir, FakeProcs())

    with caplog.at_level(logging.WARNING, logger="app.worker.terminal_watchdog"):
        for i in range(3):
            at = AT + timedelta(minutes=i)
            dog.after_sync(session, account, timeout_log(session, account, at), src, at)

    state = load_state(data_dir)[account.id]
    assert state.last_relaunch is None
    assert state.relaunches == ()
    assert latest_events(data_dir)[account.id].reason == RestartReason.STOP_FAILED
    blocked = [r for r in caplog.records if "is still running" in r.getMessage()]
    assert len(blocked) == 1
    assert src.joins[0] > src.joins[1]
    assert src.joins[1] == src.joins[2]
