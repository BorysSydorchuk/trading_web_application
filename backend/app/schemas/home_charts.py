"""GET /api/dashboard/charts (M8-14): money as strings (2 dp), percents and R (4 dp)."""

from __future__ import annotations

from datetime import date

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.common import UtcDatetime
from app.schemas.dashboard import Money, Pct


class EquityPointOut(BaseModel):
    time: UtcDatetime
    cum_pnl: Money
    cum_pct: Pct | None
    cum_r: Pct  # running sum of R (a trade without R adds 0)


class DayPnlOut(BaseModel):
    day: date  # Brussels
    net_pnl: Money
    pct: Pct | None
    trades: int


class RollingPointOut(BaseModel):
    time: UtcDatetime
    n: int
    win_rate: Pct
    avg_r: Pct | None


class HomeCharts(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    from_: date = Field(alias="from")
    to: date
    currency: str | None
    trades: int
    equity: list[EquityPointOut]
    daily: list[DayPnlOut]
    rolling: list[RollingPointOut]
    rolling_window: int
    # «Головна» %-only: the range result in % (sum of the trade %, `app.domain.pct_sum`, owner
    # decision 2026-12-03) and the plain sum of R.
    total_pct: Pct | None
    total_r: Pct | None
