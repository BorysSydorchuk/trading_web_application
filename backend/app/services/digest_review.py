# ruff: noqa: RUF001, RUF002 - Ukrainian labels
"""Input and storage of the digest AI review (owner 2026-12-07; docs/api.md).

The review is written on «Усі рахунки». Its next focus is stored with a measurable definition
(the finding's dimension + key and its baseline), so the next period's insights measure it.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config_files import ConfigError, get_journal_fields, get_rules
from app.config_files.rules import RulesConfig
from app.config_files.violations import get_violations
from app.domain import digest_insights as di
from app.errors import config_error
from app.models import Trade
from app.services import digest_insights as insights_service
from app.services.ai.digest_review import JournalTexts, ReviewOutcome, build_payload

type Json = dict[str, Any]

SESSION_KEYS = ("london", "premarket", "ny", "outside")
MIN_RAW_KEY = 2


@dataclass(frozen=True)
class ReviewInput:
    payload: Json
    raw_keys: tuple[str, ...]
    findings: dict[str, di.Finding]  # by id, for the next-focus definition


def owner_rules(rules: RulesConfig) -> list[str]:
    """The owner's rules in Ukrainian, with their values (enabled rules only)."""
    r = rules.rules
    allowed = [w.name for w in rules.sessions if w.entries_allowed]
    names = ", ".join(insights_service.SESSION_LABELS.get(n, n) for n in allowed)
    out: list[tuple[bool, str]] = [
        (r.max_risk_pct.enabled, f"Ризик на угоду не більше {r.max_risk_pct.value}%"),
        (r.max_trades_per_week.enabled, f"Не більше {r.max_trades_per_week.value} угод на тиждень"),
        (
            r.max_reentries_per_idea.enabled,
            f"Не більше {r.max_reentries_per_idea.value} перезаходу в одну ідею",
        ),
        (r.min_planned_rr.enabled, f"Плановий RR не менше {r.min_planned_rr.value}"),
        (r.entry_session.enabled, f"Входи лише в сесіях: {names}"),
        (r.qm_not_in_ny.enabled, "Без моделі QM M5 у сесії Нью-Йорк"),
        (r.no_breakeven.enabled, "Не переносити стоп у беззбиток"),
        (r.sl_moved_away.enabled, "Не відсувати стоп після входу"),
        (r.daily_stop_loss_pct.enabled, f"Денний стоп {r.daily_stop_loss_pct.value}%"),
        (r.weekly_stop_loss_pct.enabled, f"Тижневий стоп {r.weekly_stop_loss_pct.value}%"),
    ]
    return [text for enabled, text in out if enabled]


def raw_keys() -> tuple[str, ...]:
    """Internal keys that must never reach the model or the review text."""
    keys = {v.key for v in get_violations().violations}
    for field in get_journal_fields().fields:
        for option in field.options:
            value = str(option.value)
            if len(value) >= MIN_RAW_KEY and value.lower() != option.label.lower():
                keys.add(value)
    keys.update(SESSION_KEYS)
    return tuple(sorted(keys))


def _journals(db: Session, ids: set[int]) -> list[JournalTexts]:
    if not ids:
        return []
    rows = db.scalars(select(Trade).where(Trade.id.in_(ids)).order_by(Trade.close_time, Trade.id))
    return [
        JournalTexts(
            id=t.id,
            symbol=t.symbol,
            r=insights_service.num(t.r_multiple),
            pct=insights_service.num(t.pnl_pct),
            mistakes=t.mistakes,
            lesson=t.lesson,
            raw_text=t.raw_text,
        )
        for t in rows
    ]


def review_input(db: Session, digest_id: int) -> ReviewInput:
    ctx = insights_service.build_context(db, digest_id, None)
    data = insights_service.insights_json(ctx, None)
    try:
        rules = owner_rules(get_rules())
        keys = raw_keys()
    except ConfigError as exc:
        raise config_error(exc) from exc
    ids: set[int] = set()
    for f in ctx.insights.findings:
        ids.update(f.evidence_trade_ids)
    payload = build_payload(data, rules, _journals(db, ids))
    return ReviewInput(payload, keys, {f.id: f for f in ctx.insights.findings})


def _next_focus(outcome: ReviewOutcome, findings: dict[str, di.Finding]) -> Json | None:
    focus = outcome.answer.next_focus
    if outcome.status != "ok" or focus is None:
        return None
    finding = findings.get(focus.finding_id)
    if finding is None or finding.key is None:
        return None
    return {
        "finding_id": focus.finding_id,
        "rule": focus.rule,
        "metric": focus.metric,
        "definition": {
            "dimension": finding.dimension,
            "key": finding.key,
            "label": f"{finding.dimension_label} «{finding.key_label}»",
        },
        "baseline": {"trades": finding.trades, "sum_r": str(finding.sum_r)},
    }


def review_json(outcome: ReviewOutcome, findings: dict[str, di.Finding], now: datetime) -> Json:
    return {
        "status": outcome.status,
        "answer": outcome.answer.model_dump(mode="json"),
        "problems": list(outcome.problems),
        "next_focus": _next_focus(outcome, findings),
        "model": outcome.model,
        "created_at": now.isoformat().replace("+00:00", "Z"),
    }


def has_trades(payload: Json) -> bool:
    return int(payload["totals"]["in_stats"]["trades"]) > 0
