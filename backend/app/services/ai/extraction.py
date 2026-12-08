"""Trade description → journal fields (POST /api/trades/{id}/extract, PRD 6.5).

One call on ANTHROPIC_MODEL_EXTRACTION; on overload / 5xx / timeout / connection error
(no SDK retries) one attempt on ANTHROPIC_MODEL_FALLBACK, all within the
30 s target. Never a fallback on refusal (a prompt bug). Every attempt is one line in
logs/ai_usage.jsonl. The answer then goes through the guards in app.domain.extraction.
Nothing is saved here.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from app.config import AnthropicEffort
from app.config_files.journal_fields import JournalFieldsConfig
from app.domain.extraction import (
    Dropped,
    InvalidAnswer,
    NumberWords,
    answer_entries,
    apply_guards,
    build_extraction_schema,
    extraction_missing,
)
from app.domain.journal import RequirementScope
from app.services.ai.client import (
    AiCallError,
    AiErrorKind,
    ModelClient,
    ModelReply,
    ModelRequest,
    TokenUsage,
)
from app.services.ai.prompt import extract_trade_system_prompt
from app.services.ai.usage_log import UsageLog, UsageRecord, cost_for, utc_ts

logger = logging.getLogger(__name__)

PURPOSE = "extract"
MAX_TOKENS = 4000
# Time budget (PRD 6.5: under 30 s), from live measurements (DECISIONS 2026-11-04 latency):
# a call takes 2-3 s once the API has compiled the schema, ~24-26 s the first time it sees
# the schema (after a YAML change). Primary: one try (no SDK retries), wall-clock bound
# PRIMARY_TIMEOUT_S, long enough for the first call. The fallback gets
# min(FALLBACK_TIMEOUT_MAX_S, what is left of the budget) and is skipped when less than
# MIN_FALLBACK_S remain, so in practice it runs only after a fast failure (529, 5xx,
# connection refused), never after a primary timeout.
TOTAL_BUDGET_S = 30.0
PRIMARY_TIMEOUT_S = 28.0
PRIMARY_MAX_RETRIES = 0
FALLBACK_TIMEOUT_MAX_S = 25.0
FALLBACK_MAX_RETRIES = 0
MIN_FALLBACK_S = 5.0


@dataclass(frozen=True)
class UsageSummary:
    model: str
    fallback_used: bool
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal | None
    duration_ms: int


@dataclass(frozen=True)
class ExtractionOutcome:
    fields: dict[str, Any]
    ai_filled_fields: list[str]
    missing_required: list[str]
    dropped: list[Dropped]
    usage: UsageSummary


class ExtractionFailed(Exception):  # noqa: N818 - reads as "raise ExtractionFailed"
    def __init__(self, kind: AiErrorKind, message: str) -> None:
        super().__init__(message)
        self.kind: AiErrorKind = kind
        self.message = message


@dataclass(frozen=True)
class ExtractionSettings:
    primary_model: str
    fallback_model: str | None  # None: no fallback attempt (the warm-up)
    effort: AnthropicEffort


def parse_reply(reply: ModelReply) -> dict[str, Any]:
    """The JSON object of a reply. Raises AiCallError refusal / invalid_output."""
    if reply.stop_reason == "refusal":
        raise AiCallError("refusal", "model refused to answer")
    if reply.stop_reason == "max_tokens":
        raise AiCallError("invalid_output", "output cut off at max_tokens")
    if reply.text is None:
        raise AiCallError("invalid_output", "no text block in the reply")
    try:
        data = json.loads(reply.text)
    except ValueError:
        raise AiCallError("invalid_output", "reply is not valid JSON") from None
    if not isinstance(data, dict):
        raise AiCallError("invalid_output", "reply is not a JSON object")
    return data


@dataclass
class _Run:
    """Attempts of one extraction; writes one usage line per attempt."""

    client: ModelClient
    log: UsageLog
    convert: Callable[[dict[str, Any]], Any]  # parsed answer -> guard input (InvalidAnswer)
    trade_id: int | None  # None for calls without a trade (warm-up)
    purpose: str
    system: str
    schema: dict[str, Any]
    text: str
    effort: AnthropicEffort
    clock: Callable[[], float]
    now: Callable[[], datetime]
    observe: Callable[[ModelReply], None] | None = None  # sees every reply (raw output)
    usage: TokenUsage = field(default_factory=TokenUsage)
    costs: list[Decimal | None] = field(default_factory=list)

    @property
    def subject(self) -> str:
        """`trade 10` or the purpose (`warmup`), for log lines."""
        return self.purpose if self.trade_id is None else f"trade {self.trade_id}"

    def attempt(
        self, model: str, timeout_s: float, retries: int, *, fallback: bool
    ) -> tuple[ModelReply, Any]:
        request = ModelRequest(
            model, self.system, self.text, self.schema, self.effort, MAX_TOKENS, timeout_s, retries
        )
        started = self.clock()
        reply: ModelReply | None = None
        try:
            reply = self.client.create(request)
            if self.observe is not None:
                self.observe(reply)
            output = _converted(self.convert, parse_reply(reply))
        except AiCallError as exc:
            self._record(model, reply, started, fallback, exc.kind)
            raise
        self._record(model, reply, started, fallback, None)
        return reply, output

    def _record(
        self,
        requested: str,
        reply: ModelReply | None,
        started: float,
        fallback: bool,
        error: AiErrorKind | None,
    ) -> None:
        usage = reply.usage if reply is not None else TokenUsage()
        answered = reply.model if reply is not None else None
        cost = cost_for(answered, usage)
        self.usage = self.usage + usage
        self.costs.append(cost)
        self.log.append(
            UsageRecord(
                ts=utc_ts(self.now()),
                purpose=self.purpose,
                trade_id=self.trade_id,
                requested_model=requested,
                model=answered,
                fallback_used=fallback,
                input_tokens=usage.input_tokens,
                output_tokens=usage.output_tokens,
                cache_creation_input_tokens=usage.cache_creation_input_tokens,
                cache_read_input_tokens=usage.cache_read_input_tokens,
                cost_usd=None if cost is None else str(cost),
                ok=error is None,
                error_kind=error,
                duration_ms=round((self.clock() - started) * 1000),
            )
        )

    def total_cost(self) -> Decimal | None:
        if any(c is None for c in self.costs):
            return None
        return sum((c for c in self.costs if c is not None), Decimal("0.0000"))


def _converted(convert: Callable[[dict[str, Any]], Any], answer: dict[str, Any]) -> Any:
    try:
        return convert(answer)
    except InvalidAnswer as exc:
        raise AiCallError("invalid_output", f"reply does not match the schema: {exc}") from None


def _failed(subject: str, exc: AiCallError) -> ExtractionFailed:
    if exc.kind == "refusal":
        logger.error("AI extraction refused for %s: prompt bug, check the prompt", subject)
    else:
        logger.error("AI extraction failed for %s: %s (%s)", subject, exc.kind, exc.message)
    return ExtractionFailed(exc.kind, exc.message)


def _call_with_fallback(
    run: _Run, settings: ExtractionSettings, started: float
) -> tuple[ModelReply, Any, bool]:
    try:
        reply, output = run.attempt(
            settings.primary_model, PRIMARY_TIMEOUT_S, PRIMARY_MAX_RETRIES, fallback=False
        )
        return reply, output, False
    except AiCallError as exc:
        remaining = TOTAL_BUDGET_S - (run.clock() - started)
        fallback_model = settings.fallback_model
        if fallback_model is None or not exc.fallback_ok or remaining < MIN_FALLBACK_S:
            raise _failed(run.subject, exc) from exc
        logger.warning(
            "AI extraction %s: %s on %s (%s), falling back to %s",
            run.subject,
            exc.kind,
            settings.primary_model,
            exc.message,
            fallback_model,
        )
    try:
        timeout = min(remaining, FALLBACK_TIMEOUT_MAX_S)
        reply, output = run.attempt(fallback_model, timeout, FALLBACK_MAX_RETRIES, fallback=True)
    except AiCallError as exc:
        raise _failed(run.subject, exc) from exc
    return reply, output, True


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True)
class ModelCall:
    """What one extraction call (primary + optional fallback attempt) returned."""

    output: Any  # `convert` of the parsed answer
    reply: ModelReply
    fallback_used: bool
    usage: TokenUsage  # summed over the attempts
    cost_usd: Decimal | None  # None if any attempt is unpriced
    started: float  # clock() at the start


@dataclass(frozen=True)
class CallSpec:
    """One structured-output call: prompt, schema, input text and how to read the answer."""

    system: str
    schema: dict[str, Any]
    text: str
    convert: Callable[[dict[str, Any]], Any]
    purpose: str
    trade_id: int | None = None
    observe: Callable[[ModelReply], None] | None = None  # e.g. keep the raw text for diagnosis


def call_model(
    spec: CallSpec,
    *,
    client: ModelClient,
    settings: ExtractionSettings,
    usage_log: UsageLog,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _utc_now,
) -> ModelCall:
    """Primary attempt, fallback per the budget rules, one usage line per attempt (shared by
    the trade and the bias extraction). Raises ExtractionFailed."""
    run = _Run(
        client=client,
        log=usage_log,
        convert=spec.convert,
        trade_id=spec.trade_id,
        purpose=spec.purpose,
        system=spec.system,
        schema=spec.schema,
        text=spec.text,
        effort=settings.effort,
        clock=clock,
        now=now,
        observe=spec.observe,
    )
    started = clock()
    reply, output, fallback_used = _call_with_fallback(run, settings, started)
    return ModelCall(output, reply, fallback_used, run.usage, run.total_cost(), started)


def usage_summary(call: ModelCall, clock: Callable[[], float]) -> UsageSummary:
    return UsageSummary(
        model=call.reply.model,
        fallback_used=call.fallback_used,
        input_tokens=call.usage.input_tokens,
        output_tokens=call.usage.output_tokens,
        cost_usd=call.cost_usd,
        duration_ms=round((clock() - call.started) * 1000),
    )


def extract_trade_fields(
    text: str,
    *,
    trade_id: int | None,
    config: JournalFieldsConfig,
    number_words: NumberWords,
    client: ModelClient,
    settings: ExtractionSettings,
    usage_log: UsageLog,
    purpose: str = PURPOSE,
    scope: RequirementScope | None = None,
    current: Mapping[str, Any] | None = None,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _utc_now,
) -> ExtractionOutcome:
    """Run the extraction. Raises ExtractionFailed (kind per docs/api.md).

    `purpose` / `trade_id` go into the usage log (`warmup` with no trade for the worker's
    warm-up call). `scope` = the trade's required-since rule for `missing_required` (None:
    every required field counts). `current` = the trade's stored journal values (show_if
    parents, M8-04..08). Raises PromptError when the prompt file is missing.
    """
    call = call_model(
        CallSpec(
            system=extract_trade_system_prompt(config),
            schema=build_extraction_schema(config),
            text=text,
            convert=lambda answer: answer_entries(config, answer),
            purpose=purpose,
            trade_id=trade_id,
        ),
        client=client,
        settings=settings,
        usage_log=usage_log,
        clock=clock,
        now=now,
    )
    guarded = apply_guards(config, call.output, text, number_words, current=current)
    if guarded.dropped:
        subject = purpose if trade_id is None else f"trade {trade_id}"
        logger.info(
            "AI extraction %s: dropped %s",
            subject,
            ", ".join(f"{d.key}:{d.reason}" for d in guarded.dropped),
        )
    return ExtractionOutcome(
        fields=guarded.fields,
        ai_filled_fields=guarded.ai_filled_fields,
        missing_required=extraction_missing(config, guarded.fields, scope),
        dropped=guarded.dropped,
        usage=usage_summary(call, clock),
    )
