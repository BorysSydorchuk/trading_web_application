# ruff: noqa: RUF001, RUF002 - Ukrainian labels and typographic signs
"""Deterministic digest insights (owner spec 2026-12-07; docs/api.md «Digest AI review»).

Every comparison the AI review talks about is computed here, in R and %, never money. Pure:
the service loads the trades and the labels. A group of trades (session, symbol, emotion…)
becomes a finding when it has n ≥ 3 trades (3–4: «мало даних», down-weighted); a weekly group
under 5 may be pooled over the 4-week lookback. Impact = r_n × (avg R of the group − avg R of
the other trades); score = |impact| × confidence(n). Keys never leave this module: every
finding carries Ukrainian labels.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
from typing import Literal

from app.domain.digest_insights_types import (
    BiasBlock,
    BiasDays,
    Discipline,
    Execution,
    Finding,
    FocusReview,
    Insights,
    Key,
    PeriodRow,
    PlannedRr,
    Side,
    Streak,
    Totals,
    Trend,
    Verdict,
    ViolationRow,
)

ZERO = Decimal(0)
HUNDRED = Decimal(100)
CENT = Decimal("0.01")
MIN_GROUP = 3
FULL_GROUP = 5
SMALL_CONFIDENCE = Decimal("0.3")
CONFIDENCE_SHIFT = 3
TOP_FINDINGS = 8
MIN_IMPACT = Decimal("0.05")
WIN_R = Decimal("0.1")  # |R| below this is breakeven (rules.yaml default)
FULL_SL_R = Decimal("-0.9")
MFE_WEIGHT = Decimal("0.5")  # R left on winners is potential, not realized
TREND_CONFIDENCE = Decimal("0.5")
MIN_TREND_PERIODS = 2
FOCUS_TOLERANCE = Decimal("0.1")
POOLED_LABEL = {"weekly": "за 4 тижні", "monthly": "за 3 місяці"}
PERIOD_LABEL = {"weekly": "цей тиждень", "monthly": "цей місяць"}
WEEKDAYS = ("Понеділок", "Вівторок", "Середа", "Четвер", "П’ятниця", "Субота", "Неділя")
DEFAULT_SESSIONS = {"outside": "Поза сесіями"}
UNKNOWN_LABEL = "інше значення"


# --- input -----------------------------------------------------------------------------------


@dataclass(frozen=True)
class InsightTrade:
    """One closed strategy trade. ``day`` = Brussels close date; R and % of its own account."""

    id: int
    account_id: int
    symbol: str
    direction: str
    day: date
    r: Decimal | None
    pnl_pct: Decimal | None
    session: str | None = None
    hour: int | None = None
    weekday: int | None = None
    is_reentry: bool = False
    planned_rr: Decimal | None = None
    mfe_r: Decimal | None = None
    mae_r: Decimal | None = None
    exit_reason: str | None = None
    poi_types: tuple[str, ...] = ()
    h1_context: str | None = None
    h4_context: str | None = None
    entry_model: str | None = None
    emotion_before: str | None = None
    emotion_after: str | None = None
    bias_alignment: str | None = None
    violations: tuple[str, ...] = ()
    # The digest's own outcome (digest_metrics.outcome: breakeven threshold from rules.yaml,
    # else the net P&L sign); None = judge by R (tests, old callers).
    win: bool | None = None


@dataclass(frozen=True)
class Labels:
    """Ukrainian labels: journal options by field (plus ``session``) and violation labels."""

    options: Mapping[str, Mapping[str, str]]
    violations: Mapping[str, str]

    def option(self, field_name: str, key: str) -> str:
        own = self.options.get(field_name, {})
        if key in own:
            return own[key]
        if field_name == "session":
            return DEFAULT_SESSIONS.get(key, UNKNOWN_LABEL)
        return UNKNOWN_LABEL

    def violation(self, key: str) -> str:
        return self.violations.get(key, UNKNOWN_LABEL)


@dataclass(frozen=True)
class PeriodTrades:
    label: str
    trades: tuple[InsightTrade, ...]


@dataclass(frozen=True)
class BiasMark:
    """One daily bias entry: its note's day and whether it was right (None: not marked)."""

    day: date
    correct: bool | None


