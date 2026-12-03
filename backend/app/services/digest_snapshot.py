"""Digest snapshot: domain results -> the plain JSON stored in ``digests.metrics``.

Pure (no DB). Money is a 2 dp string, percents / R / ratios are 4 dp strings, counts are ints,
ROUND_HALF_UP via ``app.schemas.dashboard`` (the API edge); Decimal everywhere before that.
Shape: docs/api.md "M6 - Dashboard and digests" and tests/test_digests_api.py.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from app.domain import digest_metrics as dm
from app.domain import pct_sum as ps
from app.domain.digest_breakdowns import JournalSpec, journal_breakdowns
from app.schemas.dashboard import money_str, pct_str

type Json = dict[str, Any]

# M8-04..08 merge B: the multi fields also broken down by combination, and the field pairs
# shown as a matrix (skipped when a field is not an analytics field in journal_fields.yaml).
COMBINATION_FIELDS: tuple[str, ...] = ("poi_types",)
MATRIX_FIELDS: tuple[tuple[str, str], ...] = (("h1_context", "h4_context"),)

COUNT_METRICS: frozenset[str] = frozenset({"trades", "wins", "losses", "breakeven", "violations"})
MONEY_METRICS: frozenset[str] = frozenset({"net_pnl", "max_drawdown"})
METRIC_ORDER: tuple[str, ...] = (
    "trades",
    "wins",
    "losses",
    "breakeven",
    "violations",
    "net_pnl",
    "net_pnl_pct",
    "total_r",
    "win_rate",
    "avg_win_r",
    "avg_loss_r",
    "expectancy_r",
    "profit_factor",
    "max_drawdown",
    "max_drawdown_pct",
)
# Snapshots with this mark hold the sum of the trades' % (owner decision 2026-12-03). Older ones
# hold the equal-weighted average («equal_weighted», 2026-12-01, R-based ratios) or, without a
# mark, percents of the summed account sizes and money-based ratios (see ``without_legacy_pct``).
PCT_BASIS = "pct_sum"
PCT_METRICS: tuple[str, ...] = ("net_pnl_pct", "max_drawdown_pct")
_NO_NORM = dm.NormResult(value=None, norm_mean=None, norm_sd=None, deviation=None)


@dataclass(frozen=True)
class Scope:
    """One metric block: the period's counted trades, the norm window ones and availability."""

    period: Sequence[dm.DigestTrade]
    window: Sequence[dm.DigestTrade]
    norm_available: bool


@dataclass(frozen=True)
class ExcludedTrade:
    """M8-01: a period trade left out of the strategy numbers, with the owner's reason."""

    trade: dm.DigestTrade
    reason: str


@dataclass(frozen=True)
class SnapshotInput:
    kind: dm.PeriodKind
    start: date
    currency: str | None
    sigma: Decimal
    sizes: Mapping[int, Decimal]
    account_names: Mapping[int, str]
    combined: Scope
    by_account: Mapping[int, Scope]  # only accounts with a trade in the period
    journal_fields: Sequence[JournalSpec]
    bias_marks: Mapping[str, Sequence[bool | None]]
    excluded: Sequence[ExcludedTrade] = ()


def _utc(value: datetime) -> str:
    """ISO 8601 UTC with ``Z``, the same format as ``app.schemas.common.UtcDatetime``."""
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _money(value: Decimal) -> str:
    return money_str(value)


def _ratio(value: Decimal | None) -> str | None:
    return None if value is None else pct_str(value)


def _value(name: str, raw: Decimal | int | None) -> str | int | None:
    if name in COUNT_METRICS:
        return None if raw is None else int(raw)
    if name in MONEY_METRICS:
        return None if raw is None else _money(Decimal(raw))
    return _ratio(None if raw is None else Decimal(raw))


def _norm_number(name: str, raw: Decimal | None) -> str | None:
    if raw is None:
        return None
    return _money(raw) if name in MONEY_METRICS else pct_str(raw)


def _norm(name: str, value: Decimal | int | None, scope: Scope, inp: SnapshotInput) -> Json:
    result = _NO_NORM
    if scope.norm_available and name in dm.NORM_METRICS:
        series = dm.metric_series(scope.window, inp.kind, inp.sizes, name)
        current = None if value is None else Decimal(value)
        result = dm.norm_deviation(name, current, series, inp.sigma)
    return {
        "value": _value(name, value),
        "norm_mean": _norm_number(name, result.norm_mean),
        "norm_sd": _norm_number(name, result.norm_sd),
        "deviation": result.deviation,
    }


