"""Output types of the deterministic digest insights (split from ``digest_insights``,
which re-exports them; frozen dataclasses only, no logic)."""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal

type Key = str | int | bool
# «без угод»: the focus group was not traded; «не виміряно»: its dimension no longer exists
type Verdict = Literal["покращилось", "без змін", "гірше", "без угод", "не виміряно"]


# --- output ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class Finding:
    id: str
    kind: str
    dimension: str  # internal name (focus definition); never sent to the model
    key: Key | None  # internal key (focus definition); never sent to the model
    dimension_label: str
    key_label: str
    title: str
    trades: int
    r_n: int
    win_rate: Decimal | None
    sum_r: Decimal
    avg_r: Decimal | None
    sum_pct: Decimal
    impact_r: Decimal
    score: Decimal
    small: bool
    pooled: bool
    scope_label: str
    streak: int | None
    evidence_trade_ids: tuple[int, ...]
    focusable: bool
    # owner 2026-12-08: «решта» = the same scope and period minus the group (group + rest =
    # scope total); None for findings that are not groups (execution, trend)
    rest_trades: int | None = None
    rest_sum_r: Decimal | None = None
    # the rest's trade ids (complement dedupe, owner 2026-12-09); internal, never serialised
    rest_trade_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class Side:
    trades: int
    sum_r: Decimal
    trade_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class ViolationRow:
    label: str
    trades: int
    sum_r: Decimal
    evidence_trade_ids: tuple[int, ...]


@dataclass(frozen=True)
class Discipline:
    violations_count: int
    violated_trades: int
    violated_sum_r: Decimal
    clean_trades: int
    clean_sum_r: Decimal
    top_violation: ViolationRow | None
    by_type: tuple[ViolationRow, ...]
    # weekly: violated trades over the 4-week lookback incl. this week (owner 2026-12-09: a
    # lucky week must not read as a good habit); None for monthly or without a lookback
    lookback_violated: Side | None = None


@dataclass(frozen=True)
class PlannedRr:
    trades: int
    avg_planned_rr: Decimal | None
    avg_realized_r: Decimal | None


@dataclass(frozen=True)
class Execution:
    winners_with_mfe: int
    avg_mfe_r: Decimal | None
    avg_realized_r: Decimal | None
    mfe_left_r: Decimal
    losers_full_sl: Side
    losers_early: Side
    planned_rr: PlannedRr
    mfe_trade_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class BiasDays:
    days_with_bias: int
    days_marked: int
    days_correct: int
    days_wrong: int
    days_mixed: int


@dataclass(frozen=True)
class BiasBlock:
    days: BiasDays
    aligned: Side
    counter: Side


@dataclass(frozen=True)
class PeriodRow:
    label: str
    trades: int
    sum_r: Decimal
    win_rate: Decimal | None
    violations: int
    violations_sum_r: Decimal


@dataclass(frozen=True)
class Streak:
    label: str
    periods: int


@dataclass(frozen=True)
class Trend:
    periods: tuple[PeriodRow, ...]
    streaks: tuple[Streak, ...]


@dataclass(frozen=True)
class FocusReview:
    label: str
    rule: str
    metric: str
    baseline_trades: int
    baseline_sum_r: Decimal
    measured_trades: int
    measured_sum_r: Decimal
    measured_trade_ids: tuple[int, ...]
    verdict: Verdict


@dataclass(frozen=True)
class Totals:
    trades: int
    r_n: int
    sum_r: Decimal
    win_rate: Decimal | None
    sum_pct: Decimal


@dataclass(frozen=True)
class Insights:
    totals: Totals
    findings: tuple[Finding, ...]
    all_findings: tuple[Finding, ...]
    discipline: Discipline
    execution: Execution
    bias: BiasBlock
    trend: Trend
    weeks: tuple[PeriodRow, ...] | None
    previous_focus: FocusReview | None
    data_warnings: tuple[str, ...] = field(default=())
    # owner 2026-12-09: emotion after exit is outcome-driven: shown, never ranked or a focus
    emotions_after: tuple[Finding, ...] = field(default=())