@dataclass(frozen=True)
class FocusDefinition:
    """The previous period's «next focus», measurable here (stored with the AI review)."""

    dimension: str
    key: Key
    label: str
    baseline_trades: int
    baseline_sum_r: Decimal
    rule: str
    metric: str


@dataclass(frozen=True)
class InsightInput:
    kind: Literal["weekly", "monthly"]
    current: PeriodTrades
    lookback: tuple[PeriodTrades, ...]  # oldest first, without the current period
    weeks: tuple[PeriodTrades, ...] | None  # monthly: its weeks
    bias_marks: tuple[BiasMark, ...]
    labels: Labels
    previous_focus: FocusDefinition | None
    breakeven_r: Decimal = WIN_R  # rules.yaml breakeven_r_threshold


# --- dimensions ------------------------------------------------------------------------------


@dataclass(frozen=True)
class Dimension:
    name: str
    label: str
    keys: Callable[[InsightTrade], tuple[Key, ...]]
    key_label: Callable[[Key, Labels], str]
    kind: str | None = None  # None: worked / cost by the sign of the impact
    binary: bool = False  # two keys that split every trade: keep only the smaller side
    ranked: bool = True  # False: computed and shown, never a ranked finding or a focus


def _one(value: Key | None) -> tuple[Key, ...]:
    return () if value is None else (value,)


def _option(field_name: str) -> Callable[[Key, Labels], str]:
    return lambda key, labels: labels.option(field_name, str(key))


def _context(t: InsightTrade) -> tuple[Key, ...]:
    h1, h4 = t.h1_context, t.h4_context
    if h1 is None or h4 is None or "other" in (h1, h4):
        return ()
    return ("same",) if h1 == h4 else ("different",)


_CONTEXT_LABELS = {"same": "H1 і H4 в один бік", "different": "H1 і H4 різні"}
_FVG_KEYS = ("fvg_h1", "fvg_h4")

DIMENSIONS: tuple[Dimension, ...] = (
    Dimension("session", "Сесія", lambda t: _one(t.session), _option("session")),
    Dimension("symbol", "Символ", lambda t: (t.symbol,), lambda k, _: str(k)),
    Dimension("poi_types", "POI", lambda t: t.poi_types, _option("poi_types")),
    Dimension("entry_model", "Модель входу", lambda t: _one(t.entry_model), _option("entry_model")),
    Dimension(
        "context", "Контекст H1/H4", _context, lambda k, _: _CONTEXT_LABELS[str(k)], binary=True
    ),
    Dimension(
        "fvg_timeframe",
        "Таймфрейм FVG",
        lambda t: tuple(k for k in t.poi_types if k in _FVG_KEYS),
        _option("poi_types"),
    ),
    Dimension("weekday", "День тижня", lambda t: _one(t.weekday), lambda k, _: WEEKDAYS[int(k)]),
    Dimension("hour", "Година", lambda t: _one(t.hour), lambda k, _: f"{int(k):02d}:00"),
    Dimension(
        "reentry",
        "Перезахід",
        lambda t: (t.is_reentry,),
        lambda k, _: "Перезахід" if k else "Перший вхід",
        binary=True,
    ),
    Dimension(
        "emotion_before",
        "Емоція до входу",
        lambda t: _one(t.emotion_before),
        _option("emotion_before"),
        kind="emotion",
    ),
    Dimension(
        "emotion_after",
        "Емоція після виходу",
        lambda t: _one(t.emotion_after),
        _option("emotion_after"),
        kind="emotion",
        ranked=False,  # outcome-driven (owner 2026-12-09): descriptive only
    ),
    # No exit-reason dimension (owner 2026-12-08): SL / TP groups are defined by the outcome
    # («SL → win rate 0%» is a tautology); exit reasons live in the execution analysis only.
    Dimension(
        "bias_alignment",
        "Біас",
        lambda t: _one(t.bias_alignment),
        _option("bias_alignment"),
        kind="bias",
    ),
    Dimension(
        "violation",
        "Порушення",
        lambda t: t.violations,
        lambda k, labels: labels.violation(str(k)),
        kind="discipline",
    ),
    Dimension(
        "any_violation",
        "Дисципліна",
        lambda t: (bool(t.violations),),
        lambda k, _: "з порушеннями" if k else "без порушень",
        kind="discipline",
        binary=True,
    ),
)
_BY_NAME = {d.name: d for d in DIMENSIONS}


