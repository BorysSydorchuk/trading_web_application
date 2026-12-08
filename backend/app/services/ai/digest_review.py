# ruff: noqa: RUF001, RUF003 - Ukrainian labels and typographic signs
"""Digest AI review (owner 2026-12-07; docs/api.md «Digest AI review»).

The backend's findings (`app.services.digest_insights`) go to the model with Ukrainian labels
only; the model picks, interprets and writes a structured answer (pydantic
``DigestReviewAnswer``). Soft limits (item counts, text lengths, claims without evidence) are
fixed in the backend (``digest_review_fixups``). Then a grounding check: every number must
occur in the input, every claim needs evidence ids from the input, the discipline count and
the focus verdict must equal the backend's, and no raw key may appear. A hard failure (shape,
nothing usable, grounding) gets ONE more call (owner 2026-12-08); a second failure is stored
as ``failed_schema`` / ``failed_grounding`` (never an HTTP error), and the raw output of every
failed attempt goes to ``logs/ai_debug/``.
"""

from __future__ import annotations

import json
import logging
import re
import time
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.domain.extraction import InvalidAnswer
from app.domain.money_text import has_money, redact_money_and_sizes
from app.services.ai.client import ModelClient, ModelReply
from app.services.ai.debug_dump import FailedAttempt, save_failed_attempt
from app.services.ai.digest_review_fixups import MAX_TEXT, fix_up
from app.services.ai.extraction import (
    CallSpec,
    ExtractionFailed,
    ExtractionSettings,
    call_model,
)
from app.services.ai.prompt import load_prompt
from app.services.ai.usage_log import UsageLog

logger = logging.getLogger(__name__)

PURPOSE = "digest_review"
PROMPT_FILE = "digest_review.md"
MAX_JOURNAL_CHARS = 1200
# Journal texts sent at most (a trend or MFE finding may cite many trades): bounded prompt size.
MAX_JOURNAL_TRADES = 20
TRUNCATED = " […]"
# A sign counts only at a word start, so ranges like 3-4 or 30.11–06.12 carry no sign.
# «#45» is a trade id, not a number. A following R or % marks a rounded result value.
_NUMBER = re.compile(r"(?<![\w.,#])([-+−]?)(\d+(?:[.,]\d+)?)(?:\s*([R%]))?")
# Values never quoted as numbers: trade ids, finding ids, and the trader's own journal words.
_NOT_NUMBERS = frozenset(
    {"id", "evidence_trade_ids", "measured_trade_ids", "mistakes", "lesson", "raw_text"}
)
type Json = dict[str, Any]


# --- answer ----------------------------------------------------------------------------------


ATTEMPTS = 2  # the first call + one more on a hard failure


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Claim(_Strict):
    claim: str = Field(min_length=1, max_length=MAX_TEXT)
    evidence_trade_ids: list[int] = Field(min_length=1, max_length=50)
    numbers: list[str] = Field(default_factory=list, max_length=8)


class DisciplineAnswer(_Strict):
    violations_count: int = Field(ge=0)
    r_cost: str | None = None
    top_violation: str | None = Field(default=None, max_length=MAX_TEXT)


class FocusReviewAnswer(_Strict):
    focus: str = Field(min_length=1, max_length=MAX_TEXT)
    measured_result: str = Field(min_length=1, max_length=MAX_TEXT)
    verdict: Literal["покращилось", "без змін", "гірше", "без угод", "не виміряно"]


class NextFocusAnswer(_Strict):
    finding_id: str = Field(min_length=1, max_length=10)
    rule: str = Field(min_length=1, max_length=MAX_TEXT)
    metric: str = Field(min_length=1, max_length=MAX_TEXT)


class DigestReviewAnswer(_Strict):
    headline: str = Field(min_length=1, max_length=MAX_TEXT)
    worked: list[Claim] = Field(max_length=3)
    cost_me: list[Claim] = Field(max_length=3)
    discipline: DisciplineAnswer
    emotions: list[Claim] = Field(max_length=2)
    last_focus_review: FocusReviewAnswer | None
    next_focus: NextFocusAnswer | None
    data_warnings: list[str] = Field(max_length=5)


def _obj(props: Json, required: Sequence[str] | None = None) -> Json:
    return {
        "type": "object",
        "properties": props,
        "required": list(required if required is not None else props),
        "additionalProperties": False,
    }


