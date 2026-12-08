"""`Mt5Source` over the official ``MetaTrader5`` package (Windows only, read-only).

- The package is imported lazily, so this module imports fine on Linux/CI and in tests,
  which inject a fake module object instead.
- Only the read functions listed in `ALLOWED_FUNCTIONS` are ever touched; the guard tests
  check this and grep ``app`` for trading calls.
- Every call returning None is turned into a typed `Mt5Error` from ``last_error()``.
- Every call runs with a wall-clock timeout in a daemon thread; ``last_error()`` is read in
  that same thread (MT5 may keep it per thread). After a timeout the source is broken:
  calls fail fast, and nothing (not even ``connect``/``shutdown``) enters the module again
  while the timed-out thread is still inside it.
- Reads are retried once on transient IPC errors (safe: they don't change anything).
- A read about one ticket / position names it in the call label, so its error and log line
  say which one failed, e.g. ``history_orders_get(ticket=123) failed: ... (MT5 -2)``.
- ``reset_connection`` (terminal watchdog, after it stopped a hung terminal) drops the
  connection state, waiting a bounded time for a timed-out call to return.
- The password is passed to ``initialize`` only, never logged, and masked in every message.
"""

from __future__ import annotations

import importlib
import logging
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, Protocol, cast

from pydantic import SecretStr

from app.mt5.errors import (
    EMPTY_CODES,
    RES_E_FAIL,
    TRANSIENT_CODES,
    Mt5Error,
    Mt5ErrorCode,
    error_from_last_error,
    mask_secrets,
    split_last_error,
)
from app.mt5.source import (
    DEFAULT_CONNECT_TIMEOUT_S,
    match_prefixes,
    require_password,
    resolve_terminal,
    verify_account,
)
from app.mt5.types import (
    DIRECTIONS,
    Direction,
    RawAccountInfo,
    RawBar,
    RawDeal,
    RawOrder,
    RawPosition,
    RawQuote,
    RawSymbolSpec,
    RawTick,
    to_decimal,
)
from app.system.terminals import TerminalWindows

logger = logging.getLogger(__name__)

DEFAULT_CALL_TIMEOUT_S = 30.0
SHUTDOWN_TIMEOUT_S = 5.0
RETRY_DELAY_S = 0.5
# Extra wall-clock time on top of initialize's own timeout (terminal start-up).
CONNECT_GRACE_S = 15.0
# reset_connection: how long a timed-out call may take to return once its terminal stopped.
RESET_JOIN_S = 10.0

ALLOWED_FUNCTIONS = frozenset(
    {
        "initialize",
        "shutdown",
        "last_error",
        "account_info",
        "terminal_info",  # readiness: connected to the trade server (read-only)
        "symbol_info",
        "symbol_info_tick",
        "symbol_select",  # adds a symbol to Market Watch so it gets ticks; not trading
        "symbols_get",
        "history_deals_get",
        "history_orders_get",
        "positions_get",
        # Hypothetical required margin (PRD 6.8): only calculates, never places/checks orders.
        "order_calc_margin",
        # Hypothetical profit for the M5-09 loss-value check: only calculates, never trades.
        "order_calc_profit",
        # M8-16 MAE/MFE: price history (read-only).
        "copy_rates_range",
        "copy_ticks_range",
    }
)
# Module constants read besides the functions above (call arguments).
ALLOWED_CONSTANTS = frozenset(
    {"ORDER_TYPE_BUY", "ORDER_TYPE_SELL", "TIMEFRAME_M1", "COPY_TICKS_ALL"}
)


