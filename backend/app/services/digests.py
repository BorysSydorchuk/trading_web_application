"""Weekly / monthly digests (PRD 6.7; docs/api.md "Digests API", "Norm and deviation").

Generating a digest reads, with a fixed number of queries whatever the data size: the
accounts (archived ones too: archiving only hides an account from current views, PM
2026-12-01; its trades stay in every digest), the closed trades from the norm-window start to
the period end (with
their rule violations), the first close per account, and the period's bias entries. The
result is a JSON snapshot in ``digests.metrics`` (``app.services.digest_snapshot``).
Periods and the suggestion clock are Brussels local time (DECISIONS 2026-10-31).
"""

from __future__ import annotations

import json
import logging
import time as time_module
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import ColumnElement, Date, and_, cast, func, or_, select
from sqlalchemy.orm import Session, selectinload

from app.config_files import ConfigError, get_rules
from app.config_files.journal_fields import RELATION_FIELDS, JournalField
from app.domain import digest_metrics as dm
from app.domain.digest_breakdowns import JournalSpec, ShowIfSpec
from app.domain.money_text import has_money
from app.domain.sessions import DEFAULT_TZ
from app.errors import ApiError, config_error
from app.models import Account, BiasEntry, BiasNote, Digest, Trade
from app.models.enums import BiasKind, DigestKind, ExcursionStatus
from app.schemas import digests as schemas
from app.schemas.dashboard import money_str
from app.services.ai.digest_payload import TradeTexts
from app.services.ai.digest_summary import SummaryInput
from app.services.digest_snapshot import (
    ExcludedTrade,
    Json,
    Scope,
    SnapshotInput,
    build_snapshot,
    shown_numbers,
    without_legacy_pct,
)
from app.services.journal_options import effective_journal_fields

logger = logging.getLogger(__name__)

SUGGESTION_HOUR = time(16)
FRIDAY = 4
# Journal field types without a digest breakdown (chart links).
_NO_BREAKDOWN_TYPES = frozenset({"links"})
_DAILY_BIAS_KINDS = (BiasKind.PRE_LONDON.value, BiasKind.PRE_NY.value)
# The badge counts a period without a saved digest only when it ended on this day or later
# (the feature started 2026-12-01): older history, or the history of an account added later,
# never floods it. Saved digests always count.
UNVIEWED_SINCE = date(2026, 12, 1)
_KINDS: tuple[dm.PeriodKind, ...] = ("weekly", "monthly")


# --- time helpers ----------------------------------------------------------------------------


def _zone() -> ZoneInfo:
    return ZoneInfo(DEFAULT_TZ)


def _local_midnight_utc(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=_zone()).astimezone(UTC)


def _period(kind: dm.PeriodKind, day: date) -> tuple[date, date]:
    start = dm.period_start(kind, day)
    return start, dm.period_end(kind, start)


# --- loading ---------------------------------------------------------------------------------


def _closed() -> ColumnElement[bool]:
    return and_(Trade.close_time.is_not(None), Trade.net_pnl.is_not(None))


def _journal_specs(db: Session) -> tuple[JournalField, ...]:
    """Fields the digest reads, in file order: the analytics fields with a breakdown
    (relation fields have their own sections) plus the show_if parents they need. Hidden
    options stay in the lists, so history statistics keep them."""
    fields = effective_journal_fields(db).fields
    analysed = [
        f
        for f in fields
        if f.analytics and f.type not in _NO_BREAKDOWN_TYPES and f.key not in RELATION_FIELDS
    ]
    parents = {f.show_if.field for f in analysed if f.show_if is not None}
    return tuple(f for f in fields if f in analysed or f.key in parents)


def breakdown_specs(fields: Sequence[JournalField]) -> tuple[JournalSpec, ...]:
    """The analytics fields as the digest breakdowns see them (M8-04..08)."""
    return tuple(
        JournalSpec(
            key=f.key,
            multi=f.type == "multi_enum",
            options=tuple(f.option_values()),
            show_if=None if f.show_if is None else ShowIfSpec(f.show_if.field, f.show_if.includes),
        )
        for f in fields
        if f.analytics
    )


def _journal_value(value: Any, multi: bool) -> dm.JournalValue:
    if multi:
        if value is None or isinstance(value, str):
            return (value,) if value else None
        items = tuple(str(v) for v in value) if isinstance(value, list | tuple) else ()
        return items or None
    if value is None or isinstance(value, str | int | bool):
        return value
    return str(value)  # e.g. a float or list typed into `extra` by hand