def _nullable(schema: Json) -> Json:
    return {"anyOf": [schema, {"type": "null"}]}


_STR = {"type": "string"}


def _text(limit: int = MAX_TEXT) -> Json:
    return {"type": "string", "description": f"Non-empty, at most {limit} characters."}


def _list(items: Json, limit: int, what: str = "") -> Json:
    return {"type": "array", "items": items, "description": f"At most {limit} items{what}."}


_CLAIM = _obj(
    {
        "claim": _text(),
        "evidence_trade_ids": {
            "type": "array",
            "items": {"type": "integer"},
            "description": "At least 1 and at most 50 trade ids, taken from the input findings.",
        },
        "numbers": _list(_STR, 8),
    }
)
REVIEW_SCHEMA: Json = _obj(
    {
        "headline": _text(),
        "worked": _list(_CLAIM, 3, ", most important first"),
        "cost_me": _list(_CLAIM, 3, ", most important first"),
        "discipline": _obj(
            {
                "violations_count": {"type": "integer"},
                "r_cost": _nullable(_STR),
                "top_violation": _nullable(_text()),
            }
        ),
        "emotions": _list(_CLAIM, 2),
        "last_focus_review": _nullable(
            _obj(
                {
                    "focus": _text(),
                    "measured_result": _text(),
                    "verdict": {
                        "type": "string",
                        "enum": ["покращилось", "без змін", "гірше", "без угод", "не виміряно"],
                    },
                }
            )
        ),
        "next_focus": _nullable(
            _obj(
                {
                    "finding_id": {
                        "type": "string",
                        "description": "The `id` of one focusable input finding (<= 10 chars).",
                    },
                    "rule": _text(),
                    "metric": _text(),
                }
            )
        ),
        "data_warnings": _list(_STR, 5),
    }
)


def _error_fields(exc: ValidationError) -> str:
    """`discipline.violations_count: int_parsing; ...`: field paths and error types only,
    never the values."""
    return "; ".join(
        f"{'.'.join(str(part) for part in err['loc']) or '(root)'}: {err['type']}"
        for err in exc.errors()
    )


@dataclass(frozen=True)
class ParsedAnswer:
    answer: DigestReviewAnswer
    fixups: list[str]


def parse_answer(answer: Mapping[str, Any], payload: Mapping[str, Any]) -> ParsedAnswer:
    """Soft-limit fix-ups, then the strict schema guard (InvalidAnswer naming the failing
    fields → one more call by `review_digest`)."""
    fixed, fixups = fix_up(answer, payload)
    try:
        return ParsedAnswer(DigestReviewAnswer.model_validate(fixed), fixups)
    except ValidationError as exc:
        raise InvalidAnswer(f"review does not match the schema: {_error_fields(exc)}") from None


# --- payload ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class JournalTexts:
    id: int
    symbol: str
    r: str | None
    pct: str | None
    mistakes: str | None
    lesson: str | None
    raw_text: str | None


def _clip(text: str) -> str:
    return text if len(text) <= MAX_JOURNAL_CHARS else text[:MAX_JOURNAL_CHARS].rstrip() + TRUNCATED


def _journal(t: JournalTexts) -> Json | None:
    texts = {
        name: _clip(redact_money_and_sizes(value.strip()))
        for name in ("mistakes", "lesson", "raw_text")
        if (value := getattr(t, name)) and value.strip()
    }
    if not texts:
        return None
    return {"id": t.id, "symbol": t.symbol, "r": t.r, "pct": t.pct, **texts}


_FINDING_FIELDS = (
    "id", "kind", "dimension_label", "key_label", "title", "trades", "r_n", "win_rate",
    "sum_r", "avg_r", "sum_pct", "rest_trades", "rest_sum_r", "small", "pooled", "scope_label",
    "streak", "evidence_trade_ids", "focusable",
)  # fmt: skip
# impact_r (the ranking weight, n × mean difference) is not sent: the model quoted it as «R
# of the other trades» (owner 2026-12-08); the rest is sent as a plain count and sum.