# --- numbers ---------------------------------------------------------------------------------


def confidence(n: int) -> Decimal:
    if n < MIN_GROUP:
        return ZERO
    if n < FULL_GROUP:
        return SMALL_CONFIDENCE
    return Decimal(n) / Decimal(n + CONFIDENCE_SHIFT)


def _r_values(trades: Iterable[InsightTrade]) -> list[Decimal]:
    return [t.r for t in trades if t.r is not None]


def _avg(values: Sequence[Decimal]) -> Decimal | None:
    return sum(values, ZERO) / len(values) if values else None


def _is_win(t: InsightTrade) -> bool:
    if t.win is not None:
        return t.win
    if t.r is not None:
        return t.r >= WIN_R
    return t.pnl_pct is not None and t.pnl_pct > 0


def _win_rate(trades: Sequence[InsightTrade]) -> Decimal | None:
    if not trades:
        return None
    return Decimal(sum(1 for t in trades if _is_win(t))) * HUNDRED / len(trades)


def _sum_pct(trades: Iterable[InsightTrade]) -> Decimal:
    return sum((t.pnl_pct for t in trades if t.pnl_pct is not None), ZERO)


def _totals(trades: Sequence[InsightTrade]) -> Totals:
    rs = _r_values(trades)
    return Totals(len(trades), len(rs), sum(rs, ZERO), _win_rate(trades), _sum_pct(trades))


def _impact(group: Sequence[InsightTrade], rest: Sequence[InsightTrade]) -> Decimal | None:
    own = _r_values(group)
    if not own:
        return None
    other_rs = _r_values(rest)
    if other_rs and len(other_rs) < MIN_GROUP:
        return None  # comparing with 1-2 other trades is noise
    other = _avg(other_rs)
    mean = _avg(own)
    if mean is None:  # pragma: no cover - own is non-empty
        return None
    return sum(own, ZERO) if other is None else len(own) * (mean - other)


def _fmt(value: Decimal | None, signed: bool = False) -> str:
    if value is None:
        return "—"
    text = f"{value.quantize(CENT):+.2f}" if signed else f"{value.quantize(CENT):.2f}"
    return text


# --- group findings --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Pool:
    trades: tuple[InsightTrade, ...]
    pooled: bool


def _members(dim: Dimension, key: Key, trades: Iterable[InsightTrade]) -> list[InsightTrade]:
    return [t for t in trades if key in dim.keys(t)]


def _pool(dim: Dimension, key: Key, inp: InsightInput) -> _Pool | None:
    """Trades the group is judged on: this period (n ≥ 5, or 3–4 small) or, weekly, the
    4-week lookback when this period alone has fewer than 5."""
    current = inp.current.trades
    members = _members(dim, key, current)
    if len(members) == len(current):
        return None  # the whole scope: nothing to compare with
    if len(members) >= FULL_GROUP:
        return _Pool(current, pooled=False)
    if inp.kind == "weekly" and inp.lookback:
        everything = tuple(t for p in (*inp.lookback, inp.current) for t in p.trades)
        pooled = _members(dim, key, everything)
        if FULL_GROUP <= len(pooled) < len(everything):
            return _Pool(everything, pooled=True)
    return _Pool(current, pooled=False) if len(members) >= MIN_GROUP else None


def _streak(dim: Dimension, key: Key, inp: InsightInput, negative: bool) -> int | None:
    count = 0
    for period in (inp.current, *reversed(inp.lookback)):
        rs = _r_values(_members(dim, key, period.trades))
        if not rs:
            break
        total = sum(rs, ZERO)
        if (total < 0) if negative else (total > 0):
            count += 1
        else:
            break
    return count if count >= MIN_TREND_PERIODS else None


