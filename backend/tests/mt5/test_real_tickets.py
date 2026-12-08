"""MT5 errors name the ticket / position they were about (watchdog work, 2026-12-08), and the
connection state can be reset after the watchdog stopped a hung terminal.

Owner case 2026-12-07: ``history_orders_get(ticket=…)`` failed with -2 «Terminal: Invalid
params» six cycles in a row and the log never said which ticket.
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path

import pytest

from app.mt5.errors import Mt5Error, Mt5ErrorCode
from tests.mt5.test_real import FakeMt5, connect, make_source


@pytest.fixture
def terminal(tmp_path: Path) -> Path:
    exe = tmp_path / "terminal64.exe"
    exe.write_bytes(b"")
    return exe


def test_opening_order_error_names_the_ticket(terminal: Path) -> None:
    fake = FakeMt5()
    src, _ = make_source(fake)
    connect(src, terminal)
    fake.orders = None
    fake.error = (-2, "Terminal: Invalid params")

    with pytest.raises(Mt5Error) as err:
        src.opening_order(123)

    assert err.value.code is Mt5ErrorCode.MT5_ERROR
    assert err.value.mt5_code == -2
    assert err.value.message == (
        "history_orders_get(ticket=123) failed: Terminal: Invalid params (MT5 -2)"
    )


def test_position_deals_error_names_the_position(terminal: Path) -> None:
    fake = FakeMt5()
    src, _ = make_source(fake)
    connect(src, terminal)
    fake.deal_results = [(-2, "Terminal: Invalid params")]

    with pytest.raises(Mt5Error) as err:
        src.deals_for_position(777)

    assert "history_deals_get(position=777) failed" in err.value.message


def test_retry_log_line_names_the_ticket(terminal: Path, caplog: pytest.LogCaptureFixture) -> None:
    fake = FakeMt5()
    src, _ = make_source(fake)
    connect(src, terminal)
    fake.deal_results = [(-10001, "IPC send failed"), ()]

    with caplog.at_level(logging.WARNING, logger="app.mt5.real"):
        src.deals_for_position(4242)

    assert "history_deals_get(position=4242)" in caplog.text


def test_hung_call_guard_names_the_call_that_hangs(terminal: Path) -> None:
    fake = FakeMt5()
    src, _ = make_source(fake, call_timeout_s=0.05)
    connect(src, terminal)
    fake.hang = threading.Event()
    try:
        with pytest.raises(Mt5Error):
            src.deals_for_position(99)
        with pytest.raises(Mt5Error) as err:
            connect(src, terminal)
        assert err.value.code is Mt5ErrorCode.TIMEOUT
        assert "history_deals_get(position=99)" in err.value.message
    finally:
        fake.hang.set()


def test_reset_connection_unblocks_the_next_connect(terminal: Path) -> None:
    """After the watchdog stopped the terminal, the hung call returns and connect works."""
    fake = FakeMt5()
    src, _ = make_source(fake, call_timeout_s=0.05)
    connect(src, terminal)
    fake.hang = threading.Event()
    with pytest.raises(Mt5Error):
        src.deals(0, 1)
    fake.hang.set()  # the stopped terminal makes the stuck IPC call return
    fake.hang = None

    assert src.reset_connection(join_timeout_s=2) is True

    connect(src, terminal)
    assert src.open_positions() == []
    assert fake.init_calls == 2


def test_reset_connection_abandons_a_thread_that_never_returns(
    terminal: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeMt5()
    src, _ = make_source(fake, call_timeout_s=0.05)
    connect(src, terminal)
    release = threading.Event()
    fake.hang = release
    try:
        with pytest.raises(Mt5Error):
            src.deals(0, 1)
        fake.hang = None
        with caplog.at_level(logging.WARNING, logger="app.mt5.real"):
            src.reset_connection(join_timeout_s=0.01)
        assert "abandon" in caplog.text
        connect(src, terminal)  # no longer refused by the hung-call guard
        assert fake.init_calls == 2
    finally:
        release.set()


def test_reset_connection_without_module_is_a_no_op() -> None:
    from app.mt5.real import RealMt5Source

    RealMt5Source(None).reset_connection(join_timeout_s=0)


def test_hung_call_names_the_terminal_of_the_timed_out_call(terminal: Path) -> None:
    fake = FakeMt5()
    src, _ = make_source(fake, call_timeout_s=0.05)
    assert src.hung_call() is None
    connect(src, terminal)
    fake.hang = threading.Event()
    try:
        with pytest.raises(Mt5Error):
            src.deals(0, 1)
        hung = src.hung_call()
        assert hung is not None
        assert (hung.exe, hung.what) == (terminal, "history_deals_get")
    finally:
        fake.hang.set()
    fake.hang = None
    src.reset_connection(join_timeout_s=2)
    assert src.hung_call() is None


def test_abandoned_thread_warning_names_the_terminal(
    terminal: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeMt5()
    src, _ = make_source(fake, call_timeout_s=0.05)
    connect(src, terminal)
    release = threading.Event()
    fake.hang = release
    try:
        with pytest.raises(Mt5Error):
            src.deals(0, 1)
        with caplog.at_level(logging.WARNING, logger="app.mt5.real"):
            src.reset_connection(join_timeout_s=0.01)
        assert str(terminal) in caplog.text
    finally:
        release.set()


def test_reset_without_abandon_keeps_a_running_call(
    terminal: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Dead reset (review round 3): the process list may be wrong, so a call that is still
    inside the module is never abandoned; the hung-call guard keeps blocking."""
    fake = FakeMt5()
    src, _ = make_source(fake, call_timeout_s=0.05)
    connect(src, terminal)
    release = threading.Event()
    fake.hang = release
    try:
        with pytest.raises(Mt5Error):
            src.deals(0, 1)
        fake.hang = None
        with caplog.at_level(logging.WARNING, logger="app.mt5.real"):
            assert src.reset_connection(join_timeout_s=0.01, abandon=False) is False
        hung = src.hung_call()
        assert hung is not None
        assert hung.what == "history_deals_get"
        assert "not reset" in caplog.text
        assert fake.shutdown_calls == 0
    finally:
        release.set()


def test_reset_keeps_a_shutdown_that_hangs(
    terminal: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shutdown inside reset_connection times out: its thread stays tracked and logged."""
    from app.mt5 import real

    monkeypatch.setattr(real, "SHUTDOWN_TIMEOUT_S", 0.05)
    release = threading.Event()

    class HangingShutdown(FakeMt5):
        def shutdown(self) -> None:
            super().shutdown()
            release.wait(5)

    fake = HangingShutdown()
    src, _ = make_source(fake, call_timeout_s=0.05)
    connect(src, terminal)
    try:
        with caplog.at_level(logging.WARNING, logger="app.mt5.real"):
            assert src.reset_connection(join_timeout_s=0.01) is False
        hung = src.hung_call()
        assert hung is not None
        assert hung.what == "shutdown"
        assert "shutdown" in caplog.text
        assert str(terminal) in caplog.text
    finally:
        release.set()
