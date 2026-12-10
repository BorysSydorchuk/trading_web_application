"""/api/digests: weekly and monthly digests (docs/api.md "Digests API")."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Response, status
from sqlalchemy.orm import Session

from app.api.ai import (
    ai_call_error,
    extraction_settings,
    get_ai_debug_dir,
    get_key_tracker,
    get_model_client,
    get_usage_log,
)
from app.clock import utc_now
from app.config import get_settings
from app.config_files import get_ai_models
from app.db import get_db
from app.errors import ApiError
from app.schemas import ai as schemas_ai
from app.schemas import digests as schemas
from app.services import digest_insights as insights_service
from app.services import digest_review as review_service
from app.services import digests as service
from app.services.ai.client import ModelClient
from app.services.ai.digest_review import review_digest
from app.services.ai.digest_summary import summarise_digest
from app.services.ai.extraction import ExtractionFailed
from app.services.ai.key_status import KeyStatusTracker
from app.services.ai.model_choice import one_off_settings, resolve
from app.services.ai.usage_log import UsageLog

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/digests", tags=["digests"])


@router.post("", response_model=schemas.DigestOut)
def create_digest(
    body: schemas.DigestCreate,
    response: Response,
    db: Session = Depends(get_db),
    now: datetime = Depends(utc_now),
) -> schemas.DigestOut:
    """Create (201) or regenerate (200) the digest of the period containing ``date``."""
    digest, created = service.generate(db, body.kind, body.date, now)
    response.status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
    return digest


@router.get("", response_model=schemas.DigestList)
def list_digests(
    kind: schemas.DigestKindIn | None = None,
    db: Session = Depends(get_db),
    now: datetime = Depends(utc_now),
) -> schemas.DigestList:
    return service.list_digests(db, kind, now)


# Static paths before "/{digest_id}" so they are not read as an id.
@router.get("/suggestion", response_model=schemas.DigestSuggestion)
def get_suggestion(
    db: Session = Depends(get_db), now: datetime = Depends(utc_now)
) -> schemas.DigestSuggestion:
    return service.suggestion(db, now)


@router.get("/unviewed", response_model=schemas.UnviewedDigests)
def get_unviewed(
    db: Session = Depends(get_db), now: datetime = Depends(utc_now)
) -> schemas.UnviewedDigests:
    return service.unviewed_count(db, now)


@router.get("/by-period", response_model=schemas.DigestOut)
def get_by_period(
    kind: schemas.DigestKindIn,
    date: date,
    db: Session = Depends(get_db),
    now: datetime = Depends(utc_now),
) -> schemas.DigestOut:
    """Live numbers: recomputed (and stored) when the period's data changed (owner 2026-12-10)."""
    return service.get_by_period(db, kind, date, now)


@router.get("/{digest_id}", response_model=schemas.DigestOut)
def get_digest(
    digest_id: int, db: Session = Depends(get_db), now: datetime = Depends(utc_now)
) -> schemas.DigestOut:
    """Live numbers: recomputed (and stored) when the period's data changed (owner 2026-12-10)."""
    return service.get(db, digest_id, now)


@router.patch("/{digest_id}", response_model=schemas.DigestOut)
def patch_digest(
    digest_id: int,
    body: schemas.DigestPatch,
    db: Session = Depends(get_db),
    now: datetime = Depends(utc_now),
) -> schemas.DigestOut:
    return service.update_review(db, digest_id, body, now)


@router.post("/{digest_id}/viewed", response_model=schemas.DigestOut)
def post_viewed(
    digest_id: int, db: Session = Depends(get_db), now: datetime = Depends(utc_now)
) -> schemas.DigestOut:
    """The digest was opened (any account view); idempotent, closed periods only."""
    return service.mark_viewed(db, digest_id, now)


