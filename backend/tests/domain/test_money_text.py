"""app.domain.money_text: currency amounts in the AI summary and in the journal texts."""

# ruff: noqa: RUF001 - Ukrainian sample texts

from __future__ import annotations

import pytest

from app.domain.money_text import has_money, redact_money

AMOUNTS = [
    "Чистий результат 150.00 USD.",
    "Збиток −80,50 USD за тиждень",
    "втратив $120 на новинах",
    "втратив 120$",
    "прибуток 1 234.50 €",
    "EUR 50 комісії",
    "USD 120.",
    "близько 5 тис. дол. збитку",
    "5k usd",
    "сто дол. збитку",
    "30 баксів",
    "мінус сто доларів",
    "10 євро",
    "50 dollars",
    "результат у доларах",
    "100-USD",
]
NOT_AMOUNTS = [
    "",
    "EURUSD дав +2R за 3 угоди",
    "3 EURUSD і 2 GBPUSD",
    "3 EUR/USD, 1 XAU/USD",
    "EUR/USD 1.0850",
    "Сума R 1.5000 вища за норму, −2.71% середнє по рахунках",
    "новини USD 14:30",
    "долар слабшав, тому лонг EURUSD",
    "доля ризику 1%",
    "USD",
    "Win rate 25% за 12 угод",
    "13:30 USD новини",
    "доля 5 угод",
]


@pytest.mark.parametrize("text", AMOUNTS)
def test_a_currency_amount_is_found_and_cut_out(text: str) -> None:
    assert has_money(text)
    assert not has_money(redact_money(text))
    assert "[сума]" in redact_money(text)


@pytest.mark.parametrize("text", NOT_AMOUNTS)
def test_symbols_times_and_percents_are_not_amounts(text: str) -> None:
    assert not has_money(text)
    assert redact_money(text) == text


def test_none_has_no_money() -> None:
    assert not has_money(None)


def test_the_rest_of_the_text_is_kept() -> None:
    assert redact_money("EURUSD: -120 USD (−1R), бо рано.") == "EURUSD: [сума] (−1R), бо рано."
    assert redact_money("Заробив $1,250.50 за день") == "Заробив [сума] за день"


def test_a_long_text_of_numbers_is_fast() -> None:
    assert not has_money("1 " * 5000)
