# ruff: noqa: RUF001 - Ukrainian labels
"""Digest insights from the database (docs/api.md «Digest AI review», owner 2026-12-07).

Loads the period's closed trades plus the lookback (weekly: the 3 weeks before, so pooled
groups cover 4 weeks; monthly: the 3 months before), the daily bias marks, the Ukrainian
labels and the previous period's focus, and runs `app.domain.digest_insights`. Read-only.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config_files import ConfigError, get_journal_fields, get_rules
from app.config_files.violations import get_violations
from app.domain import digest_insights as di
from app.domain import digest_insights_types as dit
from app.domain.money_text import strip_sizes
from app.errors import ApiError, config_error
from app.models import Account, BiasEntry, BiasNote, Digest, Trade
from app.models.enums import BiasKind, ExcursionStatus
from app.services.journal_options import effective_journal_fields

type Json = dict[str, Any]

logger = logging.getLogger(__name__)

LOOKBACK_PERIODS = 3
ALL_ACCOUNTS_LABEL = "Усі рахунки"
SESSION_LABELS = {
    "london": "Лондон",
    "premarket": "Премаркет",
    "ny": "Нью-Йорк",
    "outside": "Поза сесіями",
}
MONTHS = (
    "січень", "лютий", "березень", "квітень", "травень", "червень",
    "липень", "серпень", "вересень", "жовтень", "листопад", "грудень",
)  # fmt: skip
_DAILY = (BiasKind.PRE_LONDON.value, BiasKind.PRE_NY.value)
_OPTION_FIELDS = (
    "poi_types", "entry_model", "exit_reason", "h1_context", "h4_context",
    "emotion_before", "emotion_after", "bias_alignment",
)  # fmt: skip
TWO = Decimal("0.01")


@dataclass(frozen=True)
class InsightContext:
    """What the AI review needs next to the insights."""

    digest: Digest
    scope_label: str
    period_label: str
    insights: dit.Insights
    current: tuple[di.InsightTrade, ...]  # strategy trades of the period
    with_excluded_trades: int
    with_excluded_pct: Decimal
    labels: di.Labels


# --- periods ---------------------------------------------------------------------------------


def _shift_month(first: date, months: int) -> date:
    index = first.year * 12 + first.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _period_end(kind: str, start: date) -> date:
    if kind == "weekly":
        return start + timedelta(days=6)
    return _shift_month(start, 1) - timedelta(days=1)


def period_label(kind: str, start: date) -> str:
    if kind == "monthly":
        return f"{MONTHS[start.month - 1]} {start.year}"
    end = start + timedelta(days=6)
    return f"{start:%d.%m}–{end:%d.%m.%Y}"


def _lookback_starts(kind: str, start: date) -> list[date]:
    """Oldest first."""
    if kind == "weekly":
        return [start - timedelta(weeks=n) for n in range(LOOKBACK_PERIODS, 0, -1)]
    return [_shift_month(start, -n) for n in range(LOOKBACK_PERIODS, 0, -1)]


def _month_weeks(start: date, end: date) -> list[tuple[date, date]]:
    monday = start - timedelta(days=start.weekday())
    weeks = []
    while monday <= end:
        weeks.append((max(monday, start), min(monday + timedelta(days=6), end)))
        monday += timedelta(weeks=1)
    return weeks


def _local_midnight(day: date, tz: str) -> datetime:
    """Aware local midnight; Trade.close_time is timestamptz, so it compares as UTC."""
    return datetime.combine(day, time(0), tzinfo=ZoneInfo(tz))


# --- loading ---------------------------------------------------------------------------------


def _labels(db: Session) -> di.Labels:
    """YAML labels plus the options added in the editor (owner 2026-12-09: «Злість» showed as
    «інше значення» because only the YAML list was read)."""
    fields = {f.key: f for f in effective_journal_fields(db, get_journal_fields()).fields}
    options: dict[str, dict[str, str]] = {"session": dict(SESSION_LABELS)}
    for name in _OPTION_FIELDS:
        spec = fields.get(name)
        if spec is not None:
            options[name] = {str(o.value): o.label for o in spec.options}
    violations = {v.key: v.label for v in get_violations().violations}
    return di.Labels(options=options, violations=violations)


def _list(value: Any) -> tuple[str, ...]:
    return tuple(str(v) for v in value) if isinstance(value, list) else ()


def to_insight_trade(trade: Trade, tz: str, breakeven_r: Decimal) -> di.InsightTrade:
    final = trade.excursion_status == ExcursionStatus.FINAL.value
    close = trade.close_time
    if close is None:  # pragma: no cover - only closed trades are loaded
        raise ValueError(f"trade {trade.id} is not closed")
    return di.InsightTrade(
        id=trade.id,
        account_id=trade.account_id,
        symbol=trade.symbol,
        direction=trade.direction,
        day=close.astimezone(ZoneInfo(tz)).date(),
        r=trade.r_multiple,
        pnl_pct=trade.pnl_pct,
        session=trade.session,
        hour=trade.hour,
        weekday=trade.weekday,
        is_reentry=trade.is_reentry,
        planned_rr=trade.planned_rr,
        mfe_r=trade.mfe_r if final else None,
        mae_r=trade.mae_r if final else None,
        exit_reason=trade.exit_reason,
        poi_types=_list(trade.poi_types),
        h1_context=trade.h1_context,
        h4_context=trade.h4_context,
        entry_model=trade.entry_model,
        emotion_before=trade.emotion_before,
        emotion_after=trade.emotion_after,
        bias_alignment=trade.bias_alignment_override or trade.bias_alignment,
        violations=tuple(v.rule_key for v in trade.rule_violations),
        win=_is_win(trade, breakeven_r),
    )


def _is_win(trade: Trade, breakeven_r: Decimal) -> bool:
    """The digest's outcome rule (digest_metrics.outcome), so win rates match the card."""
    if trade.r_multiple is not None and abs(trade.r_multiple) < breakeven_r:
        return False
    return trade.net_pnl is not None and trade.net_pnl > 0