def _to_digest_trade(
    trade: Trade, specs: Sequence[JournalField], breakeven_r: Decimal
) -> dm.DigestTrade:
    extra = trade.extra or {}
    journal = {
        f.key: _journal_value(
            extra.get(f.key) if f.storage == "extra" else getattr(trade, f.key),
            f.type == "multi_enum",
        )
        for f in specs
    }
    close_time, net_pnl = trade.close_time, trade.net_pnl
    if close_time is None or net_pnl is None:  # excluded by _closed(); keeps the types honest
        raise ValueError(f"trade {trade.id} is not closed")
    return dm.DigestTrade(
        id=trade.id,
        account_id=trade.account_id,
        symbol=trade.symbol,
        close_time=close_time,
        net_pnl=net_pnl,
        r_multiple=trade.r_multiple,
        session=trade.session,
        hour=trade.hour,
        weekday=trade.weekday,
        bias_alignment=trade.bias_alignment_override or trade.bias_alignment,
        bias_alignment_weekly=trade.bias_alignment_weekly,
        bias_alignment_monthly=trade.bias_alignment_monthly,
        journal=journal,
        violations=tuple(v.rule_key for v in trade.rule_violations),
        breakeven_r_threshold=breakeven_r,
        mfe_r=trade.mfe_r if trade.excursion_status == ExcursionStatus.FINAL.value else None,
    )


@dataclass(frozen=True)
class _Loaded:
    """Closed trades split by M8-01: strategy trades and those excluded from statistics."""

    strategy: list[dm.DigestTrade]
    excluded: list[dm.DigestTrade]
    reasons: dict[int, str]


def _load_trades(
    db: Session,
    since: date,
    until: date,
    specs: Sequence[JournalField],
    breakeven_r: Decimal,
) -> _Loaded:
    """Closed trades of every account (archived too) with a Brussels close date in
    [since, until]."""
    rows = db.scalars(
        select(Trade)
        .where(
            _closed(),
            Trade.close_time >= _local_midnight_utc(since),
            Trade.close_time < _local_midnight_utc(until + timedelta(days=1)),
        )
        .options(selectinload(Trade.rule_violations))
        .order_by(Trade.close_time, Trade.id)
    ).all()
    loaded = _Loaded(strategy=[], excluded=[], reasons={})
    for trade in rows:
        item = _to_digest_trade(trade, specs, breakeven_r)
        if trade.excluded_from_stats:
            loaded.excluded.append(item)
            loaded.reasons[trade.id] = trade.excluded_reason or ""
        else:
            loaded.strategy.append(item)
    return loaded


def _first_close_by_account(db: Session) -> dict[int, date]:
    rows = db.execute(
        select(Trade.account_id, func.min(Trade.close_time))
        .where(_closed())
        .group_by(Trade.account_id)
    )
    return {account_id: dm.brussels_date(first) for account_id, first in rows if first is not None}


def _bias_marks(db: Session, start: date, end: date) -> dict[str, list[bool | None]]:
    """Daily + weekly notes inside the period, the monthly note of the start's month."""
    in_period = BiasNote.period_date.between(start, end)
    rows = db.execute(
        select(BiasNote.kind, BiasEntry.was_correct)
        .join(BiasEntry, BiasEntry.bias_note_id == BiasNote.id)
        .where(
            or_(
                and_(BiasNote.kind.in_(_DAILY_BIAS_KINDS), in_period),
                and_(BiasNote.kind == BiasKind.WEEKLY.value, in_period),
                and_(
                    BiasNote.kind == BiasKind.MONTHLY.value,
                    BiasNote.period_date == start.replace(day=1),
                ),
            )
        )
        .order_by(BiasEntry.id)
    )
    marks: dict[str, list[bool | None]] = {}
    for kind, was_correct in rows:
        scope = "daily" if kind in _DAILY_BIAS_KINDS else kind
        marks.setdefault(scope, []).append(was_correct)
    return marks


# --- snapshot --------------------------------------------------------------------------------


