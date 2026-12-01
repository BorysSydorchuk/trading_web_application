"""What the digest AI summary sends to the model: percent, R, win rate and counts only.

Owner rule 2026-12-01: the accounts differ in size, so USD figures mislead. The payload is a
whitelist (never the raw snapshot): no P&L in money, no balance, no equity, no account size and
no currency. Journal texts are the owner's words; currency amounts in them become «[сума]»
(`app.domain.money_text`), like a size («100K»); a size in an account name is cut off.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from app.domain.money_text import redact_money, redact_money_and_sizes, strip_sizes
from app.services.digest_snapshot import without_legacy_pct

type Json = dict[str, Any]

# One journal text in the input is cut to this many characters (keeps the call bounded).
MAX_JOURNAL_TEXT_CHARS = 3000
TRUNCATED_MARK = " […]"
JOURNAL_TEXT_FIELDS: tuple[str, ...] = ("mistakes", "lesson", "raw_text")

# Metric block values the model reads (profit_factor is a ratio of R sums, PM 2026-12-01).
METRICS: tuple[str, ...] = (
    "trades",
    "wins",
    "losses",
    "breakeven",
    "violations",
    "net_pnl_pct",
    "max_drawdown_pct",
    "win_rate",
    "total_r",
    "avg_win_r",
    "avg_loss_r",
    "expectancy_r",
    "profit_factor",
)
_METRIC_KEYS = ("value", "norm_mean", "norm_sd", "deviation", "n")
_GROUP_KEYS = ("key", "trades", "total_r", "r_n", "win_rate")
_RULE_KEYS = ("rule_key", "violations", "trades", "total_r", "r_n")
_RULES_KEYS = ("violated_trades", "violated_total_r", "violated_r_n")
_SIDE_KEYS = ("trades", "total_r", "r_n")
_ACCOUNT_PCT_KEYS = ("accounts", "equal_weighted")


@dataclass(frozen=True)
class TradeTexts:
    """One period trade: result in % of its account's size and in R, and its journal texts."""

    id: int
    account_id: int
    symbol: str
    pnl_pct: Decimal | None
    r_multiple: Decimal | None
    mistakes: str | None
    lesson: str | None
    raw_text: str | None


def _pick(source: Any, keys: Iterable[str]) -> Json:
    return {k: source[k] for k in keys if k in source} if isinstance(source, Mapping) else {}


def _rows(value: Any) -> list[Mapping[str, Any]]:
    return [row for row in value if isinstance(row, Mapping)] if isinstance(value, list) else []


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _account_name(name: Any, account_id: Any) -> str:
    """The account name without its size; the name itself is the owner's text."""
    text = strip_sizes(name) if isinstance(name, str) else ""
    return text or f"Рахунок {account_id}"


def _trade_result(trade: TradeTexts) -> Json:
    return {
        "id": trade.id,
        "symbol": trade.symbol,
        "pnl_pct": None if trade.pnl_pct is None else str(trade.pnl_pct),
        "r_multiple": None if trade.r_multiple is None else str(trade.r_multiple),
    }


def _extremes(trades: Sequence[TradeTexts]) -> Json:
    """Best and worst trade like the digest: by R; no trade with R: by % of its own account."""
    known = [(t.r_multiple, t) for t in trades if t.r_multiple is not None]
    if not known:
        known = [(t.pnl_pct, t) for t in trades if t.pnl_pct is not None]
    if not known:
        return {"best_trade": None, "worst_trade": None}
    best = max(known, key=lambda item: item[0])[1]
    worst = min(known, key=lambda item: item[0])[1]
    return {"best_trade": _trade_result(best), "worst_trade": _trade_result(worst)}


def _block(block: Any, trades: Sequence[TradeTexts]) -> Json:
    source = _mapping(block)
    values = _mapping(source.get("metrics"))
    return {
        "norm_available": source.get("norm_available"),
        "metrics": {m: _pick(values[m], _METRIC_KEYS) for m in METRICS if m in values},
        **_extremes(trades),
    }


def _accounts(snapshot: Mapping[str, Any], trades: Sequence[TradeTexts]) -> list[Json]:
    out: list[Json] = []
    for block in _rows(snapshot.get("by_account")):
        account_id = block.get("account_id")
        own = [t for t in trades if t.account_id == account_id]
        out.append(
            {
                "account_id": account_id,
                "account_name": _account_name(block.get("account_name"), account_id),
                **_block(block, own),
            }
        )
    return out


def _clean_key(key: Any) -> Any:
    """A breakdown key (an option text the owner edits) without currency amounts."""
    if isinstance(key, list):
        return [_clean_key(part) for part in key]
    return redact_money(key) if isinstance(key, str) else key


def _group(group: Mapping[str, Any]) -> Json:
    picked = _pick(group, _GROUP_KEYS)
    return picked | {"key": _clean_key(picked.get("key"))}


def _breakdown(entry: Any) -> Json:
    source = _mapping(entry)
    return {
        **_pick(source, ("kind", "coverage")),
        "groups": [_group(group) for group in _rows(source.get("groups"))],
    }


def _rules(section: Any) -> Json:
    source = _mapping(section)
    return {
        "rules": [_pick(line, _RULE_KEYS) for line in _rows(source.get("rules"))],
        **_pick(source, _RULES_KEYS),
    }


def _bias(section: Any) -> Json:
    out: Json = {}
    for scope, entry in _mapping(section).items():
        source = _mapping(entry)
        out[scope] = {
            **_pick(source, ("accuracy",)),
            "aligned": _pick(source.get("aligned"), _SIDE_KEYS),
            "counter": _pick(source.get("counter"), _SIDE_KEYS),
        }
    return out


def snapshot_payload(metrics: Mapping[str, Any], trades: Sequence[TradeTexts]) -> Json:
    """The model's view of a stored snapshot (whitelist; legacy percents already dropped)."""
    snapshot = without_legacy_pct(metrics)
    return {
        "combined": _block(snapshot.get("combined"), trades),
        "account_pct": _pick(snapshot.get("account_pct"), _ACCOUNT_PCT_KEYS),
        "by_account": _accounts(snapshot, trades),
        "breakdowns": {k: _breakdown(v) for k, v in _mapping(snapshot.get("breakdowns")).items()},
        "rules": _rules(snapshot.get("rules")),
        "bias": _bias(snapshot.get("bias")),
    }


def _clip(text: str) -> str:
    if len(text) <= MAX_JOURNAL_TEXT_CHARS:
        return text
    return text[:MAX_JOURNAL_TEXT_CHARS].rstrip() + TRUNCATED_MARK


def trade_payload(trade: TradeTexts) -> Json | None:
    """The journal texts of one trade without currency amounts; None when it has no text."""
    texts = {
        name: _clip(redact_money_and_sizes(value.strip()))
        for name in JOURNAL_TEXT_FIELDS
        if (value := getattr(trade, name)) and value.strip()
    }
    return {**_trade_result(trade), **texts} if texts else None