class Mt5Module(Protocol):
    """The subset of the ``MetaTrader5`` module we use (all read-only)."""

    def initialize(self, path: str, **kwargs: Any) -> bool: ...
    def shutdown(self) -> Any: ...
    def last_error(self) -> Any: ...
    def account_info(self) -> Any: ...
    def terminal_info(self) -> Any: ...
    def symbol_info(self, symbol: str) -> Any: ...
    def symbol_info_tick(self, symbol: str) -> Any: ...
    def symbol_select(self, symbol: str, enable: bool) -> Any: ...
    def symbols_get(self, *args: Any, **kwargs: Any) -> Any: ...
    def history_deals_get(self, *args: Any, **kwargs: Any) -> Any: ...
    def history_orders_get(self, *args: Any, **kwargs: Any) -> Any: ...
    def positions_get(self, *args: Any, **kwargs: Any) -> Any: ...
    def order_calc_margin(self, action: int, symbol: str, volume: float, price: float) -> Any: ...
    def order_calc_profit(
        self, action: int, symbol: str, volume: float, price_open: float, price_close: float
    ) -> Any: ...

    def copy_rates_range(
        self, symbol: str, timeframe: int, date_from: int, date_to: int
    ) -> Any: ...
    def copy_ticks_range(self, symbol: str, date_from: int, date_to: int, flags: int) -> Any: ...

    @property
    def TIMEFRAME_M1(self) -> int: ...  # noqa: N802 - MetaTrader5 module constant
    @property
    def COPY_TICKS_ALL(self) -> int: ...  # noqa: N802 - MetaTrader5 module constant
    @property
    def ORDER_TYPE_BUY(self) -> int: ...  # noqa: N802 - MetaTrader5 module constant
    @property
    def ORDER_TYPE_SELL(self) -> int: ...  # noqa: N802 - MetaTrader5 module constant


@dataclass(frozen=True)
class HungCall:
    """A module call still running after its timeout: its terminal (None: unknown) and label."""

    exe: Path | None
    what: str


def load_module() -> Mt5Module:
    try:
        module = importlib.import_module("MetaTrader5")
    except ImportError:
        raise Mt5Error(
            Mt5ErrorCode.MT5_ERROR,
            "MetaTrader5 Python package is not installed (it exists for Windows only)",
        ) from None
    return cast(Mt5Module, module)


def _int(obj: object, name: str, default: int = 0) -> int:
    value = getattr(obj, name, default)
    return default if value is None else int(value)


def _opt_int(obj: object, name: str) -> int | None:
    value = getattr(obj, name, None)
    return None if value is None else int(value)


def _dec(obj: object, name: str) -> Any:
    return to_decimal(getattr(obj, name, 0) or 0)


def _opt_dec(obj: object, name: str) -> Decimal | None:
    value = getattr(obj, name, None)
    return None if value is None else to_decimal(value)


def _str(obj: object, name: str) -> str:
    value = getattr(obj, name, "")
    return "" if value is None else str(value)


def account_from_mt5(obj: object) -> RawAccountInfo:
    return RawAccountInfo(
        login=_int(obj, "login"),
        server=_str(obj, "server"),
        balance=_dec(obj, "balance"),
        equity=_dec(obj, "equity"),
        currency=_str(obj, "currency"),
    )


def spec_from_mt5(obj: object) -> RawSymbolSpec:
    return RawSymbolSpec(
        name=_str(obj, "name"),
        digits=_int(obj, "digits"),
        contract_size=_dec(obj, "trade_contract_size"),
        tick_size=_dec(obj, "trade_tick_size"),
        tick_value=_dec(obj, "trade_tick_value"),
        volume_min=_dec(obj, "volume_min"),
        volume_step=_dec(obj, "volume_step"),
        volume_max=_dec(obj, "volume_max"),
        currency_profit=_str(obj, "currency_profit"),
        currency_margin=_str(obj, "currency_margin"),
        point=_opt_dec(obj, "point"),
        tick_value_loss=_opt_dec(obj, "trade_tick_value_loss"),
    )


def deal_from_mt5(obj: object) -> RawDeal:
    return RawDeal(
        ticket=_int(obj, "ticket"),
        order=_int(obj, "order"),
        position_id=_int(obj, "position_id"),
        time=_int(obj, "time"),
        time_msc=_int(obj, "time_msc"),
        type=_int(obj, "type"),
        entry=_int(obj, "entry"),
        reason=_opt_int(obj, "reason"),
        magic=_int(obj, "magic"),
        volume=_dec(obj, "volume"),
        price=_dec(obj, "price"),
        profit=_dec(obj, "profit"),
        commission=_dec(obj, "commission"),
        swap=_dec(obj, "swap"),
        fee=_dec(obj, "fee"),
        symbol=_str(obj, "symbol"),
        # DEAL_SL/DEAL_TP only exist in newer terminal builds.
        sl=_opt_dec(obj, "sl"),
        tp=_opt_dec(obj, "tp"),
    )


