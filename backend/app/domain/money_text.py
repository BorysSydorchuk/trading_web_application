"""Currency amounts in free text (owner 2026-12-01: the AI digest summary is % and R only). Pure.

One pattern serves both sides: amounts are cut out of the journal texts before they go to the
model, and the model's answer is checked for them. A money amount is a currency sign ($, €, £),
a number next to a currency («120 USD», «EUR 50», «5 тис. дол.», «30 баксів»), the shorthand
«дол.», or a plural noun that only makes sense as an amount («сто доларів»). A symbol, a clock
time or a percent is not an amount: EURUSD, 3 EUR/USD, «новини USD 14:30», «долар слабшав».
"""

# ruff: noqa: RUF001 - Ukrainian words and typographic minus signs inside the patterns

from __future__ import annotations

import re

REDACTED = "[сума]"

# «1 234.50», «-80,5», «5k», «5 тис.»; atomic, so a clock time is never cut to one digit.
_NUMBER = (
    r"(?>[-+−–]?\s?\d+(?:[   .,]\d+){0,6}"
    r"(?:\s?[kкmм](?!\w)|\s*(?:тис|тыс|млн)\.?(?!\w))?)"
)
# Not inside a longer Latin word (EURUSD) and not one side of a pair (EUR/USD).
_CODE = r"(?<![A-Za-z/])(?:USD|EUR|GBP)(?![A-Za-z]|\s*/\s*[A-Za-z]{3})"
_SHORT = r"(?<!\w)долл?(?:\.|(?!\w))"
_WORD = (
    r"(?<!\w)(?:дол+ар\w*|бакс\w*|євро(?!\w)|евро(?!\w)"
    r"|dollars?(?!\w)|euros?(?!\w)|bucks?(?!\w))"
)
_PLURAL = r"(?<!\w)(?:дол+арів|дол+аров|дол+ари|дол+ары|дол+арах|баксів|баксов|dollars|bucks)(?!\w)"
_SIGN = r"[$€£]"
_MONEY = re.compile(
    "|".join(
        (
            rf"{_NUMBER}\s*{_SIGN}",
            rf"{_SIGN}\s*{_NUMBER}",
            _SIGN,
            rf"(?<![\w.:]){_NUMBER}[\s\-]*(?:{_CODE}|{_SHORT}|{_WORD})",
            rf"(?:{_CODE}|{_SHORT})\s*{_NUMBER}(?!\s*[:%])",
            _SHORT,
            _PLURAL,
        )
    ),
    re.IGNORECASE,
)


def has_money(text: str | None) -> bool:
    """True when the text holds a currency amount."""
    return text is not None and _MONEY.search(text) is not None


def redact_money(text: str) -> str:
    """The text with every currency amount replaced by the ``REDACTED`` mark."""
    return _MONEY.sub(REDACTED, text)