def _currency(period: Sequence[dm.DigestTrade], accounts: Mapping[int, Account]) -> str | None:
    used = {accounts[t.account_id].currency for t in period}
    if len(used) > 1:
        raise ApiError(
            409,
            "mixed_currency",
            "The period has trades in more than one account currency",
            {"currencies": sorted(used)},
        )
    if used:
        return used.pop()
    every = {a.currency for a in accounts.values()}
    return every.pop() if len(every) == 1 else None


@dataclass(frozen=True)
class _Trades:
    """Strategy trades of the period and of the norm window."""

    period: Sequence[dm.DigestTrade]
    window: Sequence[dm.DigestTrade]

    def of(self, account_id: int) -> _Trades:
        def mine(trades: Sequence[dm.DigestTrade]) -> list[dm.DigestTrade]:
            return [t for t in trades if t.account_id == account_id]

        return _Trades(mine(self.period), mine(self.window))


def _scope(trades: _Trades, first: date | None, start: date) -> Scope:
    days = 0 if first is None else dm.weekdays_between(first, start)
    return Scope(
        period=trades.period,
        window=trades.window,
        norm_available=days >= dm.NORM_MIN_TRADING_DAYS,
    )


def _snapshot(db: Session, kind: dm.PeriodKind, start: date, end: date) -> Json:
    try:
        rules = get_rules()
        sigma = rules.digest.deviation_sigma
        breakeven_r = rules.breakeven_r_threshold
        specs = _journal_specs(db)
    except ConfigError as exc:
        raise config_error(exc) from exc
    accounts = {a.id: a for a in db.scalars(select(Account))}
    loaded = _load_trades(db, dm.norm_window_start(kind, start), end, specs, breakeven_r)
    # M8-01: every strategy number (period, norm window, sections, charts) skips excluded
    # trades (PM 2026-12-01: as if they did not happen); they are listed apart so the totals
    # reconcile with the accounts, whose «Сума % угод» line does count them.
    period = dm.trades_in_period(loaded.strategy, kind, start)
    excluded = dm.trades_in_period(loaded.excluded, kind, start)
    trades = _Trades(
        period=period,
        window=dm.norm_window_trades(loaded.strategy, kind, start),
    )
    currency = _currency([*period, *excluded], accounts)
    firsts = _first_close_by_account(db)
    period_accounts = sorted({t.account_id for t in period})
    by_account = {a: _scope(trades.of(a), firsts.get(a), start) for a in period_accounts}
    inp = SnapshotInput(
        kind=kind,
        start=start,
        currency=currency,
        sigma=sigma,
        # a non-finite size (NUMERIC NaN) is left out, so its % is null instead of a 500
        sizes={
            a.id: a.reference_balance for a in accounts.values() if a.reference_balance.is_finite()
        },
        account_names={a.id: a.name for a in accounts.values()},
        combined=_scope(trades, min(firsts.values(), default=None), start),
        by_account=by_account,
        journal_fields=breakdown_specs(specs),
        bias_marks=_bias_marks(db, start, end),
        excluded=[ExcludedTrade(trade=t, reason=loaded.reasons[t.id]) for t in excluded],
    )
    return build_snapshot(inp)


# --- read models -----------------------------------------------------------------------------


def _is_reviewed(*texts: str | None) -> bool:
    return any(texts)


def _next_bias_note_id(db: Session, digest: Digest) -> int | None:
    next_start = digest.period_end + timedelta(days=1)
    kind = BiasKind.WEEKLY if digest.kind == DigestKind.WEEKLY.value else BiasKind.MONTHLY
    return db.scalar(
        select(BiasNote.id).where(BiasNote.kind == kind.value, BiasNote.period_date == next_start)
    )


def _out(db: Session, digest: Digest) -> schemas.DigestOut:
    return schemas.DigestOut(
        id=digest.id,
        kind=digest.kind,
        period_start=digest.period_start,
        period_end=digest.period_end,
        generated_at=digest.generated_at,
        what_worked=digest.what_worked,
        what_to_fix=digest.what_to_fix,
        focus_next=digest.focus_next,
        ai_summary=digest.ai_summary,
        ai_summary_stale_at=digest.ai_summary_stale_at,
        ai_summary_has_money=has_money(digest.ai_summary),
        ai_review=digest.ai_review,
        reviewed=_is_reviewed(digest.what_worked, digest.what_to_fix, digest.focus_next),
        reviewed_at=digest.reviewed_at,
        viewed_at=digest.viewed_at,
        next_bias_note_id=_next_bias_note_id(db, digest),
        metrics=without_legacy_pct(digest.metrics),
    )