def _title(
    dim: Dimension,
    label: str,
    members: Sequence[InsightTrade],
    rest: Sequence[InsightTrade],
    scope: str,
) -> str:
    rs = _r_values(members)
    rate = _win_rate(members)
    rate_text = "—" if rate is None else f"{rate.quantize(Decimal(1))}%"
    rest_r = sum(_r_values(rest), ZERO)
    return (
        f"{dim.label} «{label}» ({scope}): угод {len(members)}, сума {_fmt(sum(rs, ZERO), True)}R, "
        f"win rate {rate_text}; решта угод: {len(rest)}, сума {_fmt(rest_r, True)}R"
    )


def _group_finding(dim: Dimension, key: Key, inp: InsightInput) -> Finding | None:
    pool = _pool(dim, key, inp)
    if pool is None:
        return None
    members = _members(dim, key, pool.trades)
    rest = [t for t in pool.trades if t not in members]
    impact = _impact(members, rest)
    if impact is None or abs(impact) < MIN_IMPACT:
        return None
    rs = _r_values(members)
    n = len(rs)  # impact and confidence come from the trades that have R
    if n < MIN_GROUP:
        return None
    small = n < FULL_GROUP
    label = dim.key_label(key, inp.labels)
    scope = POOLED_LABEL[inp.kind] if pool.pooled else PERIOD_LABEL[inp.kind]
    return Finding(
        id="",
        kind=dim.kind or ("worked" if impact > 0 else "cost"),
        dimension=dim.name,
        key=key,
        dimension_label=dim.label,
        key_label=label,
        title=_title(dim, label, members, rest, scope),
        trades=len(members),
        r_n=n,
        win_rate=_win_rate(members),
        sum_r=sum(rs, ZERO),
        avg_r=_avg(rs),
        sum_pct=_sum_pct(members),
        impact_r=impact.quantize(CENT),
        score=(abs(impact) * confidence(n)).quantize(CENT),
        small=small,
        pooled=pool.pooled,
        scope_label=scope,
        streak=_streak(dim, key, inp, negative=impact < 0),
        evidence_trade_ids=tuple(t.id for t in members),
        focusable=impact < 0 and dim.ranked,
        rest_trades=len(rest),
        rest_sum_r=sum(_r_values(rest), ZERO),
        rest_trade_ids=tuple(t.id for t in rest),
    )


def _known(dim: Dimension, key: Key, labels: Labels) -> bool:
    return dim.key_label(key, labels) != UNKNOWN_LABEL


def _unknown_warnings(inp: InsightInput) -> list[str]:
    """No silent catch-all (owner 2026-12-09): a value missing from the option list is never a
    finding; its trades are named in the data warnings instead."""
    out = []
    for dim in DIMENSIONS:
        n = sum(
            1
            for t in inp.current.trades
            if any(not _known(dim, k, inp.labels) for k in dim.keys(t))
        )
        if n:
            out.append(
                f"{dim.label}: угод зі значенням, якого немає в списку: {n} (не в знахідках)."
            )
    return out


def _dimension_findings(dim: Dimension, inp: InsightInput) -> list[Finding]:
    keys: list[Key] = []
    for t in inp.current.trades:
        keys.extend(k for k in dim.keys(t) if k not in keys and _known(dim, k, inp.labels))
    if dim.binary:
        # a yes/no split: only the smaller side is the pattern (re-entries, violated trades);
        # when it is too small the dimension says nothing (its mirror would dodge n >= 3)
        current = inp.current.trades
        keys = sorted(keys, key=lambda k: len(_members(dim, k, current)))[:1]
    return [f for f in (_group_finding(dim, k, inp) for k in keys) if f is not None]


# --- other findings and blocks ---------------------------------------------------------------


def _execution(trades: Sequence[InsightTrade], breakeven_r: Decimal = WIN_R) -> Execution:
    winners = [t for t in trades if t.r is not None and _is_win(t)]
    with_mfe = [t for t in winners if t.mfe_r is not None]
    left = sum(
        (max(ZERO, t.mfe_r - t.r) for t in with_mfe if t.mfe_r is not None and t.r is not None),
        ZERO,
    )
    losers = [t for t in trades if t.r is not None and t.r <= -breakeven_r]
    full = [t for t in losers if t.r is not None and t.r <= FULL_SL_R]
    early = [t for t in losers if t not in full]
    planned = [t for t in winners if t.planned_rr is not None]
    return Execution(
        winners_with_mfe=len(with_mfe),
        avg_mfe_r=_avg([t.mfe_r for t in with_mfe if t.mfe_r is not None]),
        avg_realized_r=_avg(_r_values(with_mfe)),
        mfe_left_r=left,
        losers_full_sl=Side(len(full), sum(_r_values(full), ZERO), tuple(t.id for t in full)),
        losers_early=Side(len(early), sum(_r_values(early), ZERO), tuple(t.id for t in early)),
        planned_rr=PlannedRr(
            trades=len(planned),
            avg_planned_rr=_avg([t.planned_rr for t in planned if t.planned_rr is not None]),
            avg_realized_r=_avg(_r_values(planned)),
        ),
        mfe_trade_ids=tuple(t.id for t in with_mfe),
    )