def _trade_ref(trade: dm.DigestTrade | None, sizes: Mapping[int, Decimal]) -> Json | None:
    if trade is None:
        return None
    return {
        "trade_id": trade.id,
        "symbol": trade.symbol,
        "pnl_pct": _ratio(ps.trade_pct(trade, sizes)),
        "r_multiple": _ratio(trade.r_multiple),
        "close_time": _utc(trade.close_time),
    }


def metric_block(scope: Scope, inp: SnapshotInput) -> Json:
    metrics = dm.compute_metrics(scope.period, inp.sizes)
    values: Json = {}
    for name in METRIC_ORDER:
        raw: Decimal | int | None = getattr(metrics, name)
        values[name] = _norm(name, raw, scope, inp)
    values["total_r"]["n"] = metrics.r_n
    return {
        "norm_available": scope.norm_available,
        "metrics": values,
        "best_trade": _trade_ref(metrics.best_trade, inp.sizes),
        "worst_trade": _trade_ref(metrics.worst_trade, inp.sizes),
    }


def _breakdown_json(b: dm.Breakdown) -> Json:
    return {
        "kind": b.kind,
        "groups": [
            {
                # a matrix key (row, column) is stored as a JSON list
                "key": list(g.key) if isinstance(g.key, tuple) else g.key,
                "trades": g.trades,
                "net_pnl": _money(g.net_pnl),
                "total_r": pct_str(g.total_r),
                "r_n": g.r_n,
                "win_rate": _ratio(g.win_rate),
            }
            for g in b.groups
        ],
        "coverage": {"filled": b.filled, "total": b.total},
    }


def _breakdowns(trades: Sequence[dm.DigestTrade], journal_fields: Sequence[JournalSpec]) -> Json:
    """Trade fields first, then the journal fields in file order (a journal key that is also
    a trade field, bias_alignment, is the trade field)."""
    result = {name: _breakdown_json(b) for name, b in dm.breakdowns(trades).items()}
    specs = [s for s in journal_fields if s.key not in result]
    journal = journal_breakdowns(trades, specs, COMBINATION_FIELDS, MATRIX_FIELDS)
    return result | {name: _breakdown_json(b) for name, b in journal.items()}


def _rules(trades: Sequence[dm.DigestTrade]) -> Json:
    section = dm.rule_section(trades)
    return {
        "rules": [
            {
                "rule_key": line.rule_key,
                "violations": line.violations,
                "trades": line.trades,
                "pnl": _money(line.pnl),
                "total_r": pct_str(line.total_r),
                "r_n": line.r_n,
            }
            for line in section.rules
        ],
        "violated_trades": section.violated_trades,
        "violated_pnl": _money(section.violated_pnl),
        "violated_total_r": pct_str(section.violated_total_r),
        "violated_r_n": section.violated_r_n,
    }


def _side(side: dm.SideStats) -> Json:
    return {
        "trades": side.trades,
        "net_pnl": _money(side.net_pnl),
        "total_r": pct_str(side.total_r),
        "r_n": side.r_n,
    }


def _bias(trades: Sequence[dm.DigestTrade], marks: Mapping[str, Sequence[bool | None]]) -> Json:
    return {
        scope: {
            "accuracy": {"value": _ratio(s.accuracy), "marked": s.marked, "total": s.total},
            "aligned": _side(s.aligned),
            "counter": _side(s.counter),
        }
        for scope, s in dm.bias_sections(trades, marks).items()
    }


def _points(points: Sequence[dm.EquityPoint]) -> list[Json]:
    return [
        {"time": _utc(p.time), "cum_pnl": _money(p.cum_pnl), "cum_pct": _ratio(p.cum_pct)}
        for p in points
    ]