def _find(db: Session, kind: str, start: date) -> Digest | None:
    return db.scalar(select(Digest).where(Digest.kind == kind, Digest.period_start == start))


def _get_or_404(db: Session, digest_id: int) -> Digest:
    digest = db.get(Digest, digest_id)
    if digest is None:
        raise ApiError(404, "not_found", f"Digest {digest_id} not found")
    return digest


# --- public API ------------------------------------------------------------------------------


def generate(
    db: Session, kind: dm.PeriodKind, day: date, now: datetime
) -> tuple[schemas.DigestOut, bool]:
    """Create or regenerate the digest of the period containing ``day``; True = created.

    Review texts and ai_summary of an existing digest are kept.
    """
    start, end = _period(kind, day)
    if start > dm.brussels_date(now):
        raise ApiError(422, "period_in_future", f"The {kind} period {start} has not started yet")
    metrics = _snapshot(db, kind, start, end)
    digest = _find(db, kind, start)
    created = digest is None
    if digest is None:
        digest = Digest(kind=kind, period_start=start, period_end=end)
        db.add(digest)
    digest.metrics = metrics
    digest.generated_at = now
    db.commit()
    logger.info("Digest %s %s %s", kind, start, "created" if created else "regenerated")
    return _out(db, digest), created


def recompute_for_trade(db: Session, close_time: datetime | None, now: datetime) -> list[int]:
    """M8-01b: after an exclude / include, recompute the saved weekly and monthly digests of
    the trade's close date (one row holds the combined and the per-account blocks).

    Numbers only: review texts and the AI summary text stay; a saved summary is marked stale
    when the numbers changed. No digest is created. An open trade touches none. Flushes,
    never commits (same transaction as the exclusion, so a failure leaves both unchanged).
    Returns the ids of the recomputed digests.
    """
    if close_time is None:
        return []
    day = dm.brussels_date(close_time)
    updated: list[int] = []
    kinds: tuple[dm.PeriodKind, ...] = ("weekly", "monthly")
    for kind in kinds:
        start, _end = _period(kind, day)
        digest = _find(db, kind, start)
        if digest is None:
            continue
        _recompute(db, digest, now)
        updated.append(digest.id)
        logger.info("Digest %s %s recomputed after a statistics exclusion change", kind, start)
    db.flush()
    return updated


def _recompute(db: Session, digest: Digest, now: datetime) -> bool:
    """Numbers only (review texts and summary text kept); True = they changed. A saved AI
    summary gets the stale mark when the numbers changed."""
    metrics = _snapshot(db, _period_kind(digest), digest.period_start, digest.period_end)
    changed = shown_numbers(metrics) != shown_numbers(digest.metrics)
    if (digest.ai_summary or digest.ai_review) and changed:
        digest.ai_summary_stale_at = now
    digest.metrics = metrics
    digest.generated_at = now
    return changed


def _period_kind(digest: Digest) -> dm.PeriodKind:
    return "weekly" if digest.kind == "weekly" else "monthly"


def refresh(db: Session, digest: Digest, now: datetime) -> bool:
    """Live numbers (owner 2026-12-10, review R-02): recompute the saved digest from the current
    trades, sizes and exclusions; store only when anything differs (True). A saved AI review /
    summary is never regenerated here: it gets the stale mark when the shown numbers changed,
    and only the owner's «Оновити» makes a new one. Flushes nothing, never commits.

    Unlike ``_recompute`` (exclude / include, always rewrites and bumps ``generated_at``), this
    writes nothing when the snapshot is the same, so the periodic job is idempotent."""
    metrics = _json_roundtrip(
        _snapshot(db, _period_kind(digest), digest.period_start, digest.period_end)
    )
    if metrics == digest.metrics:
        return False
    if (digest.ai_summary or digest.ai_review) and shown_numbers(metrics) != shown_numbers(
        digest.metrics
    ):
        digest.ai_summary_stale_at = now
    digest.metrics = metrics
    digest.generated_at = now
    return True


def _json_roundtrip(metrics: Json) -> Json:
    """The snapshot as JSONB gives it back (tuples -> lists ...), so equality means «same».
    No ``default``: a non-JSON value fails here as loudly as on store."""
    loaded: Json = json.loads(json.dumps(metrics))
    return loaded


