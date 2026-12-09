"""Trade references in the digest AI review (owner 2026-12-08 / 2026-12-09).

The citable trades of a review input, and the trades a text cites: «#14» always; «угода 14»
(угода/угоди/угоді/угоду/угодою) and «…» (29) only when the number is a citable trade.
"""
# ruff: noqa: RUF001 - Ukrainian words and typographic quotes

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import Any

_TRADE_WORD = re.compile(r"(?<!\w)(угод(?:а|и|і|у|ою)\s+)(\d+)(?![\d.,]\d)", re.IGNORECASE)
_QUOTED_ID = re.compile(r"([»\"”]\s*\()(\d+)(\))")
_HASH_ID = re.compile(r"(?<![\w#])#(\d+)")


def cited(payload: Mapping[str, Any]) -> Iterator[int]:
    """Citable trade ids by priority: ranked findings, violation types, execution, last focus."""
    for f in payload.get("findings", ()):
        yield from f["evidence_trade_ids"]
    for row in (payload.get("discipline") or {}).get("by_type", ()):
        yield from row["evidence_trade_ids"]
    execution = payload.get("execution") or {}
    yield from execution.get("mfe_trade_ids", ())
    for side in ("losers_full_sl", "losers_early"):
        yield from (execution.get(side) or {}).get("evidence_trade_ids", ())
    focus = payload.get("previous_focus")
    if focus:
        yield from focus["measured_trade_ids"]


def evidence_ids(payload: Mapping[str, Any]) -> set[int]:
    return set(cited(payload))


def mark_trade_ids(text: str, ids: set[int]) -> str:
    """``text`` with trade references written as «#14» (never read as numbers)."""

    def mark(m: re.Match[str]) -> str:
        return f"{m.group(1)}#{m.group(2)}" if int(m.group(2)) in ids else m.group(0)

    def mark_quoted(m: re.Match[str]) -> str:
        return f"{m.group(1)}#{m.group(2)}{m.group(3)}" if int(m.group(2)) in ids else m.group(0)

    return _QUOTED_ID.sub(mark_quoted, _TRADE_WORD.sub(mark, text))


def cited_trade_ids(text: str, ids: set[int]) -> set[int]:
    """The trades ``text`` cites: every «#N», plus «угода N» / «…» (N) when N is in ``ids``."""
    found = {int(n) for n in _HASH_ID.findall(mark_trade_ids(text, ids))}
    return {n for n in found if n in ids or f"#{n}" in text}