@router.post("/{digest_id}/ai-summary", response_model=schemas.DigestOut)
def create_ai_summary(
    digest_id: int,
    body: schemas_ai.AiSummaryInput | None = None,
    db: Session = Depends(get_db),
    client: ModelClient | None = Depends(get_model_client),
    usage_log: UsageLog = Depends(get_usage_log),
    key_tracker: KeyStatusTracker = Depends(get_key_tracker),
    now: datetime = Depends(utc_now),
) -> schemas.DigestOut:
    """One AI call (the digest-summary model, M8-13); stores and returns the digest.

    Model: the one-off ``body.model``, else the default (Settings, else ANTHROPIC_MODEL_SUMMARY).
    Order: 404 → 422 unknown model → 503 ai_not_configured → AI call (502 ai_error leaves
    ai_summary unchanged). A one-off model gets no fallback to another model.
    """
    service.refresh_stored(db, digest_id, now)  # live numbers first (the summary reads them)
    summary_input = service.ai_summary_input(db, digest_id)
    db.rollback()  # no transaction stays open during the (slow) AI call
    requested = body.model if body is not None else None
    model = resolve("digest_summary", requested, get_settings(), get_ai_models)
    if client is None:
        logger.warning("AI digest summary %s: ANTHROPIC_API_KEY is not set", digest_id)
        raise ApiError(503, "ai_not_configured", "ANTHROPIC_API_KEY is not set")
    settings = one_off_settings(replace(extraction_settings(), primary_model=model), requested)
    try:
        outcome = summarise_digest(
            summary_input, client=client, settings=settings, usage_log=usage_log
        )
    except ExtractionFailed as exc:
        raise ai_call_error(exc, key_tracker) from None
    return service.store_ai_summary(db, digest_id, outcome.text)


@router.get("/{digest_id}/insights")
def get_insights(
    digest_id: int,
    account_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """Deterministic findings (owner 2026-12-07), computed from the current trades; no AI."""
    return insights_service.insights(db, digest_id, account_id)


@router.post("/{digest_id}/ai-review", response_model=schemas.DigestOut)
def create_ai_review(
    digest_id: int,
    body: schemas_ai.AiSummaryInput | None = None,
    db: Session = Depends(get_db),
    client: ModelClient | None = Depends(get_model_client),
    usage_log: UsageLog = Depends(get_usage_log),
    debug_dir: Path = Depends(get_ai_debug_dir),
    key_tracker: KeyStatusTracker = Depends(get_key_tracker),
    now: datetime = Depends(utc_now),
) -> schemas.DigestOut:
    """Structured AI review on all accounts (docs/api.md «Digest AI review»).

    Order: 404 → 409 no_trades → 422 unknown model → 503 ai_not_configured → AI call
    (502 ai_error only for a failed call: auth, timeout, ...; it leaves the stored review
    unchanged). A bad answer (shape or grounding) gets one more call; a second failure is
    stored as ``failed_schema`` / ``failed_grounding`` (200) and keeps an earlier ``ok``
    review's next focus. The stale mark stays when the digest was recomputed during the call.
    """
    service.refresh_stored(db, digest_id, now)  # stored numbers = the data the AI sees
    inp = review_service.review_input(db, digest_id)
    db.rollback()  # no transaction stays open during the (slow) AI call
    if not review_service.has_trades(inp.payload):
        raise ApiError(409, "no_trades", "The period has no trades to review", {"id": digest_id})
    requested = body.model if body is not None else None
    model = resolve("digest_summary", requested, get_settings(), get_ai_models)
    if client is None:
        logger.warning("AI digest review %s: ANTHROPIC_API_KEY is not set", digest_id)
        raise ApiError(503, "ai_not_configured", "ANTHROPIC_API_KEY is not set")
    settings = one_off_settings(replace(extraction_settings(), primary_model=model), requested)
    try:
        outcome = review_digest(
            inp.payload,
            inp.raw_keys,
            client=client,
            settings=settings,
            usage_log=usage_log,
            debug_dir=debug_dir,
        )
    except ExtractionFailed as exc:
        raise ai_call_error(exc, key_tracker) from None
    review = review_service.review_json(outcome, inp, now)
    return service.store_ai_review(db, digest_id, review, started_at=now)
