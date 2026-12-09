"""Every trade an item cites must be in that item's own evidence (owner 2026-12-09, call 3/6:
the emotions item cited #22, which only other items had as evidence). Such an item is dropped
as a fix-up, not the whole review.

Fixtures: the model input of digest 10 at call 3/6 (journal words removed) and its answer.
"""
# ruff: noqa: RUF001 - Ukrainian sample texts

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app.domain.extraction import InvalidAnswer
from app.services.ai.digest_review import grounding_problems, parse_answer
from app.services.ai.trade_refs import cited_trade_ids, evidence_ids

FIXTURES = Path(__file__).parent / "fixtures" / "digest_review_2026_12_09"


def _load(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def test_call_3_emotions_item_is_dropped_and_the_rest_is_kept() -> None:
    payload = _load("payload.json")
    parsed = parse_answer(_load("call3_answer.json"), payload)
    assert parsed.answer.emotions == []
    assert len(parsed.answer.worked) == 3
    assert len(parsed.answer.cost_me) == 2
    assert parsed.fixups == ["emotions[0]: dropped (cites #22 outside its evidence_trade_ids)"]
    assert grounding_problems(parsed.answer, payload, _load("raw_keys.json")) == []


def test_items_citing_only_their_own_trades_are_kept() -> None:
    payload = _load("payload.json")
    answer = _load("call3_answer.json")
    answer["emotions"][0]["claim"] = "Впевненість до входу: 5 угод, +10.29R. #14: план дотримано."
    parsed = parse_answer(answer, payload)
    assert len(parsed.answer.emotions) == 1
    assert parsed.fixups == []


@pytest.mark.parametrize(
    ("text", "ids"),
    [
        ("#16 і #31: без моделі.", {16, 31}),
        ("Угода 43 — дві позиції; в угоді 49 нудьга.", {43, 49}),
        ("«POI була невалідною» (29).", {29}),
        ("12 угод, −1.56R; угод 18.", set()),  # counts, not trades
        ("Угода 777 без підстав.", set()),  # not an input trade: left to the number check
    ],
)
def test_cited_trade_ids(text: str, ids: set[int]) -> None:
    assert cited_trade_ids(text, {16, 29, 31, 43, 49}) == ids


def test_dropping_every_cost_and_worked_item_is_a_hard_failure() -> None:
    payload = _load("payload.json")
    answer = _load("call3_answer.json")
    for item in (*answer["worked"], *answer["cost_me"]):
        item["claim"] += " Див. #22."
        item["evidence_trade_ids"] = [i for i in item["evidence_trade_ids"] if i != 22]
    with pytest.raises(InvalidAnswer):
        parse_answer(answer, payload)


def _with_execution_ids(payload: dict[str, Any]) -> dict[str, Any]:
    execution = {
        **payload["execution"],
        "mfe_trade_ids": [22, 777],
        "losers_full_sl": {**payload["execution"]["losers_full_sl"], "evidence_trade_ids": [888]},
    }
    return {**payload, "execution": execution}


def test_execution_ids_are_citable_but_never_numbers() -> None:
    payload = _with_execution_ids(_load("payload.json"))
    assert {22, 777, 888} <= evidence_ids(payload)
    answer = _load("call3_answer.json")
    answer["emotions"] = []
    answer["headline"] += " Ще +777R."
    parsed = parse_answer(answer, payload)
    assert grounding_problems(parsed.answer, payload, _load("raw_keys.json")) == [
        "число не з вхідних даних: +777"
    ]