def _mfe_finding(trades: Sequence[InsightTrade], execution: Execution, kind: str) -> Finding | None:
    n = execution.winners_with_mfe
    if n < MIN_GROUP or execution.mfe_left_r <= 0:
        return None
    impact = -execution.mfe_left_r * MFE_WEIGHT
    ids = execution.mfe_trade_ids
    return Finding(
        id="",
        kind="execution",
        dimension="execution",
        key=None,
        dimension_label="Виконання",
        key_label="недобрані R у прибуткових угодах",
        title=(
            f"Прибуткові угоди з MFE: {n}, середній MFE {_fmt(execution.avg_mfe_r)}R, "
            f"середній результат {_fmt(execution.avg_realized_r)}R; недобрано разом "
            f"{_fmt(execution.mfe_left_r)}R"
        ),
        trades=n,
        r_n=n,
        win_rate=None,
        sum_r=execution.mfe_left_r,
        avg_r=None,
        sum_pct=ZERO,
        impact_r=impact.quantize(CENT),
        score=(abs(impact) * confidence(n)).quantize(CENT),
        small=n < FULL_GROUP,
        pooled=False,
        scope_label=PERIOD_LABEL[kind],
        streak=None,
        evidence_trade_ids=ids,
        focusable=False,
    )


def _discipline(trades: Sequence[InsightTrade], labels: Labels) -> Discipline:
    violated = [t for t in trades if t.violations]
    clean = [t for t in trades if not t.violations]
    keys: list[str] = []
    for t in violated:
        keys.extend(k for k in t.violations if k not in keys)
    rows = []
    for key in keys:
        own = [t for t in violated if key in t.violations]
        rows.append(
            ViolationRow(
                labels.violation(key), len(own), sum(_r_values(own), ZERO), tuple(t.id for t in own)
            )
        )
    by_type = tuple(sorted(rows, key=lambda r: (r.sum_r, -r.trades)))
    return Discipline(
        violations_count=sum(len(t.violations) for t in trades),
        violated_trades=len(violated),
        violated_sum_r=sum(_r_values(violated), ZERO),
        clean_trades=len(clean),
        clean_sum_r=sum(_r_values(clean), ZERO),
        top_violation=by_type[0] if by_type else None,
        by_type=by_type,
    )


def _lookback_violated(inp: InsightInput) -> Side | None:
    if inp.kind != "weekly" or not inp.lookback:
        return None
    violated = [t for p in (*inp.lookback, inp.current) for t in p.trades if t.violations]
    return Side(len(violated), sum(_r_values(violated), ZERO), tuple(t.id for t in violated))


def bias_days(marks: Iterable[BiasMark]) -> BiasDays:
    """A day counts once: all its marked daily entries right → right, all wrong → wrong."""
    by_day: dict[date, list[bool | None]] = {}
    for mark in marks:
        by_day.setdefault(mark.day, []).append(mark.correct)
    correct = wrong = mixed = 0
    for values in by_day.values():
        marked = [v for v in values if v is not None]
        if not marked:
            continue
        if all(marked):
            correct += 1
        elif not any(marked):
            wrong += 1
        else:
            mixed += 1
    return BiasDays(len(by_day), correct + wrong + mixed, correct, wrong, mixed)


def _bias(trades: Sequence[InsightTrade], marks: Iterable[BiasMark]) -> BiasBlock:
    def side(value: str) -> Side:
        own = [t for t in trades if t.bias_alignment == value]
        return Side(len(own), sum(_r_values(own), ZERO))

    return BiasBlock(bias_days(marks), side("aligned"), side("counter"))