def _log_refresh_failure(digest_id: int, exc: Exception, what: str) -> None:
    """A known refusal (mixed currency, config) is one warning line; anything else is logged
    with its traceback."""
    if isinstance(exc, ApiError):
        logger.warning("Digest %s %s: %s (%s)", digest_id, what, exc.code, exc)
    else:
        logger.exception("Digest %s %s", digest_id, what)


def _refresh_on_open(db: Session, digest: Digest, now: datetime) -> None:
    """Opening a digest shows live numbers; a failed recompute shows the stored ones (logged),
    never a failed page."""
    digest_id = digest.id  # read before a rollback expires the object
    try:
        changed = refresh(db, digest, now)
        if changed:
            db.commit()
    except Exception as exc:  # any failure: the stored numbers, never a 500
        db.rollback()
        _log_refresh_failure(digest_id, exc, "numbers not recomputed on open; stored numbers shown")
        return
    if changed:
        logger.info("Digest %s numbers recomputed on open", digest_id)


def refresh_stored(db: Session, digest_id: int, now: datetime) -> None:
    """Before an AI review / summary: the stored numbers match the data the AI will see, so a
    later refresh does not mark the fresh review stale (review HIGH 2026-12-10). 404 unknown."""
    _refresh_on_open(db, _get_or_404(db, digest_id), now)


def refresh_all(db: Session, now: datetime) -> list[int]:
    """Worker job: refresh every saved digest; ids of those that changed, in period order.
    One failing digest is logged and skipped; each change is committed on its own."""
    started = time_module.monotonic()
    ids = list(db.scalars(select(Digest.id).order_by(Digest.period_start, Digest.id)))
    changed: list[int] = []
    for digest_id in ids:
        try:
            digest = db.get(Digest, digest_id)
            if digest is not None and refresh(db, digest, now):
                db.commit()
                changed.append(digest_id)
        except Exception as exc:  # one bad digest never stops the others
            db.rollback()
            _log_refresh_failure(digest_id, exc, "live refresh failed; it keeps its numbers")
    elapsed = time_module.monotonic() - started
    if changed:
        logger.info("Digests recomputed (live numbers): %s", changed)
    logger.debug("Digest live refresh: %d digests in %.2f s", len(ids), elapsed)
    return changed


def recompute_all(db: Session, now: datetime) -> list[tuple[int, bool]]:
    """Recompute every saved digest after a formula change (M8-10b fixes: shared % base).
    Flushes, never commits. Returns (digest id, numbers changed) in period order."""
    digests = db.scalars(select(Digest).order_by(Digest.period_start, Digest.id)).all()
    result = [(digest.id, _recompute(db, digest, now)) for digest in digests]
    db.flush()
    return result


def create_missing(db: Session, now: datetime) -> list[tuple[Digest, int]]:
    """Digests (numbers only) of every closed period with counted trades and no digest, oldest
    first, each with its trade count (PM 2026-12-01). A period the menu badge does not count
    (older than ``UNVIEWED_SINCE``) is saved as viewed, so the badge stays as it was. A period in
    two currencies cannot have a digest and is skipped with a log line. Flushes, never commits."""
    today = dm.brussels_date(now)
    done = {(kind, start) for kind, start in db.execute(select(Digest.kind, Digest.period_start))}
    missing = [
        item
        for item in _virtual_items(db, _KINDS, today, done)
        if _is_closed(item.period_end, today)
    ]
    created: list[tuple[Digest, int]] = []
    for item in sorted(missing, key=lambda i: (i.period_start, i.kind)):
        kind: dm.PeriodKind = "weekly" if item.kind == "weekly" else "monthly"
        try:
            metrics = _snapshot(db, kind, item.period_start, item.period_end)
        except ApiError as exc:
            if exc.code != "mixed_currency":
                raise
            logger.warning("Digest %s %s skipped: two currencies", kind, item.period_start)
            continue
        digest = Digest(
            kind=kind,
            period_start=item.period_start,
            period_end=item.period_end,
            metrics=metrics,
            generated_at=now,
            viewed_at=None if item.unviewed else now,
        )
        db.add(digest)
        created.append((digest, item.trades))
    db.flush()
    return created


def get(db: Session, digest_id: int, now: datetime) -> schemas.DigestOut:
    digest = _get_or_404(db, digest_id)
    _refresh_on_open(db, digest, now)
    return _out(db, digest)