def _load(db: Session, since: date, until: date, tz: str, account_id: int | None) -> list[Trade]:
    query = (
        select(Trade)
        .where(
            Trade.close_time.is_not(None),
            Trade.net_pnl.is_not(None),
            Trade.close_time >= _local_midnight(since, tz),
            Trade.close_time < _local_midnight(until + timedelta(days=1), tz),
        )
        .options(selectinload(Trade.rule_violations))
        .order_by(Trade.close_time, Trade.id)
    )
    if account_id is not None:
        query = query.where(Trade.account_id == account_id)
    return list(db.scalars(query))


def _between(
    trades: Sequence[di.InsightTrade], start: date, end: date
) -> tuple[di.InsightTrade, ...]:
    return tuple(t for t in trades if start <= t.day <= end)


def _bias_marks(db: Session, start: date, end: date) -> tuple[di.BiasMark, ...]:
    rows = db.execute(
        select(BiasNote.period_date, BiasEntry.was_correct)
        .join(BiasEntry, BiasEntry.bias_note_id == BiasNote.id)
        .where(BiasNote.kind.in_(_DAILY), BiasNote.period_date.between(start, end))
        .order_by(BiasNote.period_date, BiasEntry.id)
    )
    return tuple(di.BiasMark(day, correct) for day, correct in rows)


def previous_focus(db: Session, digest: Digest) -> di.FocusDefinition | None:
    """The next_focus stored with the previous period's AI review, if any."""
    starts = _lookback_starts(digest.kind, digest.period_start)
    previous = db.scalars(
        select(Digest).where(Digest.kind == digest.kind, Digest.period_start == starts[-1])
    ).one_or_none()
    if previous is None:
        return None
    previous_id = previous.id
    review = previous.ai_review
    focus = review.get("next_focus") if isinstance(review, Mapping) else None
    if not isinstance(focus, Mapping):
        return None
    definition = focus.get("definition")
    baseline = focus.get("baseline")
    if not isinstance(definition, Mapping) or not isinstance(baseline, Mapping):
        return None
    key = definition.get("key")
    if not isinstance(key, str | int | bool):
        return None
    try:
        baseline_trades = int(baseline["trades"])
        baseline_sum_r = Decimal(str(baseline["sum_r"]))
    except (KeyError, TypeError, ValueError, InvalidOperation):
        logger.warning("Digest %s: stored next focus has a bad baseline, not measured", previous_id)
        return None
    if not baseline_sum_r.is_finite():
        return None
    return di.FocusDefinition(
        dimension=str(definition.get("dimension")),
        key=key,
        label=str(definition.get("label", "")),
        baseline_trades=baseline_trades,
        baseline_sum_r=baseline_sum_r,
        rule=str(focus.get("rule", "")),
        metric=str(focus.get("metric", "")),
    )


