"""app.domain.money_text: currency amounts in the AI summary and in the journal texts."""

# ruff: noqa: RUF001 - Ukrainian sample texts

from __future__ import annotations

import re
import time

import pytest

from app.domain.money_text import (
    has_money,
    redact_money,
    redact_money_and_sizes,
    strip_sizes,
)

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
    "5 тисяч доларів",
    "5 тисяч USD",
    "2 тисячі євро",
    "1.5 мільйона євро",
    "P&L:100 USD",
    "збиток:500 USD",
    "USD: 120",
    "7 USD/lot",
    "500 USDT",
    "1'250 USD",
    "$1'250",
    "сто USD",
    "двадцять євро",
    "USD 500 збитку",
    "EUR 50 втрати",
    "USD 300 виграшу",
    "USD 120 стоп",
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
    "EUR +2R",
    "EUR 3 угоди",
    "GBP −1R за тиждень",
    "EUR / USD 1.0850",
    "3 EUR / USD",
    "EUR 2 збиткові",
    "USD: 2 порушення",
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


@pytest.mark.parametrize("text", ["1 " * 5000, "1" * 10000, "1," * 5000, "100 " * 2500])
def test_a_long_text_of_numbers_is_fast(text: str) -> None:
    started = time.perf_counter()
    assert not has_money(text)
    assert time.perf_counter() - started < 5  # generous: gate load


def test_whole_amounts_are_cut_and_neighbours_kept() -> None:
    assert redact_money("5 тисяч доларів") == "[сума]"
    assert redact_money("1'250 USD і $1'250") == "[сума] і [сума]"
    assert redact_money("$120 3 угоди") == "[сума] 3 угоди"


@pytest.mark.parametrize(
    "name",
    ["FN100K", "FTMO100k", "FN_10K", "100K_2step", "100kUSD", "FN 12500", "25 тис", "$10,000",
     "FN 100 000", "10 к"],
)  # fmt: skip
def test_an_account_name_loses_its_size(name: str) -> None:
    assert not re.search(r"\d{2,}", strip_sizes(name))


def test_an_account_name_keeps_the_rest() -> None:
    assert strip_sizes("FN Stellar Lite 2-Step") == "FN Stellar Lite 2-Step"
    assert strip_sizes("FTMO100k Phase 1") == "FTMO Phase 1"


def test_sizes_in_journal_texts_are_cut() -> None:
    assert redact_money_and_sizes("торгував на 100K, рахунок 100 000.") == (
        "торгував на [сума], рахунок [сума]."
    )
    assert redact_money_and_sizes("25 тис, 25 тисяч") == "[сума], [сума]"


@pytest.mark.parametrize(
    "text",
    ["вхід 26480.5, M5, +2R", "RR 1 к 3", "RR 1к3", "от M15 к H1", "на M5 тиск продавців",
     "EUR: 2 порушення"],
)  # fmt: skip
def test_trading_texts_are_kept(text: str) -> None:
    assert redact_money_and_sizes(text) == text