def _period_row(period: PeriodTrades) -> PeriodRow:
    trades = period.trades
    violated = [t for t in trades if t.violations]
    return PeriodRow(
        label=period.label,
        trades=len(trades),
        sum_r=sum(_r_values(trades), ZERO),
        win_rate=_win_rate(trades),
        violations=sum(len(t.violations) for t in trades),
        violations_sum_r=sum(_r_values(violated), ZERO),
    )


def _run(rows: Sequence[PeriodRow], test: Callable[[PeriodRow], bool]) -> int:
    count = 0
    for row in reversed(rows):
        if not test(row):
            break
        count += 1
    return count


def _trend(inp: InsightInput) -> Trend:
    rows = tuple(_period_row(p) for p in (*inp.lookback, inp.current))
    streaks = [
        Streak("Від’ємна сума R", _run(rows, lambda r: r.trades > 0 and r.sum_r < 0)),
        Streak("Періоди з порушеннями", _run(rows, lambda r: r.violations > 0)),
    ]
    return Trend(rows, tuple(s for s in streaks if s.periods >= MIN_TREND_PERIODS))


def _trend_finding(inp: InsightInput, trend: Trend) -> Finding | None:
    past = [r for r in trend.periods[:-1] if r.trades > 0]
    current = trend.periods[-1]
    if len(past) < MIN_TREND_PERIODS or current.trades == 0:
        return None
    mean = sum((r.sum_r for r in past), ZERO) / len(past)
    delta = current.sum_r - mean
    if abs(delta) < MIN_IMPACT:
        return None
    return Finding(
        id="",
        kind="trend",
        dimension="trend",
        key=None,
        dimension_label="Тренд",
        key_label=POOLED_LABEL[inp.kind],
        title=(
            f"Сума R {_fmt(current.sum_r, True)}R проти середнього {_fmt(mean, True)}R "
            f"за {len(past)} попередні періоди; різниця {_fmt(delta, True)}R"
        ),
        trades=current.trades,
        r_n=len(_r_values(inp.current.trades)),
        win_rate=current.win_rate,
        sum_r=current.sum_r,
        avg_r=None,
        sum_pct=ZERO,
        impact_r=delta.quantize(CENT),
        score=(abs(delta) * TREND_CONFIDENCE).quantize(CENT),
        small=False,
        pooled=False,
        scope_label=POOLED_LABEL[inp.kind],
        streak=None,
        evidence_trade_ids=(),  # a comparison of period sums, not of particular trades
        focusable=False,
    )


# --- focus -----------------------------------------------------------------------------------


def group_totals(
    dimension: str, key: Key, trades: Sequence[InsightTrade]
) -> tuple[int, Decimal, tuple[int, ...]]:
    """Trades, sum R and ids of one group in these trades (the focus baseline is the
    current period only, also for a finding pooled over the lookback)."""
    dim = _BY_NAME.get(dimension)
    own = [] if dim is None else _members(dim, key, trades)
    return len(own), sum(_r_values(own), ZERO), tuple(t.id for t in own)


def measure_focus(focus: FocusDefinition, trades: Sequence[InsightTrade]) -> FocusReview:
    """The focus trades of the new period vs the baseline: sum R higher by more than 0.1R →
    покращилось, lower → гірше, else без змін; no trades of the group → без угод; an unknown
    dimension → не виміряно (never a verdict on zero measured trades)."""
    dim = _BY_NAME.get(focus.dimension)
    own = [] if dim is None else _members(dim, focus.key, trades)
    measured = sum(_r_values(own), ZERO)
    verdict: Verdict = "без змін"
    if dim is None:
        verdict = "не виміряно"  # the dimension was renamed or removed
    elif not own:
        verdict = "без угод"  # no trades of the group: not a measured improvement
    elif not _r_values(own):
        verdict = "не виміряно"  # traded, but no trade has R
    elif measured > focus.baseline_sum_r + FOCUS_TOLERANCE:
        verdict = "покращилось"
    elif measured < focus.baseline_sum_r - FOCUS_TOLERANCE:
        verdict = "гірше"
    return FocusReview(
        label=focus.label,
        rule=focus.rule,
        metric=focus.metric,
        baseline_trades=focus.baseline_trades,
        baseline_sum_r=focus.baseline_sum_r,
        measured_trades=len(own),
        measured_sum_r=measured,
        measured_trade_ids=tuple(t.id for t in own),
        verdict=verdict,
    )