def order_from_mt5(obj: object) -> RawOrder:
    return RawOrder(
        ticket=_int(obj, "ticket"),
        position_id=_int(obj, "position_id"),
        time_setup=_int(obj, "time_setup"),
        time_setup_msc=_int(obj, "time_setup_msc"),
        type=_int(obj, "type"),
        state=_int(obj, "state"),
        volume_initial=_dec(obj, "volume_initial"),
        price_open=_dec(obj, "price_open"),
        sl=_dec(obj, "sl"),
        tp=_dec(obj, "tp"),
        symbol=_str(obj, "symbol"),
    )


def position_from_mt5(obj: object) -> RawPosition:
    return RawPosition(
        ticket=_int(obj, "ticket"),
        identifier=_int(obj, "identifier"),
        time=_int(obj, "time"),
        time_msc=_int(obj, "time_msc"),
        type=_int(obj, "type"),
        volume=_dec(obj, "volume"),
        price_open=_dec(obj, "price_open"),
        sl=_dec(obj, "sl"),
        tp=_dec(obj, "tp"),
        price_current=_dec(obj, "price_current"),
        profit=_dec(obj, "profit"),
        swap=_dec(obj, "swap"),
        symbol=_str(obj, "symbol"),
    )


class RealMt5Source:
    """One terminal at a time; the worker connects, reads and shuts down per account."""

    def __init__(
        self,
        module: Mt5Module | None = None,
        *,
        call_timeout_s: float = DEFAULT_CALL_TIMEOUT_S,
        retries: int = 1,
        retry_delay_s: float = RETRY_DELAY_S,
        windows: TerminalWindows | None = None,
    ) -> None:
        self._module = module
        # M8-12: hides the windows of terminals this source starts (None = leave them).
        self._windows = windows
        self._call_timeout_s = call_timeout_s
        self._retries = retries
        self._retry_delay_s = retry_delay_s
        self._connected = False
        self._broken: Mt5Error | None = None
        # Thread of the last module call; after a timeout it may still be inside the module.
        self._thread: threading.Thread | None = None
        self._thread_what = ""  # label of that call, for the hung-call message
        self._exe: Path | None = None  # terminal of the current connection
        # Terminal of the tracked thread's call. The hung-call guard is source-wide, so the
        # watchdog must know which terminal hangs before it blames the account whose
        # connect was refused; ``_refused_by`` keeps that answer after the thread ended.
        self._thread_exe: Path | None = None
        self._refused_by: HungCall | None = None

    # -- plumbing ---------------------------------------------------------------

    def _mt5(self) -> Mt5Module:
        if self._module is None:
            self._module = load_module()
        return self._module

    def _ensure_idle(self) -> None:
        """Never enter the module while a timed-out call is still running inside it."""
        if self._thread is not None and self._thread.is_alive():
            self._refused_by = HungCall(self._thread_exe, self._thread_what)
            raise Mt5Error(
                Mt5ErrorCode.TIMEOUT,
                f"previous MT5 call {self._thread_what} still running; restart the terminal/worker",
            )

    def _run[T](self, what: str, fn: Callable[[], T], timeout_s: float) -> T:
        """Run ``fn`` in a tracked daemon thread with a deadline."""
        self._ensure_idle()
        result: list[T] = []
        error: list[BaseException] = []
        done = threading.Event()

        def target() -> None:
            try:
                result.append(fn())
            except BaseException as exc:  # re-raised in the caller's thread
                error.append(exc)
            finally:
                done.set()

        thread = threading.Thread(target=target, name=f"mt5-{what}", daemon=True)
        self._thread = thread
        self._thread_what = what
        self._thread_exe = self._exe
        thread.start()
        if not done.wait(timeout_s):
            raise Mt5Error(
                Mt5ErrorCode.TIMEOUT, f"MT5 {what} did not answer within {timeout_s:g} s"
            )
        if error:
            raise error[0]
        return result[0]

    def _call(
        self,
        what: str,
        fn: Callable[[], Any],
        timeout_s: float | None = None,
        secrets: Iterable[str] = (),
    ) -> tuple[Any, tuple[int, str] | None]:
        """Call ``fn``; if it returns None/False, read ``last_error()`` in the SAME thread.

        MT5 may keep the last error per thread, so it must be read where the call failed.
        Returns ``(result, last_error)``; ``last_error`` is None when the call succeeded.
        """
        if self._broken is not None:
            raise Mt5Error(
                Mt5ErrorCode.TIMEOUT, f"MT5 connection is unusable after: {self._broken.message}"
            )
        mt5 = self._mt5()

        def call_and_error() -> tuple[Any, tuple[int, str] | None]:
            value = fn()
            if value is None or value is False:
                return value, split_last_error(mt5.last_error())
            return value, None

        try:
            return self._run(what, call_and_error, timeout_s or self._call_timeout_s)
        except Mt5Error as exc:
            if exc.code is Mt5ErrorCode.TIMEOUT:
                self._broken = exc
            raise
        except Exception as exc:  # the C extension raising: keep a short, masked message
            raise Mt5Error(
                Mt5ErrorCode.MT5_ERROR,
                f"{what} raised {type(exc).__name__}: {exc}",
                secrets=secrets,
            ) from None

    def _require_connected(self) -> None:
        if not self._connected:
            raise Mt5Error(Mt5ErrorCode.MT5_ERROR, "not connected to an MT5 terminal")

    def _read(self, what: str, fn: Callable[[], Any], *, empty_ok: bool) -> Any:
        """Call ``fn``; None -> None when MT5 says "nothing there" and ``empty_ok``, else error.

        Transient IPC failures are retried ``retries`` times (reads are idempotent).
        """
        self._require_connected()
        attempt = 0
        while True:
            result, last_error = self._call(what, fn)
            if result is not None:
                return result
            code, message = last_error if last_error is not None else (RES_E_FAIL, "no result")
            if empty_ok and code in EMPTY_CODES:
                return None
            if code in TRANSIENT_CODES and attempt < self._retries:
                attempt += 1
                logger.warning("MT5 %s failed (%s %s), retrying", what, code, message)
                time.sleep(self._retry_delay_s)
                continue
            raise error_from_last_error((code, message), during=what)

    # -- Mt5Source --------------------------------------------------------------

    def connect(
        self,
        terminal_path: str,
        login: int,
        password: SecretStr | None,
        server: str,
        timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S,
    ) -> RawAccountInfo:
        secret = require_password(login, password)
        exe = resolve_terminal(terminal_path)
        mt5 = self._mt5()
        if self._connected:
            self.shutdown()
        # A timed-out call still inside the module: refuse, keep the broken state.
        self._ensure_idle()
        self._broken = None
        self._refused_by = None
        self._exe = exe
        logger.info("MT5 connect: %s login=%s server=%s", exe, login, server)
        before = self._windows.snapshot(exe) if self._windows is not None else None

        def init() -> bool:
            return bool(
                mt5.initialize(
                    str(exe),
                    login=login,
                    password=secret,
                    server=server,
                    timeout=int(timeout_s * 1000),
                    portable=True,
                )
            )

        try:
            try:
                ok, last_error = self._call(
                    "initialize", init, timeout_s + CONNECT_GRACE_S, secrets=(secret,)
                )
            finally:  # also after a failed login or a timeout: it may have started one
                if self._windows is not None:
                    self._windows.started(exe, before)
            if not ok:
                code_msg = last_error if last_error is not None else (RES_E_FAIL, "failed")
                raise error_from_last_error(code_msg, during="initialize", secrets=(secret,))
            self._connected = True
            info = self.account_info()
            verify_account(info, login, server)
        except Mt5Error as exc:
            self.shutdown()
            # Message is already masked; re-mask defensively and drop the original chain.
            raise Mt5Error(
                exc.code, mask_secrets(exc.message, (secret,)), mt5_code=exc.mt5_code
            ) from None
        logger.info("MT5 connected: login=%s server=%s", info.login, info.server)
        return info

    def reset_connection(self, join_timeout_s: float = RESET_JOIN_S, abandon: bool = True) -> bool:
        """Forget the connection after the watchdog stopped the terminal; never raises.
        Returns False when a call is still tracked (not reset: the guard keeps blocking).

        A timed-out call usually returns once its terminal is gone: wait up to
        ``join_timeout_s`` for it, then shut the IPC link down. A call that still does not
        return is abandoned (logged), so the hung-call guard no longer blocks ``connect`` -
        unless ``abandon`` is False (dead reset: no process was seen, but the list may be
        wrong), then nothing is reset and the guard keeps blocking. A shutdown that itself
        hangs stays tracked the same way.
        """
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(join_timeout_s)
        if thread is not None and thread.is_alive() and not abandon:
            logger.warning(
                "MT5 call %s (terminal %s) still running; connection not reset",
                self._thread_what,
                self._thread_exe,
            )
            return False
        if thread is not None and thread.is_alive():
            # MetaTrader5 is not reentrant: the next connect may enter the module while this
            # thread is still inside it. Accepted only after its terminal was stopped.
            logger.warning(
                "MT5 call %s (terminal %s) still running after the terminal stopped; abandoning it",
                self._thread_what,
                self._thread_exe,
            )
        else:
            self.shutdown()
            after = self._thread
            if after is not None and after is not thread and after.is_alive():
                logger.warning(
                    "MT5 shutdown (terminal %s) still running after the reset; connect stays "
                    "blocked until it returns",
                    self._thread_exe,
                )
                self._refused_by = None
                self._broken = None
                self._connected = False
                return False
        self._thread = None
        self._thread_what = ""
        self._thread_exe = None
        self._refused_by = None
        self._broken = None
        self._connected = False
        return True

    def hung_call(self) -> HungCall | None:
        """The module call still running after its timeout (any tracked call, shutdown
        included), else the one that last refused a call; None when nothing hangs."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            return HungCall(self._thread_exe, self._thread_what)
        return self._refused_by

    def shutdown(self) -> None:
        if self._module is None:
            return
        mt5 = self._module
        try:
            self._run("shutdown", mt5.shutdown, SHUTDOWN_TIMEOUT_S)
        except Exception as exc:  # shutdown must never raise
            logger.warning("MT5 shutdown skipped/failed: %s", exc)
        self._connected = False

    def account_info(self) -> RawAccountInfo:
        obj = self._read("account_info", self._mt5().account_info, empty_ok=False)
        return account_from_mt5(obj)

    def terminal_connected(self) -> bool:
        obj = self._read("terminal_info", self._mt5().terminal_info, empty_ok=True)
        return bool(getattr(obj, "connected", False)) if obj is not None else False

    def _tick(self, symbol: str) -> Any:
        """``symbol_info_tick``; on an empty read select the symbol once and ask again."""
        mt5 = self._mt5()
        tick = self._read("symbol_info_tick", lambda: mt5.symbol_info_tick(symbol), empty_ok=True)
        if tick is None:
            # Not in Market Watch: select it (display only) and ask once more.
            self._read("symbol_select", lambda: mt5.symbol_select(symbol, True), empty_ok=True)
            tick = self._read(
                "symbol_info_tick", lambda: mt5.symbol_info_tick(symbol), empty_ok=True
            )
        return tick

    def server_tick_epoch(self, symbol: str) -> int | None:
        tick = self._tick(symbol)
        if tick is None:
            return None
        epoch = _int(tick, "time")
        return epoch or None

    def quote(self, symbol: str) -> RawQuote | None:
        """Latest bid/ask and server wall epoch; None without a usable tick (no price/time)."""
        tick = self._tick(symbol)
        if tick is None:
            return None
        quote = RawQuote(bid=_dec(tick, "bid"), ask=_dec(tick, "ask"), time=_int(tick, "time"))
        if quote.bid <= 0 or quote.ask <= 0 or quote.time <= 0:
            return None
        return quote

    def symbol_spec(self, symbol: str) -> RawSymbolSpec | None:
        mt5 = self._mt5()
        obj = self._read("symbol_info", lambda: mt5.symbol_info(symbol), empty_ok=True)
        return None if obj is None else spec_from_mt5(obj)

    def symbols_matching(self, prefixes: Iterable[str]) -> list[RawSymbolSpec]:
        objs = self._read("symbols_get", self._mt5().symbols_get, empty_ok=True) or ()
        by_name = {_str(o, "name"): o for o in objs}
        return [spec_from_mt5(by_name[n]) for n in match_prefixes(by_name, prefixes)]

    def deals(self, from_server_epoch: int, to_server_epoch: int) -> list[RawDeal]:
        mt5 = self._mt5()
        objs = self._read(
            "history_deals_get",
            lambda: mt5.history_deals_get(from_server_epoch, to_server_epoch),
            empty_ok=True,
        )
        deals = [deal_from_mt5(o) for o in objs or ()]
        deals.sort(key=lambda d: (d.time, d.ticket))
        return deals

    def deals_for_position(self, position_id: int) -> list[RawDeal]:
        mt5 = self._mt5()
        objs = self._read(
            f"history_deals_get(position={position_id})",
            lambda: mt5.history_deals_get(position=position_id),
            empty_ok=True,
        )
        deals = [deal_from_mt5(o) for o in objs or ()]
        deals.sort(key=lambda d: (d.time, d.ticket))
        return deals

    def rates_m1(self, symbol: str, from_server_epoch: int, to_server_epoch: int) -> list[RawBar]:
        mt5 = self._mt5()
        rows = self._read(
            "copy_rates_range",
            lambda: mt5.copy_rates_range(
                symbol, mt5.TIMEFRAME_M1, from_server_epoch, to_server_epoch
            ),
            empty_ok=True,
        )
        bars = [
            RawBar(
                time=int(r["time"]),
                high=to_decimal(r["high"]),
                low=to_decimal(r["low"]),
                spread=int(r["spread"]),
            )
            for r in (rows if rows is not None else ())
        ]
        bars.sort(key=lambda b: b.time)
        return bars

    def ticks(self, symbol: str, from_server_epoch: int, to_server_epoch: int) -> list[RawTick]:
        mt5 = self._mt5()
        rows = self._read(
            "copy_ticks_range",
            lambda: mt5.copy_ticks_range(
                symbol, from_server_epoch, to_server_epoch, mt5.COPY_TICKS_ALL
            ),
            empty_ok=True,
        )
        ticks = [
            RawTick(time_msc=int(r["time_msc"]), bid=to_decimal(r["bid"]), ask=to_decimal(r["ask"]))
            for r in (rows if rows is not None else ())
        ]
        ticks.sort(key=lambda t: t.time_msc)
        return ticks

    def opening_order(self, order_ticket: int) -> RawOrder | None:
        mt5 = self._mt5()
        objs = self._read(
            f"history_orders_get(ticket={order_ticket})",
            lambda: mt5.history_orders_get(ticket=order_ticket),
            empty_ok=True,
        )
        return order_from_mt5(objs[0]) if objs else None

    def open_positions(self) -> list[RawPosition]:
        objs = self._read("positions_get", self._mt5().positions_get, empty_ok=True)
        return [position_from_mt5(o) for o in objs or ()]

    def calc_margin(
        self, direction: Direction, symbol: str, volume: Decimal, price: Decimal
    ) -> Decimal:
        """``order_calc_margin``: required margin in account currency (read-only)."""
        if direction not in DIRECTIONS:
            raise ValueError(f"direction must be 'buy' or 'sell', got {direction!r}")
        mt5 = self._mt5()  # _read checks the connection before the module is called
        action = mt5.ORDER_TYPE_BUY if direction == "buy" else mt5.ORDER_TYPE_SELL
        result = self._read(
            "order_calc_margin",
            lambda: mt5.order_calc_margin(action, symbol, float(volume), float(price)),
            empty_ok=False,
        )
        return margin_from_mt5(result)

    def calc_profit(
        self,
        direction: Direction,
        symbol: str,
        volume: Decimal,
        price_open: Decimal,
        price_close: Decimal,
    ) -> Decimal:
        """``order_calc_profit``: hypothetical profit in account currency (read-only)."""
        if direction not in DIRECTIONS:
            raise ValueError(f"direction must be 'buy' or 'sell', got {direction!r}")
        mt5 = self._mt5()  # _read checks the connection before the module is called
        action = mt5.ORDER_TYPE_BUY if direction == "buy" else mt5.ORDER_TYPE_SELL
        result = self._read(
            "order_calc_profit",
            lambda: mt5.order_calc_profit(
                action, symbol, float(volume), float(price_open), float(price_close)
            ),
            empty_ok=False,
        )
        try:
            return to_decimal(result)
        except ValueError as exc:
            raise Mt5Error(Mt5ErrorCode.MT5_ERROR, f"order_calc_profit returned {exc}") from None


def margin_from_mt5(value: object) -> Decimal:
    """A finite, non-negative margin, else `Mt5Error(mt5_error)` (never a silent zero)."""
    try:
        margin = to_decimal(value)
    except ValueError as exc:
        raise Mt5Error(Mt5ErrorCode.MT5_ERROR, f"order_calc_margin returned {exc}") from None
    if margin < 0:
        raise Mt5Error(Mt5ErrorCode.MT5_ERROR, f"order_calc_margin returned {margin} (< 0)")
    return margin