def _scope_label(db: Session, account_id: int | None) -> str:
    if account_id is None:
        return ALL_ACCOUNTS_LABEL
    account = db.get(Account, account_id)
    if account is None:
        raise ApiError(404, "not_found", "Account not found", {"account_id": account_id})
    return strip_sizes(account.name) or f"Рахунок {account_id}"


def build_context(db: Session, digest_id: int, account_id: int | None) -> InsightContext:
    digest = db.get(Digest, digest_id)
    if digest is None:
        raise ApiError(404, "not_found", "Digest not found", {"id": digest_id})
    try:
        rules = get_rules()
        tz = rules.timezone
        breakeven_r = rules.breakeven_r_threshold
        labels = _labels(db)
    except ConfigError as exc:
        raise config_error(exc) from exc
    kind: Literal["weekly", "monthly"] = "monthly" if digest.kind == "monthly" else "weekly"
    start, end = digest.period_start, digest.period_end
    starts = _lookback_starts(kind, start)
    rows = _load(db, starts[0], end, tz, account_id)
    strategy = [to_insight_trade(t, tz, breakeven_r) for t in rows if not t.excluded_from_stats]
    excluded = [to_insight_trade(t, tz, breakeven_r) for t in rows if t.excluded_from_stats]
    current = _between(strategy, start, end)
    lookback = tuple(
        di.PeriodTrades(period_label(kind, s), _between(strategy, s, _period_end(kind, s)))
        for s in starts
    )
    weeks = None
    if kind == "monthly":
        weeks = tuple(
            di.PeriodTrades(f"{a:%d.%m}–{b:%d.%m}", _between(current, a, b))
            for a, b in _month_weeks(start, end)
        )
    label = period_label(kind, start)
    insights = di.build_insights(
        di.InsightInput(
            kind=kind,
            current=di.PeriodTrades(label, current),
            lookback=lookback,
            weeks=weeks,
            bias_marks=_bias_marks(db, start, end),
            labels=labels,
            # the focus belongs to the review written on all accounts: measured there only
            previous_focus=previous_focus(db, digest) if account_id is None else None,
            breakeven_r=breakeven_r,
        )
    )
    all_current = [*current, *_between(excluded, start, end)]
    return InsightContext(
        digest=digest,
        scope_label=_scope_label(db, account_id),
        period_label=label,
        insights=insights,
        current=current,
        with_excluded_trades=len(all_current),
        with_excluded_pct=sum(
            (t.pnl_pct for t in all_current if t.pnl_pct is not None), Decimal(0)
        ),
        labels=labels,
    )


# --- JSON ------------------------------------------------------------------------------------


def num(value: Decimal | None) -> str | None:
    return None if value is None else f"{value.quantize(TWO):.2f}"


def finding_json(f: dit.Finding) -> Json:
    return {
        "id": f.id,
        "kind": f.kind,
        "dimension_label": f.dimension_label,
        "key_label": f.key_label,
        "title": f.title,
        "trades": f.trades,
        "r_n": f.r_n,
        "win_rate": num(f.win_rate),
        "sum_r": num(f.sum_r),
        "avg_r": num(f.avg_r),
        "sum_pct": num(f.sum_pct),
        "impact_r": num(f.impact_r),
        "score": num(f.score),
        "small": f.small,
        "pooled": f.pooled,
        "scope_label": f.scope_label,
        "streak": f.streak,
        "evidence_trade_ids": list(f.evidence_trade_ids),
        "focusable": f.focusable,
        "rest_trades": f.rest_trades,
        "rest_sum_r": num(f.rest_sum_r),
    }


def _side(side: dit.Side) -> Json:
    return {"trades": side.trades, "sum_r": num(side.sum_r)}


def _cited_side(side: dit.Side) -> Json:
    return {**_side(side), "evidence_trade_ids": list(side.trade_ids)}