# --- assembly --------------------------------------------------------------------------------


def _dedupe(findings: Iterable[Finding]) -> list[Finding]:
    """Same trades and same sign (e.g. POI «FVG H4» and FVG timeframe H4): keep the first.
    Emotion findings dedupe only among themselves (the review's emotions section needs them)."""
    seen: set[tuple[frozenset[int], bool, bool]] = set()
    kept = []
    for f in findings:
        mark = (frozenset(f.evidence_trade_ids), f.impact_r < 0, f.kind == "emotion")
        if mark in seen:
            continue
        seen.add(mark)
        kept.append(f)
    return kept


def _drop_complements(ordered: Sequence[Finding]) -> list[Finding]:
    """A group whose «решта» is exactly another group of the same dimension (London vs NY when
    only those two sessions traded) says the same thing twice: keep the one with more trades,
    on a tie the higher-ranked one (``ordered`` is sorted by rank)."""
    rank = {id(f): i for i, f in enumerate(ordered)}
    by_members: dict[tuple[str, frozenset[int]], list[Finding]] = {}
    for f in ordered:
        by_members.setdefault((f.dimension, frozenset(f.evidence_trade_ids)), []).append(f)

    def outweighed(f: Finding) -> bool:
        if not f.rest_trade_ids:
            return False
        others = by_members.get((f.dimension, frozenset(f.rest_trade_ids)), [])
        return any(
            o.pooled == f.pooled and (-o.trades, rank[id(o)]) < (-f.trades, rank[id(f)])
            for o in others
        )

    return [f for f in ordered if not outweighed(f)]


def _ranked(found: Iterable[Finding]) -> tuple[Finding, ...]:
    ordered = sorted(found, key=lambda f: (-f.score, -f.trades, f.dimension_label, f.key_label))
    unique = _dedupe(_drop_complements(ordered))
    return tuple(replace(f, id=f"f{i}") for i, f in enumerate(unique, start=1))


def _warnings(inp: InsightInput, totals: Totals, bias: BiasBlock) -> tuple[str, ...]:
    out = []
    missing_r = totals.trades - totals.r_n
    if missing_r:
        out.append(f"{missing_r} з {totals.trades} угод без R: їх немає в сумах R.")
    if totals.trades and totals.trades < FULL_GROUP:
        out.append(f"Лише {totals.trades} угод за період: висновки попередні.")
    if bias.days.days_with_bias and bias.days.days_marked < bias.days.days_with_bias:
        out.append(f"Біас позначено для {bias.days.days_marked} з {bias.days.days_with_bias} днів.")
    return tuple(out)


def build_insights(inp: InsightInput) -> Insights:
    trades = inp.current.trades
    execution = _execution(trades, inp.breakeven_r)
    trend = _trend(inp)
    found: list[Finding] = []
    after: list[Finding] = []
    for dim in DIMENSIONS:
        (found if dim.ranked else after).extend(_dimension_findings(dim, inp))
    extra = (_mfe_finding(trades, execution, inp.kind), _trend_finding(inp, trend))
    found.extend(f for f in extra if f is not None)
    ranked = _ranked(found)
    totals = _totals(trades)
    bias = _bias(trades, inp.bias_marks)
    return Insights(
        totals=totals,
        findings=ranked[:TOP_FINDINGS],
        all_findings=ranked,
        discipline=replace(
            _discipline(trades, inp.labels), lookback_violated=_lookback_violated(inp)
        ),
        execution=execution,
        bias=bias,
        trend=trend,
        weeks=None if inp.weeks is None else tuple(_period_row(w) for w in inp.weeks),
        previous_focus=(
            None if inp.previous_focus is None else measure_focus(inp.previous_focus, trades)
        ),
        data_warnings=(*_warnings(inp, totals, bias), *_unknown_warnings(inp)),
        emotions_after=tuple(sorted(after, key=lambda f: (-f.trades, f.key_label))),
    )
