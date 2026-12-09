"""Soft limits of the digest AI review, fixed in the backend (owner 2026-12-08).

Structured outputs guarantee the answer's shape, but not lengths or item counts (the API
cannot enforce minLength / maxLength / maxItems). Instead of rejecting a whole review for
such a slip, the raw answer is repaired before the strict pydantic check:

- a list with too many items keeps the highest-ranked ones (claims: by the rank of the
  backend finding their evidence belongs to; other lists: the first ones), in the model's
  order;
- an overlong text is trimmed at the last sentence end within the limit (else at a word,
  with «…»);
- a claim without evidence ids or without text is dropped.

Every fix is returned as a line for the log and the stored review. Hard failures stay hard:
a wrong shape fails the pydantic check; no headline, or no claim left in both ``worked`` and
``cost_me``, raises ``InvalidAnswer``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

from app.domain.extraction import InvalidAnswer
from app.services.ai.trade_refs import cited_trade_ids, evidence_ids

MAX_TEXT = 400
MAX_CLAIMS = {"worked": 3, "cost_me": 3, "emotions": 2}
MAX_WARNINGS = 5
MAX_EVIDENCE = 50
MAX_NUMBERS = 8
ELLIPSIS = "…"
_SENTENCE_END = re.compile(r"[.!?…](?=\s|$)")
type Json = dict[str, Any]


def trim_text(text: str, limit: int = MAX_TEXT) -> str:
    """``text`` cut to ``limit`` characters at the last sentence end, else at a word."""
    if len(text) <= limit:
        return text
    ends = [m.end() for m in _SENTENCE_END.finditer(text[: limit + 1]) if m.end() <= limit]
    if ends and ends[-1] >= limit // 3:
        return text[: ends[-1]].rstrip()
    head = text[: limit - len(ELLIPSIS)]
    space = head.rfind(" ")
    return (head[:space] if space > 0 else head).rstrip() + ELLIPSIS


def _finding_rank(payload: Mapping[str, Any]) -> dict[int, int]:
    """Trade id → index of the best-ranked finding citing it (findings come ranked)."""
    rank: dict[int, int] = {}
    for index, finding in enumerate(payload.get("findings", [])):
        for trade_id in finding.get("evidence_trade_ids", []):
            rank.setdefault(trade_id, index)
    return rank


def _claim_rank(claim: Mapping[str, Any], rank: Mapping[int, int], worst: int) -> int:
    ids = claim.get("evidence_trade_ids")
    if not isinstance(ids, list):
        return worst
    return min((rank.get(i, worst) for i in ids if isinstance(i, int)), default=worst)


def _keep_best(items: list[Any], limit: int, key: Any) -> list[Any]:
    """The ``limit`` best items by ``key`` (stable), in their original order."""
    best = sorted(range(len(items)), key=lambda i: (key(items[i]), i))[:limit]
    return [items[i] for i in sorted(best)]


def _trimmed(obj: Json, field: str, where: str, fixups: list[str]) -> Json:
    value = obj.get(field)
    if isinstance(value, str) and len(value) > MAX_TEXT:
        fixups.append(f"{where}.{field}: trimmed {len(value)} → {MAX_TEXT} chars")
        return {**obj, field: trim_text(value)}
    return obj


def _fix_claim(claim: Json, where: str, fixups: list[str]) -> Json:
    claim = _trimmed(claim, "claim", where, fixups)
    for field, limit in (("evidence_trade_ids", MAX_EVIDENCE), ("numbers", MAX_NUMBERS)):
        value = claim.get(field)
        if isinstance(value, list) and len(value) > limit:
            fixups.append(f"{where}.{field}: cut {len(value)} → {limit} items")
            claim = {**claim, field: value[:limit]}
    return claim


def _usable(claim: Any) -> bool:
    if not isinstance(claim, Mapping):
        return True  # a wrong shape is left for the strict check (hard failure)
    text = claim.get("claim")
    ids = claim.get("evidence_trade_ids")
    return not (isinstance(text, str) and not text.strip()) and not (
        isinstance(ids, list) and not ids
    )


def _outside_evidence(claim: Any, ids: set[int]) -> list[int]:
    """Trades the claim text cites that are not in its own evidence (owner 2026-12-09)."""
    if not isinstance(claim, Mapping):
        return []
    text, own = claim.get("claim"), claim.get("evidence_trade_ids")
    if not isinstance(text, str) or not isinstance(own, list):
        return []
    return sorted(cited_trade_ids(text, ids) - set(own))


def _fix_claims(
    answer: Json, name: str, payload: Mapping[str, Any], fixups: list[str]
) -> list[Any] | None:
    items = answer.get(name)
    if not isinstance(items, list):
        return None
    ids = evidence_ids(payload)
    kept = []
    for index, claim in enumerate(items):
        if not _usable(claim):
            fixups.append(f"{name}[{index}]: dropped (no evidence ids or no text)")
            continue
        fixed = _fix_claim(claim, f"{name}[{index}]", fixups) if isinstance(claim, dict) else claim
        outside = _outside_evidence(fixed, ids)  # after the evidence list was cut to its max
        if outside:
            cites = ", ".join(f"#{n}" for n in outside)
            fixups.append(
                f"{name}[{index}]: dropped (cites {cites} outside its evidence_trade_ids)"
            )
            continue
        kept.append(fixed)
    limit = MAX_CLAIMS[name]
    if len(kept) > limit:
        rank = _finding_rank(payload)
        worst = len(payload.get("findings", []))
        fixups.append(f"{name}: cut {len(kept)} → {limit} items (highest-ranked kept)")
        kept = _keep_best(
            kept, limit, lambda c: _claim_rank(c, rank, worst) if isinstance(c, Mapping) else worst
        )
    return kept


def _fix_block(answer: Json, name: str, fields: Sequence[str], fixups: list[str]) -> None:
    block = answer.get(name)
    if isinstance(block, dict):
        for field in fields:
            block = _trimmed(block, field, name, fixups)
        answer[name] = block


def fix_up(raw: Mapping[str, Any], payload: Mapping[str, Any]) -> tuple[Json, list[str]]:
    """The repaired answer (a new dict) and the list of fixes. Raises InvalidAnswer when
    nothing usable is left (no headline, or no claim in both ``worked`` and ``cost_me``)."""
    fixups: list[str] = []
    answer: Json = _trimmed(dict(raw), "headline", "answer", fixups)
    for name in MAX_CLAIMS:
        claims = _fix_claims(answer, name, payload, fixups)
        if claims is not None:
            answer[name] = claims
    _fix_block(answer, "discipline", ("top_violation",), fixups)
    _fix_block(answer, "last_focus_review", ("focus", "measured_result"), fixups)
    _fix_block(answer, "next_focus", ("rule", "metric"), fixups)
    focus = answer.get("next_focus")
    if isinstance(focus, dict) and any(
        isinstance(focus.get(f), str) and not focus[f].strip() for f in ("rule", "metric")
    ):
        fixups.append("next_focus: dropped (empty rule or metric)")
        answer["next_focus"] = None
    warnings = answer.get("data_warnings")
    if isinstance(warnings, list) and len(warnings) > MAX_WARNINGS:
        fixups.append(f"data_warnings: cut {len(warnings)} → {MAX_WARNINGS} items")
        answer["data_warnings"] = warnings[:MAX_WARNINGS]
    headline = answer.get("headline")
    if not isinstance(headline, str) or not headline.strip():
        raise InvalidAnswer("nothing usable: headline is missing")
    worked, cost_me = answer.get("worked"), answer.get("cost_me")
    if isinstance(worked, list) and isinstance(cost_me, list) and not worked and not cost_me:
        raise InvalidAnswer("nothing usable: no claim left in worked or cost_me")
    return answer, fixups