def _row(row: dit.PeriodRow) -> Json:
    return {
        "label": row.label,
        "trades": row.trades,
        "sum_r": num(row.sum_r),
        "win_rate": num(row.win_rate),
        "violations": row.violations,
        "violations_sum_r": num(row.violations_sum_r),
    }


def _violation(row: dit.ViolationRow) -> Json:
    return {
        "label": row.label,
        "trades": row.trades,
        "sum_r": num(row.sum_r),
        "evidence_trade_ids": list(row.evidence_trade_ids),
    }


def _discipline(d: dit.Discipline) -> Json:
    return {
        "violations_count": d.violations_count,
        "violated_trades": d.violated_trades,
        "violated_sum_r": num(d.violated_sum_r),
        "clean_trades": d.clean_trades,
        "clean_sum_r": num(d.clean_sum_r),
        "top_violation": None if d.top_violation is None else _violation(d.top_violation),
        "by_type": [_violation(r) for r in d.by_type],
        "lookback_violated": None if d.lookback_violated is None else _side(d.lookback_violated),
    }


def _execution(e: dit.Execution) -> Json:
    return {
        "winners_with_mfe": e.winners_with_mfe,
        "avg_mfe_r": num(e.avg_mfe_r),
        "avg_realized_r": num(e.avg_realized_r),
        "mfe_left_r": num(e.mfe_left_r),
        "mfe_trade_ids": list(e.mfe_trade_ids),
        "losers_full_sl": _cited_side(e.losers_full_sl),
        "losers_early": _cited_side(e.losers_early),
        "planned_rr": {
            "trades": e.planned_rr.trades,
            "avg_planned_rr": num(e.planned_rr.avg_planned_rr),
            "avg_realized_r": num(e.planned_rr.avg_realized_r),
        },
    }


def focus_review_json(f: dit.FocusReview | None) -> Json | None:
    if f is None:
        return None
    return {
        "label": f.label,
        "rule": f.rule,
        "metric": f.metric,
        "baseline": {"trades": f.baseline_trades, "sum_r": num(f.baseline_sum_r)},
        "measured": {"trades": f.measured_trades, "sum_r": num(f.measured_sum_r)},
        "measured_trade_ids": list(f.measured_trade_ids),
        "verdict": f.verdict,
    }


def insights_json(ctx: InsightContext, account_id: int | None) -> Json:
    i = ctx.insights
    t = i.totals
    days = i.bias.days
    return {
        "scope": {"account_id": account_id, "label": ctx.scope_label},
        "kind": ctx.digest.kind,
        "period_label": ctx.period_label,
        "lookback_label": di.POOLED_LABEL["monthly" if ctx.digest.kind == "monthly" else "weekly"],
        "totals": {
            "in_stats": {
                "label": "у статистиці",
                "trades": t.trades,
                "r_n": t.r_n,
                "sum_r": num(t.sum_r),
                "win_rate": num(t.win_rate),
                "sum_pct": num(t.sum_pct),
            },
            "with_excluded": {
                "label": "з виключеними",
                "trades": ctx.with_excluded_trades,
                "sum_pct": num(ctx.with_excluded_pct),
            },
        },
        "findings": [finding_json(f) for f in i.findings],
        "all_findings": [finding_json(f) for f in i.all_findings],
        "emotions_after": [finding_json(f) for f in i.emotions_after],
        "discipline": _discipline(i.discipline),
        "execution": _execution(i.execution),
        "bias": {
            "days_with_bias": days.days_with_bias,
            "days_marked": days.days_marked,
            "days_correct": days.days_correct,
            "days_wrong": days.days_wrong,
            "days_mixed": days.days_mixed,
            "aligned": _side(i.bias.aligned),
            "counter": _side(i.bias.counter),
        },
        "trend": {
            "periods": [_row(r) for r in i.trend.periods],
            "streaks": [{"label": s.label, "periods": s.periods} for s in i.trend.streaks],
        },
        "weeks": None if i.weeks is None else [_row(r) for r in i.weeks],
        "previous_focus": focus_review_json(i.previous_focus),
        "data_warnings": list(i.data_warnings),
    }


def insights(db: Session, digest_id: int, account_id: int | None) -> Json:
    return insights_json(build_context(db, digest_id, account_id), account_id)
