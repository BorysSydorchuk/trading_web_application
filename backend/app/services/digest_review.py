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
from app.domain import digest_insights_types as dit
from app.errors import config_error
from app.models import Trade
from app.services import digest_insights as insights_service
from app.services.ai.digest_review import (
    JournalTexts,
    ReviewOutcome,
    build_payload,
    journal_ids,
)

type Json = dict[str, Any]


@dataclass(frozen=True)
class ReviewInput:
    payload: Json
    raw_keys: tuple[str, ...]
    findings: dict[str, dit.Finding]  # by id, for the next-focus definition
    current: tuple[di.InsightTrade, ...]  # the period's trades, for the focus baseline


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
            keys.add(value)
    # snake_case keys only: plain words (fear, calm, range…) are also the trader's own words
    # and synonyms, so quoting his journal must not fail the check
    return tuple(sorted(k for k in keys if "_" in k))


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
    # journal texts of every trade the model may cite (findings, violation types, last focus)
    # (capped: a trend or MFE finding may cite many trades; claims may still cite any of them)
    citable = journal_ids(data)  # the insights JSON has the same findings / discipline / focus
    payload = build_payload(data, rules, _journals(db, set(citable)))
    return ReviewInput(payload, keys, {f.id: f for f in ctx.insights.findings}, ctx.current)


def _next_focus(outcome: ReviewOutcome, inp: ReviewInput) -> Json | None:
    if outcome.status != "ok" or outcome.answer is None:
        return None
    focus = outcome.answer.next_focus
    if focus is None:
        return None
    finding = inp.findings.get(focus.finding_id)
    if finding is None or finding.key is None:
        return None
    trades, sum_r, _ids = di.group_totals(finding.dimension, finding.key, inp.current)
    return {
        "finding_id": focus.finding_id,
        "rule": focus.rule,
        "metric": focus.metric,
        "definition": {
            "dimension": finding.dimension,
            "key": finding.key,
            "label": f"{finding.dimension_label} «{finding.key_label}»",
        },
        # this period only (a pooled finding covers 4 weeks; the next week is measured alone)
        "baseline": {"trades": trades, "sum_r": f"{sum_r:.2f}"},
    }


def _discipline_sum_r(payload: Json) -> Json:
    """Backend R of the violated trades: this period and, weekly, the 4-week lookback (owner
    2026-12-09: the strip shows both, so a lucky week does not read as a good habit)."""
    d = payload["discipline"]
    lookback = d.get("lookback_violated")
    return {
        "period": d["violated_sum_r"],
        "lookback": None if lookback is None else lookback["sum_r"],
    }


def review_json(outcome: ReviewOutcome, inp: ReviewInput, now: datetime) -> Json:
    return {
        "status": outcome.status,
        "answer": None if outcome.answer is None else outcome.answer.model_dump(mode="json"),
        "problems": list(outcome.problems),
        "fixups": list(outcome.fixups),
        "next_focus": _next_focus(outcome, inp),
        "discipline_sum_r": _discipline_sum_r(inp.payload),
        "model": outcome.model,
        "created_at": now.isoformat().replace("+00:00", "Z"),
    }


def has_trades(payload: Json) -> bool:
    return int(payload["totals"]["in_stats"]["trades"]) > 0