def build_payload(
    insights: Mapping[str, Any], rules: Sequence[str], journals: Iterable[JournalTexts]
) -> Json:
    """The model's whole input: no snapshot, no keys, no money."""
    texts = [j for j in (_journal(t) for t in journals) if j is not None]
    return {
        "period": {"kind": insights["kind"], "label": insights["period_label"]},
        "scope": insights["scope"]["label"],
        "totals": insights["totals"],
        "findings": [{k: f[k] for k in _FINDING_FIELDS} for f in insights["findings"]],
        "discipline": insights["discipline"],
        "execution": insights["execution"],
        "bias": insights["bias"],
        "trend": insights["trend"],
        "weeks": insights["weeks"],
        "previous_focus": insights["previous_focus"],
        "data_warnings": insights["data_warnings"],
        "rules": list(rules),
        "trades": texts,
    }


def _cited(payload: Mapping[str, Any]) -> Iterator[int]:
    """Citable trade ids by priority: ranked findings, violation types, last focus."""
    for f in payload["findings"]:
        yield from f["evidence_trade_ids"]
    for row in payload["discipline"]["by_type"]:
        yield from row["evidence_trade_ids"]
    focus = payload.get("previous_focus")
    if focus:
        yield from focus["measured_trade_ids"]


def evidence_ids(payload: Mapping[str, Any]) -> set[int]:
    return set(_cited(payload))


def journal_ids(payload: Mapping[str, Any], limit: int = MAX_JOURNAL_TRADES) -> list[int]:
    """The trades whose journal texts go to the model: the first ``limit`` citable ids in
    priority order (claims may still cite any id in ``evidence_ids``)."""
    return list(dict.fromkeys(_cited(payload)))[:limit]


# --- grounding -------------------------------------------------------------------------------


@dataclass(frozen=True)
class Written:
    """A number as the model wrote it: its sign ("" = none), value, and whether R or %
    follows it (a result value, which may be rounded)."""

    sign: str
    value: Decimal
    unit: bool = False


def _numbers(text: str) -> list[Written]:
    out = []
    for sign, digits, unit in _NUMBER.findall(text):
        try:
            value = Decimal(digits.replace(",", "."))
        except InvalidOperation:  # pragma: no cover - the pattern only matches numbers
            continue
        out.append(Written("-" if sign in ("-", "−") else sign, value, bool(unit)))
    return out


def _signed(w: Written) -> Decimal:
    return -w.value if w.sign == "-" else w.value


def allowed_numbers(payload: Any) -> set[Decimal]:
    """Every number the input states (signed), outside ids and journal texts."""
    out: set[Decimal] = set()

    def walk(value: Any) -> None:
        if isinstance(value, bool) or value is None:
            return
        if isinstance(value, int | float | Decimal):
            out.add(Decimal(str(value)))
        elif isinstance(value, str):
            out.update(_signed(w) for w in _numbers(value))
        elif isinstance(value, Mapping):
            for key, item in value.items():
                if key not in _NOT_NUMBERS:
                    walk(item)
        elif isinstance(value, list | tuple):
            for item in value:
                walk(item)

    walk(payload)
    return out


def _close(written: Decimal, source: Decimal, unit: bool) -> bool:
    """Rounding to the decimals written (1.5 for 1.54; 67% for 66.67, 2R for 1.80). A whole
    number without R or % (a count: «4 угоди») must equal a whole source exactly, so neither
    3 nor 3.50 passes for 4."""
    exponent = written.as_tuple().exponent
    decimals = -exponent if isinstance(exponent, int) and exponent < 0 else 0
    whole_source = source == source.to_integral_value()
    if decimals == 0 and (whole_source or not unit):
        return whole_source and written == source
    return abs(written - source) <= Decimal(5) / (Decimal(10) ** (decimals + 1))


def _grounded(w: Written, allowed: set[Decimal]) -> bool:
    """A written sign must match (a loss is never quoted as a gain); a number without a sign
    may quote either («втратив 5R» for -5.00)."""
    if w.sign:
        return any(_close(_signed(w), a, w.unit) for a in allowed)
    return any(_close(w.value, abs(a), w.unit) for a in allowed)


def _texts(answer: DigestReviewAnswer) -> list[str]:
    texts = [answer.headline, *answer.data_warnings]
    for claim in (*answer.worked, *answer.cost_me, *answer.emotions):
        texts.extend([claim.claim, *claim.numbers])
    d = answer.discipline
    texts.extend(t for t in (d.r_cost, d.top_violation) if t)
    if answer.last_focus_review:
        texts.extend([answer.last_focus_review.focus, answer.last_focus_review.measured_result])
    if answer.next_focus:
        texts.extend([answer.next_focus.rule, answer.next_focus.metric])
    return texts