def get_by_period(db: Session, kind: dm.PeriodKind, day: date, now: datetime) -> schemas.DigestOut:
    start, _ = _period(kind, day)
    digest = _find(db, kind, start)
    if digest is None:
        raise ApiError(404, "not_found", f"No {kind} digest for the period starting {start}")
    _refresh_on_open(db, digest, now)
    return _out(db, digest)


def _review_texts(digest: Digest) -> tuple[str | None, ...]:
    return tuple(getattr(digest, name) for name in schemas.REVIEW_FIELDS)


def update_review(
    db: Session, digest_id: int, patch: schemas.DigestPatch, now: datetime
) -> schemas.DigestOut:
    """Set the given review texts; ``""`` / null clears. Snapshot and ai_summary untouched.

    ``reviewed_at`` becomes ``now`` when a text changed and one stays non-empty, null when
    all three are empty, and is kept otherwise (docs/api.md "M6", ``digests.reviewed_at``).
    """
    digest = _get_or_404(db, digest_id)
    before = _review_texts(digest)
    for name in schemas.REVIEW_FIELDS:
        if name in patch.model_fields_set:
            value = getattr(patch, name)
            setattr(digest, name, value if value and value.strip() else None)
    after = _review_texts(digest)
    if not _is_reviewed(*after):
        digest.reviewed_at = None
    elif after != before:
        digest.reviewed_at = now
    db.commit()
    return _out(db, digest)


def _snapshot_trade_ids(metrics: Mapping[str, Any]) -> list[int]:
    ids = metrics.get("trade_ids")
    if not isinstance(ids, list):
        return []
    return [i for i in ids if isinstance(i, int) and not isinstance(i, bool)]


def ai_summary_input(db: Session, digest_id: int) -> SummaryInput:
    """The stored snapshot and the journal texts of its ``trade_ids`` (404 for an unknown id).

    Only the snapshot's trades: a trade closed after the snapshot was generated is not in the
    numbers either, so it stays out of the texts too.
    """
    digest = _get_or_404(db, digest_id)
    metrics: Mapping[str, Any] = digest.metrics if isinstance(digest.metrics, Mapping) else {}
    ids = _snapshot_trade_ids(metrics)
    rows = (
        db.execute(
            select(
                Trade.id,
                Trade.account_id,
                Trade.symbol,
                Trade.pnl_pct,
                Trade.r_multiple,
                Trade.mistakes,
                Trade.lesson,
                Trade.raw_text,
            )
            .where(Trade.id.in_(ids))
            .order_by(Trade.close_time, Trade.id)
        ).all()
        if ids
        else []
    )
    return SummaryInput(
        kind=digest.kind,
        period_start=digest.period_start,
        period_end=digest.period_end,
        snapshot=metrics,
        trades=[TradeTexts(*row) for row in rows],
    )


def store_ai_review(
    db: Session, digest_id: int, review: dict[str, Any], started_at: datetime
) -> schemas.DigestOut:
    """Save the structured AI review (owner 2026-12-07); 404 if deleted meanwhile.

    The stale mark is cleared only when it predates the request: a recompute during the
    (slow) AI call means the review was written on old numbers. A review that failed the
    grounding check keeps the stored next focus (also after repeated failures), so next
    period's focus measurement is not lost by a failed refresh.
    """
    digest = _get_or_404(db, digest_id)
    stored = digest.ai_review
    if (
        review.get("status") != "ok"
        and review.get("next_focus") is None
        and isinstance(stored, dict)
        and stored.get("next_focus") is not None
    ):
        review = {**review, "next_focus": stored["next_focus"]}
    digest.ai_review = review
    stale = digest.ai_summary_stale_at
    if stale is None or stale <= started_at:
        digest.ai_summary_stale_at = None
    db.commit()
    return _out(db, digest)


def store_ai_summary(db: Session, digest_id: int, summary: str) -> schemas.DigestOut:
    """Save the AI summary (snapshot and review texts untouched); 404 if deleted meanwhile."""
    digest = _get_or_404(db, digest_id)
    digest.ai_summary = summary
    digest.ai_summary_stale_at = None
    db.commit()
    return _out(db, digest)


