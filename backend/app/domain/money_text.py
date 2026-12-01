"""Currency amounts in free text (owner 2026-12-01: the AI digest summary is % and R only). Pure.

One pattern serves both sides: amounts are cut out of the journal texts before they go to the
model, and the model's answer is checked for them. A money amount is a currency sign ($, €, £),
a number (digits, or a common number word) next to a currency («120 USD», «EUR 50», «5 тисяч
доларів», «сто USD»), the shorthand «дол.», or a plural noun that only makes sense as an amount
(«доларів»). A symbol, a clock time, a percent, R or a trade count is not an amount: EURUSD,
3 EUR/USD, «новини USD 14:30», «EUR +2R», «GBP 3 угоди», «долар слабшав».
"""

# ruff: noqa: RUF001 - Ukrainian words and typographic minus signs inside the patterns

from __future__ import annotations

import re

REDACTED = "[сума]"

_SCALE = (
    r"(?:\s?[kкmм](?!\w)|\s*(?:тис|тыс|млн|млрд)\.?(?!\w)|\s*(?:тисяч|тысяч|мільйон|миллион)\w*)"
)
# «1 234.50», «1'250», «5k», «5 тисяч»; groups after a space have 3 digits, so «$120 3 угоди» is
# 120. Atomic: a clock time is never cut to one digit. The left guards keep the scan linear.
_NUMBER = (
    r"(?<!\d)(?>[-+−–]?\s?(?<!\d)\d+(?:[   '’]\d{3}(?!\d)|[.,]\d+){0,6}"
    rf"{_SCALE}?)"
)
_NUMBER_WORD = (
    r"(?<!\w)(?:десят\w*|двадцят\w*|тридцят\w*|сорок\w*|п['’ʼ]ятдесят\w*|шістдесят\w*|сімдесят\w*"
    r"|вісімдесят\w*|дев['’ʼ]яносто|сто|сотн\w*|двісті|триста|чотириста|п['’ʼ]ятсот|шістсот"
    r"|сімсот|вісімсот|дев['’ʼ]ятсот|тисяч\w*|мільйон\w*)"
)
_PAIR = r"(?:USD|EUR|GBP|JPY|CHF|AUD|NZD|CAD|XAU|XAG)"
# Not inside a longer Latin word (EURUSD) and not one side of a pair (EUR/USD, XAU / USD).
_CODE = (
    r"(?<![A-Za-z/])(?<!/\s)(?:USDT?|EUR|GBP)(?![A-Za-z]"
    rf"|\s*/\s*{_PAIR}(?![A-Za-z]))"
)
_SHORT = r"(?<!\w)долл?(?:\.|(?!\w))"
_WORD = (
    r"(?<!\w)(?:дол+ар\w*|бакс\w*|євро(?!\w)|евро(?!\w)"
    r"|dollars?(?!\w)|euros?(?!\w)|bucks?(?!\w))"
)
_PLURAL = r"(?<!\w)(?:дол+арів|дол+аров|дол+ари|дол+ары|дол+арах|баксів|баксов|dollars|bucks)(?!\w)"
_SIGN = r"[$€£]"
# After «USD <number>»: a time, a percent, R, a count of trades or lots is not money.
_NOT_MONEY = (
    r"(?!\s*(?:[:%]|[RР](?![^\W\d_])|угод|трейд|лот"
    r"|порушен|збитков|виграшн|програшн|пункт|піп|пип|pip))"
)
_MONEY = re.compile(
    "|".join(
        (
            rf"{_NUMBER}\s*{_SIGN}",
            rf"{_SIGN}\s*{_NUMBER}",
            _SIGN,
            rf"(?<!\d:)(?<![\w.]){_NUMBER}[\s\-]*(?:{_CODE}|{_SHORT}|{_WORD})",
            rf"{_NUMBER_WORD}\s+(?:{_CODE}|{_SHORT}|{_WORD})",
            rf"(?:{_CODE}|{_SHORT})\s*:?\s*{_NUMBER}{_NOT_MONEY}",
            _SHORT,
            _PLURAL,
        )
    ),
    re.IGNORECASE,
)
# An account size without a currency in a text: «100K», «25 тис.», «рахунок 100 000». «к» only
# right after the digits: «RR 1 к 3» and «M15 к H1» are the Russian preposition.
_THOUSANDS = r"\s?(?:тис|тыс)(?:\.|(?!\w)|яч\w*)"
_SIZE = re.compile(
    rf"(?<!\d)\d+(?:[.,]\d+)?(?:[kк](?!\w)|{_THOUSANDS})"
    r"|(?<=рахунок )\d(?:[\s.,_'’]?\d){3,}|(?<=рахунку )\d(?:[\s.,_'’]?\d){3,}",
    re.IGNORECASE,
)
# The same in an account name, where a spaced or glued k is a size («10 к», «100K_2step»).
_NAME_SIZE = re.compile(
    rf"(?<!\d)\d+(?:[.,]\d+)?(?:\s?[kк](?:\s?(?:usd|eur|gbp))?(?![^\W\d_])|{_THOUSANDS})",
    re.IGNORECASE,
)
_LONG_NUMBER = re.compile(r"\d(?:[\s.,_'’]?\d){3,}")


def has_money(text: str | None) -> bool:
    """True when the text holds a currency amount."""
    return text is not None and _MONEY.search(text) is not None


def redact_money(text: str) -> str:
    """The text with every currency amount replaced by the ``REDACTED`` mark."""
    return _MONEY.sub(REDACTED, text)


def redact_money_and_sizes(text: str) -> str:
    """``redact_money`` plus account sizes written without a currency (journal texts)."""
    return _SIZE.sub(REDACTED, redact_money(text))


def strip_sizes(name: str) -> str:
    """An account name without amounts, sizes and long numbers («FTMO100k», «FN 12500»)."""
    text = _LONG_NUMBER.sub(" ", _NAME_SIZE.sub(" ", _MONEY.sub(" ", name)))
    return " ".join(text.replace("_", " ").split())