# A trade number (owner 2026-12-08): «угода/угоди/угоді/угоду/угодою 14» or «(29)» right after
# a closing quote. Counted as an id only when it is an evidence trade id of the input.
_TRADE_WORD = re.compile(r"(?<!\w)(угод(?:а|и|і|у|ою)\s+)(\d+)(?![\d.,]\d)", re.IGNORECASE)
_QUOTED_ID = re.compile(r"([»\"”]\s*\()(\d+)(\))")


def mark_trade_ids(text: str, ids: set[int]) -> str:
    """``text`` with trade references written as «#14» (never read as numbers)."""

    def mark(m: re.Match[str]) -> str:
        return f"{m.group(1)}#{m.group(2)}" if int(m.group(2)) in ids else m.group(0)

    def mark_quoted(m: re.Match[str]) -> str:
        return f"{m.group(1)}#{m.group(2)}{m.group(3)}" if int(m.group(2)) in ids else m.group(0)

    return _QUOTED_ID.sub(mark_quoted, _TRADE_WORD.sub(mark, text))


def _number_problems(texts: Iterable[str], payload: Mapping[str, Any]) -> list[str]:
    allowed = allowed_numbers(payload)
    ids = evidence_ids(payload)
    marked = [mark_trade_ids(t, ids) for t in texts]
    bad = sorted(
        {f"{w.sign}{w.value}" for t in marked for w in _numbers(t) if not _grounded(w, allowed)}
    )
    return [f"число не з вхідних даних: {n}" for n in bad]


def _evidence_problems(answer: DigestReviewAnswer, payload: Mapping[str, Any]) -> list[str]:
    known = evidence_ids(payload)
    problems = []
    for claim in (*answer.worked, *answer.cost_me, *answer.emotions):
        unknown = sorted(set(claim.evidence_trade_ids) - known)
        if unknown:
            problems.append(f"угоди без підстави у вхідних даних: {unknown}")
    emotion_ids: set[int] = set()
    for f in payload["findings"]:
        if f["kind"] == "emotion" and not f["small"]:
            emotion_ids.update(f["evidence_trade_ids"])
    for claim in answer.emotions:
        if not set(claim.evidence_trade_ids) <= emotion_ids:
            problems.append("емоційний патерн без знахідки з n ≥ 5")
    return problems


def _discipline_problems(answer: DisciplineAnswer, discipline: Mapping[str, Any]) -> list[str]:
    """The discipline strip shows these fields as backend values: they must be exactly them."""
    problems = []
    if answer.violations_count != discipline["violations_count"]:
        problems.append("кількість порушень не збігається з розрахунком")
    if answer.r_cost is not None:
        cost = Decimal(discipline["violated_sum_r"])
        # the first number is the cost (a note like «(3 угоди)» may follow); a loss needs
        # its minus, a gain may be written without «+» (num() gives "3.69")
        first = next(iter(_numbers(answer.r_cost)), None)
        if first is None or not _grounded(first, {cost}) or (cost < 0 and first.sign != "-"):
            problems.append("ціна порушень не збігається з розрахунком")
    if answer.top_violation is not None:
        top = discipline.get("top_violation")
        if top is None or top["label"] not in answer.top_violation:
            problems.append("головне порушення не збігається з розрахунком")
    return problems


def _backend_problems(answer: DigestReviewAnswer, payload: Mapping[str, Any]) -> list[str]:
    problems = _discipline_problems(answer.discipline, payload["discipline"])
    focus = payload.get("previous_focus")
    review = answer.last_focus_review
    if focus is None and review is not None:
        problems.append("оцінка фокусу без попереднього фокусу")
    if focus is not None and (review is None or review.verdict != focus["verdict"]):
        problems.append("оцінка попереднього фокусу не збігається з розрахунком")
    if answer.next_focus is not None:
        focusable = {f["id"] for f in payload["findings"] if f["focusable"]}
        if answer.next_focus.finding_id not in focusable:
            problems.append("наступний фокус не спирається на знахідку")
    return problems


def _raw_key_problems(texts: Iterable[str], raw_keys: Iterable[str]) -> list[str]:
    joined = "\n".join(texts)
    found = sorted(k for k in set(raw_keys) if re.search(rf"(?<!\w){re.escape(k)}(?!\w)", joined))
    return [f"сирий ключ у тексті: {k}" for k in found]