def _summary_value(block: Mapping[str, Any], name: str, default: Any) -> Any:
    entry = block.get(name)
    return entry.get("value", default) if isinstance(entry, Mapping) else default


def _created_items(
    db: Session, kind: dm.PeriodKind | None, today: date
) -> list[schemas.DigestListItem]:
    """Created digests, newest period first; summary numbers from the snapshot (one query)."""
    query = select(
        Digest.id,
        Digest.kind,
        Digest.period_start,
        Digest.period_end,
        Digest.generated_at,
        Digest.what_worked,
        Digest.what_to_fix,
        Digest.focus_next,
        Digest.reviewed_at,
        Digest.viewed_at,
        # Only what the row and the legacy percent check need (not the whole snapshot).
        Digest.metrics["pct_basis"].label("pct_basis"),
        Digest.metrics["combined"].label("combined"),
        Digest.metrics["by_account"].label("by_account"),
        Digest.metrics["excluded"].label("excluded"),
    ).order_by(Digest.period_start.desc(), Digest.id.desc())
    if kind is not None:
        query = query.where(Digest.kind == kind)
    items = []
    for row in db.execute(query):
        shown = without_legacy_pct(
            {
                "pct_basis": row.pct_basis,
                "combined": row.combined,
                "by_account": row.by_account,
                "excluded": row.excluded,
            }
        )
        combined = shown["combined"] if isinstance(shown["combined"], Mapping) else {}
        stored = combined.get("metrics")
        summary: Mapping[str, Any] = stored if isinstance(stored, Mapping) else {}
        items.append(
            schemas.DigestListItem(
                id=row.id,
                kind=row.kind,
                period_start=row.period_start,
                period_end=row.period_end,
                generated_at=row.generated_at,
                trades=_summary_value(summary, "trades", 0),
                net_pnl=_summary_value(summary, "net_pnl", "0.00"),
                net_pnl_pct=_summary_value(summary, "net_pnl_pct", None),
                total_r=_summary_value(summary, "total_r", "0.0000"),
                win_rate=_summary_value(summary, "win_rate", None),
                reviewed=_is_reviewed(row.what_worked, row.what_to_fix, row.focus_next),
                reviewed_at=row.reviewed_at,
                unviewed=row.viewed_at is None and _is_closed(row.period_end, today),
            )
        )
    return items


def _closed_by_day(db: Session) -> list[tuple[date, str, int, Decimal]]:
    """(Brussels close date, currency, counted closed trades, net P&L) of every
    account (archived too), one query. M8-01: like the created rows (strategy numbers),
    excluded trades are
    not counted; their currency still is (the digest cannot be created in two currencies)."""
    counted = Trade.excluded_from_stats.is_(False)
    day = cast(func.timezone(DEFAULT_TZ, Trade.close_time), Date).label("day")
    rows = db.execute(
        select(
            day,
            Account.currency,
            func.count(Trade.id).filter(counted),
            func.sum(Trade.net_pnl).filter(counted),
        )
        .join(Account, Account.id == Trade.account_id)
        .where(_closed())
        .group_by(day, Account.currency)
    )
    return [(d, currency, int(n), total or Decimal(0)) for d, currency, n, total in rows]


def _virtual_items(
    db: Session, kinds: Sequence[dm.PeriodKind], today: date, created: set[tuple[str, date]]
) -> list[schemas.DigestListItem]:
    """Started periods with >= 1 closed trade and no created digest (``id`` null)."""
    totals: dict[tuple[dm.PeriodKind, date], tuple[int, Decimal]] = {}
    currencies: dict[tuple[dm.PeriodKind, date], set[str]] = {}
    for day, currency, count, net in _closed_by_day(db):
        for kind in kinds:
            key = (kind, dm.period_start(kind, day))
            currencies.setdefault(key, set()).add(currency)
            n, total = totals.get(key, (0, Decimal(0)))
            totals[key] = (n + count, total + net)
    return [
        schemas.DigestListItem(
            id=None,
            kind=kind,
            period_start=start,
            period_end=dm.period_end(kind, start),
            generated_at=None,
            trades=count,
            net_pnl=money_str(net),
            net_pnl_pct=None,
            total_r=None,
            win_rate=None,
            reviewed=False,
            reviewed_at=None,
            unviewed=_virtual_unviewed(dm.period_end(kind, start), today, currencies[kind, start]),
        )
        for (kind, start), (count, net) in totals.items()
        if count > 0 and start <= today and (kind, start) not in created
    ]