def _charts(inp: SnapshotInput) -> Json:
    trades = inp.combined.period
    curves = dm.equity_curves(trades, inp.start, inp.sizes)
    return {
        "equity": {
            "combined": _points(curves.combined),
            "by_account": [
                {"account_id": account_id, "points": _points(points)}
                for account_id, points in curves.by_account.items()
            ],
        },
        "r_distribution": [
            {"lower": pct_str(b.lower), "upper": pct_str(b.upper), "count": b.count}
            for b in dm.r_distribution(trades)
        ],
        "r_exactly_minus_one": dm.r_exactly_minus_one(trades),
        "hour_heatmap": [
            {
                "weekday": c.weekday,
                "hour": c.hour,
                "trades": c.trades,
                "total_r": _ratio(c.total_r),
            }
            for c in dm.hour_heatmap(trades)
        ],
    }


def _account_trades(inp: SnapshotInput) -> list[dm.DigestTrade]:
    """The accounts' real trades of the period: strategy and M8-01 excluded ones."""
    return [*inp.combined.period, *(e.trade for e in inp.excluded)]


def _account_net_pnl_pct(inp: SnapshotInput) -> str | None:
    return _ratio(ps.total_exact(_account_trades(inp), inp.sizes))


def _excluded(inp: SnapshotInput) -> Json:
    """«Виключені угоди»: strategy net P&L + excluded net P&L = the accounts' real P&L; its
    percent is the sum of every trade's % (owner decision 2026-12-03)."""
    strategy = sum((t.net_pnl for t in inp.combined.period), Decimal(0))
    excluded = sum((e.trade.net_pnl for e in inp.excluded), Decimal(0))
    account_net_pnl = strategy + excluded
    return {
        "trades": len(inp.excluded),
        "net_pnl": _money(excluded),
        "account_net_pnl": _money(account_net_pnl),
        "account_net_pnl_pct": _account_net_pnl_pct(inp),
        "items": [
            {
                "trade_id": e.trade.id,
                "account_id": e.trade.account_id,
                "account_name": inp.account_names.get(e.trade.account_id),
                "symbol": e.trade.symbol,
                "close_time": _utc(e.trade.close_time),
                "net_pnl": _money(e.trade.net_pnl),
                "pnl_pct": _ratio(ps.trade_pct(e.trade, inp.sizes)),
                "r_multiple": _ratio(e.trade.r_multiple),
                "reason": e.reason,
            }
            for e in sorted(inp.excluded, key=lambda e: (e.trade.close_time, e.trade.id))
        ],
    }


def _account_pct(inp: SnapshotInput) -> Json:
    """All accounts: the accounts' real P&L (excluded trades included) as the sum of every
    trade's % of its own account («Сума % угод», owner decision 2026-12-03). The same number as
    `excluded.account_net_pnl_pct`; the UI shows the line for two or more accounts."""
    return {
        "accounts": len({t.account_id for t in _account_trades(inp)}),
        "sum_pct": _account_net_pnl_pct(inp),
    }


ONE_R = Decimal(1)
HUNDRED = Decimal(100)


def _average(values: Sequence[Decimal]) -> Decimal | None:
    return sum(values, Decimal(0)) / len(values) if values else None


def _excursions(trades: Sequence[dm.DigestTrade]) -> Json:
    """M8-16: how far winners and losers went in our favour (trades with a final MFE R)."""
    measured = [t for t in trades if t.mfe_r is not None]
    winners = [t.mfe_r for t in measured if dm.outcome(t) == "win" and t.mfe_r is not None]
    losers = [t.mfe_r for t in measured if dm.outcome(t) == "loss" and t.mfe_r is not None]
    reached = sum(1 for r in losers if r >= ONE_R)
    return {
        "n_winners": len(winners),
        "n_losers": len(losers),
        "winners_avg_mfe_r": _ratio(_average(winners)),
        "losers_avg_mfe_r": _ratio(_average(losers)),
        "losers_reached_1r": reached,
        "losers_reached_1r_share": _ratio(HUNDRED * reached / len(losers)) if losers else None,
    }


def build_snapshot(inp: SnapshotInput) -> Json:
    trades = inp.combined.period
    by_account = [
        {"account_id": account_id, "account_name": inp.account_names[account_id]}
        | metric_block(inp.by_account[account_id], inp)
        for account_id in sorted(inp.by_account)
    ]
    return {
        "pct_basis": PCT_BASIS,
        "currency": inp.currency,
        "combined": metric_block(inp.combined, inp),
        "by_account": by_account,
        "breakdowns": _breakdowns(trades, inp.journal_fields),
        "rules": _rules(trades),
        "bias": _bias(trades, inp.bias_marks),
        "charts": _charts(inp),
        "trade_ids": sorted(t.id for t in trades),
        "excluded": _excluded(inp),
        "account_pct": _account_pct(inp),
        "excursions": _excursions(trades),
    }