def grounding_problems(
    answer: DigestReviewAnswer, payload: Mapping[str, Any], raw_keys: Iterable[str]
) -> list[str]:
    texts = _texts(answer)
    money = ["сума в грошах у тексті"] if any(has_money(t) for t in texts) else []
    return [
        *_number_problems(texts, payload),
        *money,
        *_evidence_problems(answer, payload),
        *_backend_problems(answer, payload),
        *_raw_key_problems(texts, raw_keys),
    ]


def _strings(value: Any) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list | tuple):
        for item in value:
            yield from _strings(item)


def raw_keys_in(payload: Any, raw_keys: Iterable[str]) -> list[str]:
    """Raw keys among the input's text values (field names are structure, not text)."""
    return _raw_key_problems(list(_strings(payload)), raw_keys)


# --- call ------------------------------------------------------------------------------------


Status = Literal["ok", "failed_grounding", "failed_schema"]


@dataclass(frozen=True)
class ReviewOutcome:
    status: Status
    answer: DigestReviewAnswer | None  # None after a schema failure
    problems: list[str]
    fixups: list[str]
    model: str | None


def _utc_now() -> datetime:
    return datetime.now(UTC)


@dataclass
class _Attempts:
    """The hard-failure loop of one review: keeps the raw text of each reply."""

    raw_keys: list[str]
    debug_dir: Path | None
    now: Callable[[], datetime]
    last_reply: ModelReply | None = None

    def keep(self, reply: ModelReply) -> None:
        self.last_reply = reply

    def failed(self, attempt: int, kind: str, problems: Sequence[str]) -> None:
        if self.debug_dir is None:
            return
        reply = self.last_reply
        save_failed_attempt(
            self.debug_dir,
            FailedAttempt(
                at=self.now(),
                purpose=PURPOSE,
                attempt=attempt,
                model=reply.model if reply is not None else None,
                kind=kind,
                problems=problems,
                raw_output=reply.text if reply is not None else None,
            ),
        )


def review_digest(
    payload: Mapping[str, Any],
    raw_keys: Iterable[str],
    *,
    client: ModelClient,
    settings: ExtractionSettings,
    usage_log: UsageLog,
    debug_dir: Path | None = None,
    clock: Callable[[], float] = time.monotonic,
    now: Callable[[], datetime] = _utc_now,
) -> ReviewOutcome:
    """Up to ATTEMPTS calls: one more only on a hard failure (shape / nothing usable /
    grounding). Each attempt is one billed usage line. Raises ExtractionFailed for call
    errors (auth, timeout, ...) and PromptError; a bad answer never raises."""
    run = _Attempts(list(raw_keys), debug_dir, now)
    spec = CallSpec(
        system=load_prompt(PROMPT_FILE).strip() + "\n",
        schema=REVIEW_SCHEMA,
        text=json.dumps(payload, ensure_ascii=False, indent=1),
        convert=lambda answer: parse_answer(answer, payload),
        purpose=PURPOSE,
        observe=run.keep,
    )

    def one(attempt: int) -> ReviewOutcome:
        run.last_reply = None
        try:
            call = call_model(
                spec, client=client, settings=settings, usage_log=usage_log, clock=clock, now=now
            )
        except ExtractionFailed as exc:
            if exc.kind != "invalid_output":
                raise
            # the log already has the full message; the UI gets only the failing fields
            detail = exc.message.rsplit("schema: ", 1)[-1]
            problems = [f"відповідь ШІ не відповідає формату ({detail})"]
            run.failed(attempt, "schema", problems)
            return ReviewOutcome("failed_schema", None, problems, [], None)
        parsed: ParsedAnswer = call.output
        if parsed.fixups:
            logger.warning("AI digest review fixed up: %s", "; ".join(parsed.fixups))
        problems = grounding_problems(parsed.answer, payload, run.raw_keys)
        status: Status = "failed_grounding" if problems else "ok"
        if problems:
            logger.warning("AI digest review failed the grounding check: %s", "; ".join(problems))
            run.failed(attempt, "grounding", problems)
        return ReviewOutcome(status, parsed.answer, problems, parsed.fixups, call.reply.model)

    outcome = one(1)
    for attempt in range(2, ATTEMPTS + 1):
        if outcome.status == "ok":
            break
        logger.warning("AI digest review: %s, one more call", outcome.status)
        outcome = one(attempt)
    return outcome
