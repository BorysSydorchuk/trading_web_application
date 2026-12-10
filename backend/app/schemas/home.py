"""`GET /api/home` response (M8-10b; docs/api.md "M8-10b - «Головна» rebuild").

Money 2 dp, percents and R 4 dp (ROUND_HALF_UP at this edge only), prices plain decimals,
all as strings.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel

from app.schemas.calculator import PlainDecimal
from app.schemas.common import UtcDatetime
from app.schemas.dashboard import Money, Pct

R = Pct  # R multiples share the 4 dp string format

SessionKey = Literal["london", "premarket", "ny", "outside"]


class SessionNow(BaseModel):
    key: SessionKey
    entries_allowed: bool


class BiasEntryOut(BaseModel):
    symbol: str
    direction: str


class BiasToday(BaseModel):
    pre_london: list[BiasEntryOut] | None  # None = no pre-London note today
    pre_ny_missing: bool


class LimitBar(BaseModel):
    pct: Pct | None  # None: the account has no usable size
    loss_pct: Pct | None  # None: rule disabled / no account_limits
    profit_pct: Pct | None


class FirmDayOut(BaseModel):
    """Firm daily limit of an account with a firms.yaml entry (docs/api.md "Firm rules from
    config"). pnl_pct / room_pct None: floating P&L unknown (stale sync with an open trade)."""

    reset_at: UtcDatetime
    start_balance: Money
    floor: Money
    loss_pct: Pct  # negative: -daily_loss_pct
    pnl_pct: Pct | None
    room_pct: Pct | None
    breached: bool
    to_verify: list[str]


class FirmAlertOut(BaseModel):
    """The account is within 1 % of a firm limit (PM 2026-11-26): shown first and in red.
    room_pct None: breached on the realized loss while the floating P&L is unknown."""

    kind: Literal["firm_day", "max_loss"]
    room_pct: Pct | None


class AccountLimitsOut(BaseModel):
    account_id: int
    account_name: str
    currency: str
    day: LimitBar
    week: LimitBar
    month: LimitBar
    trades_week: int
    max_trades_week: int | None
    to_daily_stop_pct: Pct | None
    # M8-10b fixes: equity - balance of a fresh worker sync, added to day/week/month pct;
    # None (and not included) when the sync is stale/unknown while a position is open.
    floating_pnl: Money | None
    floating_included: bool
    # Last synced figures of the account (MT5 or cTrader); balance_fresh is False when that
    # sync is older than the snapshot staleness limit or never happened.
    balance: Money | None
    equity: Money | None
    balance_fresh: bool
    firm_day: FirmDayOut | None = None
    firm_alert: FirmAlertOut | None = None


class CumPoint(BaseModel):
    time: UtcDatetime
    cum_pnl: Money | None  # None: the day's trades are in more than one currency
    cum_pct: Pct | None  # running sum of the trade % (app.domain.pct_sum)
    cum_r: Pct  # running sum of the trade R (a trade without R adds 0)


class ValuePoint(BaseModel):
    time: UtcDatetime
    value: Pct


class PctPoint(BaseModel):
    time: UtcDatetime
    pct: Pct


class TodayKpi(BaseModel):
    pnl: Money | None  # None: the day's trades are in more than one currency (no 409)
    pct: Pct | None
    total_r: Pct | None  # sum of R of the trades with one
    trades: int
    series: list[CumPoint]


class RollingKpi(BaseModel):
    value: Pct | None
    n: int
    window: int
    series: list[ValuePoint]


class DrawdownKpi(BaseModel):
    pct: Pct | None
    limit_pct: Pct | None
    series: list[PctPoint]


EquitySource = Literal["mt5", "balance", "trades"]


class MaxLossKpi(BaseModel):
    """«До макс. збитку» (follow-up 2026-11-20): distance of equity to the FundedNext static
    floor size x (1 + limit_pct / 100), percent of the size."""

    account_id: int
    account_name: str
    pct: Pct
    limit_pct: Pct
    equity: Money
    equity_source: EquitySource
    # pct <= warn_pct (FIRM_ALERT_ROOM_PCT, 1 % of the size): shown in the loss colour (F-01)
    near: bool
    warn_pct: Pct
    series: list[PctPoint]


class Kpis(BaseModel):
    today: TodayKpi
    win_rate: RollingKpi
    avg_r: RollingKpi
    drawdown: DrawdownKpi  # kept for compatibility; the UI shows max_loss instead
    max_loss: MaxLossKpi | None  # None: no account_limits or no account with a size


class OpenPositionOut(BaseModel):
    trade_id: int
    symbol: str
    direction: str
    volume: PlainDecimal
    account_id: int
    account_name: str
    open_time: UtcDatetime
    entry_price: PlainDecimal
    initial_sl: PlainDecimal | None
    tp: PlainDecimal | None
    current_price: PlainDecimal | None
    price_time: UtcDatetime | None
    pnl: Money | None
    # pnl in % of this position's account size; None without a live value or a size.
    pnl_pct: Pct | None
    r_now: R | None
    tp_r: R | None
    mae_r: R | None
    mfe_r: R | None
    risk_pct: Pct | None
    described: bool
    # MT5 no longer reports the position; its close is not in the history yet (no live values).
    close_unconfirmed: bool = False


class OpenTotalsOut(BaseModel):
    pnl: Money | None
    # Sum of each position's P&L % of its own account (None when any value is unknown).
    pnl_pct: Pct | None
    risk_pct: Pct | None
    price_time: UtcDatetime | None


class Home(BaseModel):
    now: UtcDatetime
    timezone: str
    session: SessionNow
    bias_today: BiasToday
    limits: AccountLimitsOut | None  # None: no account to show
    kpis: Kpis
    open_positions: list[OpenPositionOut]
    open_totals: OpenTotalsOut
    # The selected account is archived (R-05): viewable stats, no limits / max loss.
    account_archived: bool = False