# --- snapshots saved before the current percent rule (2026-12-03) ------------------------------


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _rows(value: Any) -> list[Mapping[str, Any]]:
    return [_mapping(row) for row in value] if isinstance(value, list) else []


def _stored_accounts(metrics: Mapping[str, Any]) -> int:
    """Accounts with a trade (excluded ones included) in a stored snapshot."""
    excluded = _mapping(metrics.get("excluded"))
    rows = [*_rows(metrics.get("by_account")), *_rows(excluded.get("items"))]
    return len({row.get("account_id") for row in rows})


_EMPTY_METRIC = {"value": None, "norm_mean": None, "norm_sd": None, "deviation": None}


def _without_money_ratios(block: Mapping[str, Any]) -> Json:
    """An old metric block without its money-based profit factor, best and worst trade."""
    values = _mapping(block.get("metrics"))
    if "profit_factor" in values:
        values = {**values, "profit_factor": dict(_EMPTY_METRIC)}
    return {**block, "metrics": dict(values), "best_trade": None, "worst_trade": None}


def without_legacy_pct(metrics: Mapping[str, Any]) -> Json:
    """A stored snapshot as it may be shown or sent to the AI: only percents of the current
    rule (``PCT_BASIS``, the sum of the trade %). An older snapshot (percents of the summed
    sizes, or the equal-weighted average) loses the combined norm of the percent metrics and
    (two or more accounts) the combined percents, until it is recomputed. Per-account percents
    were always of the account's own size. Snapshots older than the R-based ratios also lose
    the money-based profit factor, best and worst trade."""
    shown = dict(metrics)
    basis = shown.get("pct_basis")
    if not shown or basis == PCT_BASIS:
        return shown
    several = _stored_accounts(metrics) > 1
    combined = _mapping(metrics.get("combined"))
    values = dict(_mapping(combined.get("metrics")))
    for name in PCT_METRICS:
        if name in values:
            value = None if several else _mapping(values[name]).get("value")
            values[name] = {**_EMPTY_METRIC, "value": value}
    money_ratios = basis is None  # R-based ratios came with the first mark
    if "combined" in shown:
        block = {**combined, "metrics": values}
        shown["combined"] = _without_money_ratios(block) if money_ratios else block
    if "by_account" in shown and money_ratios:
        shown["by_account"] = [_without_money_ratios(b) for b in _rows(shown["by_account"])]
    if several and "excluded" in shown:
        shown["excluded"] = {**_mapping(shown["excluded"]), "account_net_pnl_pct": None}
    if "account_pct" in shown:
        kept = _mapping(shown["account_pct"]).items()
        shown["account_pct"] = {k: v for k, v in kept if k == "accounts"}
    if several and "charts" in shown:
        shown["charts"] = _without_combined_curve_pct(_mapping(shown["charts"]))
    return shown


def _without_combined_curve_pct(charts: Mapping[str, Any]) -> Json:
    """The combined curve without its old percents: the UI then asks for «Оновити» instead of
    drawing an average (or a percent of the summed sizes)."""
    equity = _mapping(charts.get("equity"))
    points = [{k: v for k, v in p.items() if k != "cum_pct"} for p in _rows(equity.get("combined"))]
    return {**charts, "equity": {**equity, "combined": points}}


_NUMBER_PARTS = ("combined", "by_account", "breakdowns", "bias", "excluded", "trade_ids")


def shown_numbers(metrics: Mapping[str, Any]) -> Json:
    """The numbers a summary talks about, for «did the numbers change»: without the chart
    points and the keys added later (``pct_basis``, R of the rules), so a recompute with equal
    numbers does not mark a saved AI summary stale."""
    rules = _mapping(metrics.get("rules"))
    return {
        **{key: metrics.get(key) for key in _NUMBER_PARTS},
        "rules": [
            {k: row.get(k) for k in ("rule_key", "violations", "trades", "pnl")}
            for row in _rows(rules.get("rules"))
        ],
        "violated": (rules.get("violated_trades"), rules.get("violated_pnl")),
    }
