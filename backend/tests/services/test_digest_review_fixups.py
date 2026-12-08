"""Soft limits of the digest AI review fixed in the backend (owner 2026-12-08)."""

from __future__ import annotations

from typing import Any

import pytest

from app.domain.extraction import InvalidAnswer
from app.services.ai.digest_review_fixups import ELLIPSIS, MAX_TEXT, fix_up, trim_text

PAYLOAD: dict[str, Any] = {
    "findings": [
        {"id": "f1", "evidence_trade_ids": [10, 11]},
        {"id": "f2", "evidence_trade_ids": [20]},
        {"id": "f3", "evidence_trade_ids": [30]},
    ]
}


def claim(ids: list[int], text: str = "Текст.") -> dict[str, Any]:
    return {"claim": text, "evidence_trade_ids": ids, "numbers": []}


def answer(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "headline": "Тиждень.",
        "worked": [claim([10])],
        "cost_me": [],
        "discipline": {"violations_count": 0, "r_cost": None, "top_violation": None},
        "emotions": [],
        "last_focus_review": None,
        "next_focus": None,
        "data_warnings": [],
    }
    return {**base, **over}


def test_trim_keeps_whole_sentences() -> None:
    text = "Перше речення. " * 40
    out = trim_text(text)
    assert len(out) <= MAX_TEXT
    assert out.endswith("речення.")


def test_trim_without_sentence_end_cuts_at_a_word() -> None:
    out = trim_text("слово " * 100)
    assert len(out) <= MAX_TEXT
    assert out.endswith(ELLIPSIS)
    assert not out.endswith(" " + ELLIPSIS)


def test_short_text_is_untouched() -> None:
    assert trim_text("Коротко.") == "Коротко."


def test_extra_claims_keep_the_highest_ranked_in_model_order() -> None:
    raw = answer(worked=[claim([30]), claim([20]), claim([99]), claim([10])])
    fixed, fixups = fix_up(raw, PAYLOAD)
    assert [c["evidence_trade_ids"] for c in fixed["worked"]] == [[30], [20], [10]]
    assert any("worked: cut 4 → 3" in f for f in fixups)


def test_claims_without_evidence_or_text_are_dropped() -> None:
    raw = answer(worked=[claim([]), claim([10], text="  "), claim([20])])
    fixed, fixups = fix_up(raw, PAYLOAD)
    assert fixed["worked"] == [claim([20])]
    assert len([f for f in fixups if "dropped" in f]) == 2


def test_the_raw_answer_is_not_changed() -> None:
    raw = answer(worked=[claim([10])] * 5)
    fix_up(raw, PAYLOAD)
    assert len(raw["worked"]) == 5


@pytest.mark.parametrize(
    "over",
    [
        {"headline": ""},
        {"worked": [claim([])], "cost_me": []},
    ],
)
def test_nothing_usable_is_a_hard_failure(over: dict[str, Any]) -> None:
    with pytest.raises(InvalidAnswer, match="nothing usable"):
        fix_up(answer(**over), PAYLOAD)


def test_long_texts_in_blocks_and_extra_warnings_are_fixed() -> None:
    raw = answer(
        next_focus={"finding_id": "f1", "rule": "Правило. " * 60, "metric": "м"},
        data_warnings=["a", "b", "c", "d", "e", "f"],
    )
    fixed, fixups = fix_up(raw, PAYLOAD)
    assert len(fixed["next_focus"]["rule"]) <= MAX_TEXT
    assert fixed["data_warnings"] == ["a", "b", "c", "d", "e"]
    assert len(fixups) == 2


def test_a_next_focus_with_an_empty_metric_becomes_null() -> None:
    raw = answer(next_focus={"finding_id": "f1", "rule": "Правило", "metric": " "})
    fixed, fixups = fix_up(raw, PAYLOAD)
    assert fixed["next_focus"] is None
    assert fixups == ["next_focus: dropped (empty rule or metric)"]
