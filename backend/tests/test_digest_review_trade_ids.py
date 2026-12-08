"""Trade numbers in the AI review are ids, not numbers (owner 2026-12-08, live call 2/6).

Fixtures: the model input of digest 10 (week 30.11–06.12) at the time of call 2/6 (journal
words removed: grounding never reads them) and both raw answers, which failed grounding only
on trade numbers written as «Угода 14» / «(29)».
"""
# ruff: noqa: RUF001, RUF002 - Ukrainian sample texts

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.services.ai.digest_review import DigestReviewAnswer, grounding_problems

FIXTURES = Path(__file__).parent / "fixtures" / "digest_review_2026_12_08"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def _problems(answer: dict[str, Any]) -> list[str]:
    return grounding_problems(
        DigestReviewAnswer.model_validate(answer), _load("payload.json"), _load("raw_keys.json")
    )


def test_saved_answer_of_call_2_attempt_2_passes() -> None:
    assert _problems(_load("attempt2.json")) == []


def test_attempt_1_fails_only_on_a_number_in_brackets_after_plain_text() -> None:
    """«вперто заходив проти корекції (31)»: brackets count as a trade only after a quote."""
    assert _problems(_load("attempt1.json")) == ["число не з вхідних даних: 31"]


def test_a_planted_invented_number_still_fails() -> None:
    answer = _load("attempt2.json")
    answer["headline"] += " Ще +9.99R за тиждень."
    assert _problems(answer) == ["число не з вхідних даних: +9.99"]


@pytest.mark.parametrize(
    ("text", "bad"),
    [
        ("Угода 777: вхід без моделі.", "777"),  # not an evidence trade
        ("Вхід був на 43 пункти пізніше.", "43"),  # an evidence id, but not written as a trade
        ("Сума (29) за тиждень.", "29"),  # brackets without a quote before them
    ],
)
def test_numbers_that_are_not_trade_references_still_fail(text: str, bad: str) -> None:
    answer = _load("attempt2.json")
    answer["headline"] = text
    assert f"число не з вхідних даних: {bad}" in _problems(answer)


@pytest.mark.parametrize(
    "text",
    ["Угода #14: еталон.", "В угоді 43 дві позиції.", "Угоди 49 і #31.", "«РОІ невалідна» (29)."],
)
def test_trade_references_pass(text: str) -> None:
    answer = _load("attempt2.json")
    answer["headline"] = text
    assert _problems(answer) == []