def list_digests(db: Session, kind: dm.PeriodKind | None, now: datetime) -> schemas.DigestList:
    """Created digests merged with virtual rows; newest period first, created before virtual."""
    today = dm.brussels_date(now)
    created = _created_items(db, kind, today)
    kinds = _KINDS if kind is None else (kind,)
    done = {(item.kind, item.period_start) for item in created}
    virtual = _virtual_items(db, kinds, today, done)
    virtual.sort(key=lambda item: (item.period_start, item.kind), reverse=True)
    # stable sort: created rows keep their order and stay ahead of virtual ones on a tie
    merged = sorted(
        [*created, *virtual],
        key=lambda item: (item.period_start, item.id is not None),
        reverse=True,
    )
    return schemas.DigestList(items=merged)


# --- viewed (menu badge) ---------------------------------------------------------------------


def _is_closed(end: date, today: date) -> bool:
    """The (inclusive) period end is over in Brussels."""
    return end < today


def _virtual_unviewed(end: date, today: date, currencies: set[str]) -> bool:
    """A closed period without a saved digest. Two currencies: the digest cannot be created
    (409 mixed_currency), so it could never be opened and cleared."""
    return _is_closed(end, today) and end >= UNVIEWED_SINCE and len(currencies) == 1


def mark_viewed(db: Session, digest_id: int, now: datetime) -> schemas.DigestOut:
    """The owner opened the digest: the first opening after the period closed is kept.

    A digest opened while its period is still running stays unviewed (its final numbers were
    not seen yet). Idempotent; generate / recompute never touch ``viewed_at``.
    """
    digest = _get_or_404(db, digest_id)
    if digest.viewed_at is None and _is_closed(digest.period_end, dm.brussels_date(now)):
        digest.viewed_at = now
        db.commit()
    return _out(db, digest)


def unviewed_count(db: Session, now: datetime) -> schemas.UnviewedDigests:
    """Closed weeks and months not opened yet: saved digests without ``viewed_at`` and closed
    periods with trades whose digest was never opened (it is created on opening)."""
    items = list_digests(db, None, now).items
    return schemas.UnviewedDigests(count=sum(1 for item in items if item.unviewed))


# --- suggestion ------------------------------------------------------------------------------


def _last_weekday(month_start: date) -> date:
    day = dm.period_end("monthly", month_start)
    while day.weekday() >= dm.SATURDAY:
        day -= timedelta(days=1)
    return day


def _due(kind: dm.PeriodKind, start: date) -> datetime:
    """When the suggestion of the period starting ``start`` appears (aware Brussels time)."""
    day = start + timedelta(days=FRIDAY) if kind == "weekly" else _last_weekday(start)
    return datetime.combine(day, SUGGESTION_HOUR, tzinfo=_zone())


def _next_start(kind: dm.PeriodKind, start: date) -> date:
    return dm.period_end(kind, start) + timedelta(days=1)


def _latest_unreviewed(
    kind: dm.PeriodKind, first: date, now: datetime, reviewed: set[tuple[str, date]]
) -> schemas.PeriodRef | None:
    """The latest due period, if it has no review; older periods never come back (PM)."""
    start = dm.period_start(kind, first)
    latest: date | None = None
    while now >= _due(kind, start):
        latest = start
        start = _next_start(kind, start)
    if latest is None or (kind, latest) in reviewed:
        return None
    return schemas.PeriodRef(period_start=latest)


def suggestion(db: Session, now: datetime) -> schemas.DigestSuggestion:
    """Latest due period of each kind (from the first closed trade on) when it has no review."""
    first_close = db.scalar(select(func.min(Trade.close_time)).where(_closed()))
    if first_close is None:
        return schemas.DigestSuggestion(weekly=None, monthly=None)
    has_review = or_(
        *(
            func.length(col) > 0
            for col in (Digest.what_worked, Digest.what_to_fix, Digest.focus_next)
        )
    )
    reviewed = {
        (k, s) for k, s in db.execute(select(Digest.kind, Digest.period_start).where(has_review))
    }
    first = dm.brussels_date(first_close)
    return schemas.DigestSuggestion(
        weekly=_latest_unreviewed("weekly", first, now, reviewed),
        monthly=_latest_unreviewed("monthly", first, now, reviewed),
    )
