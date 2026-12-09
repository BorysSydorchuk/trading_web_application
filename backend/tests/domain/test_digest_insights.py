# ruff: noqa: RUF001 - Ukrainian labels
"""Deterministic digest insight engine (owner spec 2026-12-07): golden dataset with planted
patterns, small-n handling, pooling, bias per day, focus measurement."""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

from app.domain.digest_insights import (
    BiasMark,
    FocusDefinition,
    InsightInput,
    InsightTrade,
    Labels,
    PeriodTrades,
    bias_days,
    build_insights,
    confidence,
    group_totals,
    measure_focus,
)
from app.domain.digest_insights_types import Finding, Insights

D = Decimal
MONDAY = date(2026, 11, 30)

LABELS = Labels(
    options={
        "session": {"london": "Лондон", "premarket": "Премаркет", "ny": "Нью-Йорк"},
        "emotion_before": {"calm": "Спокій", "revenge": "Помста", "fear": "Страх"},
        "emotion_after": {"calm": "Спокій", "revenge": "Помста"},
        "poi_types": {"fvg_h1": "FVG H1", "fvg_h4": "FVG H4", "fractal_h1": "Fractal H1"},
        "entry_model": {"ifvg_m5": "IFVG M5", "qm_m5": "QM M5"},
        "exit_reason": {"sl": "SL", "tp": "TP"},
        "h1_context": {"flow": "Flow", "range": "Range"},
        "h4_context": {"flow": "Flow", "range": "Range"},
        "bias_alignment": {"aligned": "За біасом", "counter": "Проти біасу"},
    },
    violations={
        "entry_session": "вхід поза дозволеною сесією",
        "max_reentries_per_idea": "забагато перезаходів в ідею",
    },
)

_ids = iter(range(1, 10_000))


def trade(r: str | None, day_offset: int = 0, **kw: object) -> InsightTrade:
    base: dict[str, object] = {
        "id": next(_ids),
        "account_id": 1,
        "symbol": "EURUSD",
        "direction": "buy",
        "day": MONDAY + timedelta(days=day_offset),
        "r": None if r is None else D(r),
        "pnl_pct": None if r is None else D(r),
    }
    base.update(kw)
    return InsightTrade(**base)  # type: ignore[arg-type]


def golden_week() -> list[InsightTrade]:
    """London wins, NY loses; 5 NY trades are revenge re-entries; 1 premarket violation;
    3 GER40 trades with a large win (small group)."""
    london = [
        trade("1.5", i % 5, session="london", emotion_before="calm", symbol="EURUSD")
        for i in range(6)
    ]
    ny = [trade("-1.0", 0, session="ny", emotion_before="calm", symbol="GBPUSD")]
    ny += [
        trade(
            "-1.0",
            i % 5,
            session="ny",
            emotion_before="revenge",
            is_reentry=True,
            symbol="GBPUSD",
            violations=("max_reentries_per_idea",),
        )
        for i in range(5)
    ]
    premarket = [
        trade("-1.0", 2, session="premarket", violations=("entry_session",), symbol="XAUUSD")
    ]
    ger = [trade("2.0", i, session="london", symbol="GER40") for i in range(3)]
    return london + ny + premarket + ger


def inp(trades: list[InsightTrade], **kw: object) -> InsightInput:
    base: dict[str, object] = {
        "kind": "weekly",
        "current": PeriodTrades(label="30.11–06.12", trades=tuple(trades)),
        "lookback": (),
        "weeks": None,
        "bias_marks": (),
        "labels": LABELS,
        "previous_focus": None,
    }
    base.update(kw)
    return InsightInput(**base)  # type: ignore[arg-type]


def find(insights: Insights, dimension_label: str, key_label: str) -> Finding | None:
    for f in insights.all_findings:
        if f.dimension_label == dimension_label and f.key_label == key_label:
            return f
    return None


def test_golden_planted_patterns_are_found_in_order() -> None:
    result = build_insights(inp(golden_week()))
    ny = find(result, "Сесія", "Нью-Йорк")
    reentry = find(result, "Перезахід", "Перезахід")
    revenge = find(result, "Емоція до входу", "Помста")
    assert ny is not None
    assert ny.kind == "cost"
    assert not ny.small
    assert reentry is not None
    assert reentry.kind == "cost"
    assert revenge is not None
    assert revenge.kind == "emotion"
    assert not revenge.small
    assert revenge.trades == 5
    assert revenge.sum_r == D("-5.0")
    # NY (6 trades, -6R) outranks the revenge pattern (5 trades) and both rank in the top 8.
    top = [f.id for f in result.findings]
    assert ny.id in top
    assert revenge.id in top
    assert ny.score > revenge.score
    assert [f.score for f in result.all_findings] == sorted(
        (f.score for f in result.all_findings), reverse=True
    )


def test_premarket_violation_shows_in_discipline() -> None:
    result = build_insights(inp(golden_week()))
    d = result.discipline
    assert d.violations_count == 6
    assert d.violated_trades == 6
    assert d.violated_sum_r == D("-6.0")
    labels = {row.label: row for row in d.by_type}
    assert labels["вхід поза дозволеною сесією"].trades == 1
    assert labels["забагато перезаходів в ідею"].sum_r == D("-5.0")
    assert d.top_violation is not None
    assert d.top_violation.label == "забагато перезаходів в ідею"


def test_small_group_is_never_a_full_insight() -> None:
    result = build_insights(inp(golden_week()))
    ger = find(result, "Символ", "GER40")
    assert ger is not None
    assert ger.small
    assert ger.trades == 3
    assert ger.score == (abs(ger.impact_r) * confidence(3)).quantize(D("0.01"))
    for f in result.all_findings:
        assert f.small == (f.trades < 5 and not f.pooled)
        assert f.trades >= 3 or f.pooled


def test_groups_under_three_are_dropped_and_whole_scope_groups_skipped() -> None:
    result = build_insights(inp(golden_week()))
    assert find(result, "Символ", "XAUUSD") is None  # 1 trade
    # every trade is a buy: a group equal to the whole scope says nothing
    assert all(f.trades < len(golden_week()) for f in result.all_findings)


def test_confidence_weights() -> None:
    assert confidence(2) == 0
    assert confidence(3) == confidence(4) == D("0.3")
    assert confidence(5) == D(5) / D(8)
    assert confidence(5) > confidence(4)


def test_weekly_small_group_is_pooled_over_four_weeks() -> None:
    week = [*golden_week(), trade("-1.0", 1, symbol="USDJPY", session="london")]
    past = [
        PeriodTrades(
            label=f"w{i}",
            trades=tuple(
                [trade("-1.0", -7 * (i + 1), symbol="USDJPY") for _ in range(2)]
                + [trade("1.0", -7 * (i + 1), symbol="EURUSD")]
            ),
        )
        for i in range(3)
    ]
    result = build_insights(inp(week, lookback=tuple(reversed(past))))
    usd = find(result, "Символ", "USDJPY")
    assert usd is not None
    assert usd.pooled
    assert not usd.small
    assert usd.trades == 7
    assert usd.scope_label == "за 4 тижні"


def test_monthly_is_not_pooled() -> None:
    result = build_insights(
        inp([*golden_week(), trade("-1.0", 1, symbol="USDJPY")], kind="monthly")
    )
    assert find(result, "Символ", "USDJPY") is None


def test_no_raw_keys_in_labels_or_titles() -> None:
    result = build_insights(inp(golden_week()))
    raw = {"ny", "london", "revenge", "calm", "entry_session", "max_reentries_per_idea"}
    for f in result.all_findings:
        for text in (f.title, f.key_label, f.dimension_label):
            words = set(text.replace("«", " ").replace("»", " ").split())
            assert not (words & raw), text


def test_bias_is_counted_per_day() -> None:
    day = date(2026, 12, 1)
    marks = [BiasMark(day, True)] * 4 + [BiasMark(day, True)] * 4  # 2 notes x 4 symbols
    marks += [BiasMark(date(2026, 12, 2), True), BiasMark(date(2026, 12, 2), False)]
    marks += [BiasMark(date(2026, 12, 3), False), BiasMark(date(2026, 12, 3), None)]
    marks += [BiasMark(date(2026, 12, 4), None)]
    days = bias_days(marks)
    assert (days.days_with_bias, days.days_marked) == (4, 3)
    assert (days.days_correct, days.days_wrong, days.days_mixed) == (1, 1, 1)


def test_execution_mfe_and_losers() -> None:
    trades = [
        trade("2.0", mfe_r=D("3.0"), planned_rr=D("3.0")),
        trade("1.0", mfe_r=D("2.5"), planned_rr=D("2.0")),
        trade("1.0", mfe_r=D("1.5")),
        trade("-1.0"),
        trade("-0.5"),
    ]
    e = build_insights(inp(trades)).execution
    assert e.winners_with_mfe == 3
    assert e.mfe_left_r == D("3.0")
    assert (e.losers_full_sl.trades, e.losers_full_sl.sum_r) == (1, D("-1.0"))
    assert (e.losers_early.trades, e.losers_early.sum_r) == (1, D("-0.5"))
    assert e.planned_rr.trades == 2
    assert e.planned_rr.avg_planned_rr == D("2.5")


def test_focus_measurement_and_verdicts() -> None:
    focus = FocusDefinition(
        dimension="session",
        key="ny",
        label="Сесія «Нью-Йорк»",
        baseline_trades=6,
        baseline_sum_r=D("-6.0"),
        rule="Без входів у NY",
        metric="угоди в NY і їхня сума R",
    )
    better = measure_focus(focus, [trade("-1.0", session="ny"), trade("1.0", session="london")])
    assert (better.measured_trades, better.measured_sum_r, better.verdict) == (
        1,
        D("-1.0"),
        "покращилось",
    )
    same = measure_focus(focus, [trade("-6.0", session="ny")])
    assert same.verdict == "без змін"
    worse = measure_focus(focus, [trade("-7.0", session="ny")])
    assert worse.verdict == "гірше"


def test_previous_focus_is_in_the_result() -> None:
    focus = FocusDefinition(
        dimension="emotion_before",
        key="revenge",
        label="Емоція до входу «Помста»",
        baseline_trades=2,
        baseline_sum_r=D("-2.0"),
        rule="r",
        metric="m",
    )
    result = build_insights(inp(golden_week(), previous_focus=focus))
    assert result.previous_focus is not None
    assert result.previous_focus.verdict == "гірше"  # -5R now vs -2R


def test_trend_and_streaks() -> None:
    past = [
        PeriodTrades(
            label=f"w{i}",
            trades=(
                trade("-1.0", -7 * (3 - i), session="ny"),
                trade("2.0", -7 * (3 - i), session="london"),
            ),
        )
        for i in range(3)
    ]
    result = build_insights(inp(golden_week(), lookback=tuple(past)))
    assert [p.label for p in result.trend.periods] == ["w0", "w1", "w2", "30.11–06.12"]
    ny = find(result, "Сесія", "Нью-Йорк")
    assert ny is not None
    assert ny.streak == 4


def test_monthly_weeks_block() -> None:
    weeks = (
        PeriodTrades(label="02–08.11", trades=(trade("1.0"),)),
        PeriodTrades(label="09–15.11", trades=(trade("-2.0", violations=("entry_session",)),)),
    )
    result = build_insights(inp(golden_week(), kind="monthly", weeks=weeks))
    assert result.weeks is not None
    assert [(w.label, w.trades, w.sum_r, w.violations) for w in result.weeks] == [
        ("02–08.11", 1, D("1.0"), 0),
        ("09–15.11", 1, D("-2.0"), 1),
    ]


def test_empty_period() -> None:
    result = build_insights(inp([]))
    assert result.findings == ()
    assert result.discipline.violations_count == 0


def test_top_findings_are_capped() -> None:
    assert len(build_insights(inp(golden_week())).findings) <= 8


def test_binary_mirror_of_a_small_side_is_not_a_finding() -> None:
    trades = [trade("1.0", symbol=f"S{i}") for i in range(8)]
    trades += [trade("-1.0", is_reentry=True, symbol=f"R{i}") for i in range(2)]
    result = build_insights(inp(trades))
    assert all(f.dimension_label != "Перезахід" for f in result.all_findings)


def test_group_against_one_or_two_other_trades_is_not_compared() -> None:
    trades = [trade("1.0", session="london") for _ in range(6)]
    trades += [trade("-1.0", session="ny") for _ in range(2)]
    assert find(build_insights(inp(trades)), "Сесія", "Лондон") is None


def test_pooled_focus_baseline_is_the_current_period_only() -> None:
    week = [*golden_week(), trade("-1.0", 1, symbol="USDJPY", session="london")]
    past = tuple(
        PeriodTrades(
            label=f"w{i}",
            trades=tuple(trade("-1.0", -7 * (i + 1), symbol="USDJPY") for _ in range(2)),
        )
        for i in range(3)
    )
    result = build_insights(inp(week, lookback=past))
    usd = find(result, "Символ", "USDJPY")
    assert usd is not None
    assert usd.pooled
    assert usd.trades == 7
    n, sum_r, _ids = group_totals("symbol", "USDJPY", week)
    assert (n, sum_r) == (1, D("-1.0"))


def test_win_flag_overrides_r() -> None:
    trades = [trade("0.5", win=False) for _ in range(5)] + [trade("-1.0") for _ in range(5)]
    assert build_insights(inp(trades)).totals.win_rate == 0


# --- review fixes 2026-12-08 ------------------------------------------------------------------

NY_FOCUS = FocusDefinition(
    dimension="session",
    key="ny",
    label="Сесія «Нью-Йорк»",
    baseline_trades=6,
    baseline_sum_r=D("-6.0"),
    rule="Без входів у NY",
    metric="угоди в NY і їхня сума R",
)


def test_focus_group_not_traded_is_not_an_improvement() -> None:
    review = measure_focus(NY_FOCUS, [trade("1.0", session="london")])
    assert (review.measured_trades, review.verdict) == (0, "без угод")


def test_focus_on_an_unknown_dimension_is_not_measured() -> None:
    gone = FocusDefinition(
        dimension="renamed_field",
        key="x",
        label="l",
        baseline_trades=3,
        baseline_sum_r=D("-6.0"),
        rule="r",
        metric="m",
    )
    review = measure_focus(gone, [trade("-1.0", session="ny")])
    assert (review.measured_trades, review.verdict) == (0, "не виміряно")


def test_focus_group_traded_without_r_is_not_measured() -> None:
    review = measure_focus(NY_FOCUS, [trade(None, session="ny")])
    assert (review.measured_trades, review.verdict) == (1, "не виміряно")


def test_group_size_and_confidence_count_trades_with_r_only() -> None:
    # 5 NY trades but only 1 with R: no finding built on one R value
    trades = [trade("1.0", session="london") for _ in range(6)]
    trades += [trade("-2.0", session="ny")] + [trade(None, session="ny") for _ in range(4)]
    assert find(build_insights(inp(trades)), "Сесія", "Нью-Йорк") is None


def test_group_with_some_missing_r_uses_r_count() -> None:
    trades = [trade("1.0", session="london") for _ in range(6)]
    trades += [trade("-1.0", session="ny") for _ in range(3)] + [trade(None, session="ny")]
    trades += [trade("0.5", session="premarket") for _ in range(3)]  # NY is not «not London»
    ny = find(build_insights(inp(trades)), "Сесія", "Нью-Йорк")
    assert ny is not None
    assert (ny.trades, ny.r_n, ny.small) == (4, 3, True)
    assert ny.score == (abs(ny.impact_r) * confidence(3)).quantize(D("0.01"))


def test_trend_finding_cites_no_trades_and_counts_r() -> None:
    past = tuple(
        PeriodTrades(label=f"w{i}", trades=(trade("2.0", -7 * (3 - i)),)) for i in range(3)
    )
    current = [trade("-1.0") for _ in range(3)] + [trade(None)]
    result = build_insights(inp(current, lookback=past))
    trend = next(f for f in result.all_findings if f.kind == "trend")
    assert trend.evidence_trade_ids == ()
    assert (trend.trades, trend.r_n) == (4, 3)


def test_breakeven_threshold_comes_from_the_input() -> None:
    trades = [trade("-0.15"), trade("-1.0"), trade("1.0")]
    default = build_insights(inp(trades)).execution
    assert default.losers_early.trades == 1  # -0.15 is a loss under the 0.1 default
    wide = build_insights(inp(trades, breakeven_r=D("0.2"))).execution
    assert wide.losers_early.trades == 0  # breakeven under a 0.2 threshold


def test_zero_r_winner_with_mfe_counts_left_r() -> None:
    e = build_insights(inp([trade("0", mfe_r=D("1.0"), win=True)])).execution
    assert e.mfe_left_r == D("1.0")


# --- owner review 2026-12-08: outcome groups, «решта» ----------------------------------------


def _with_exit_reasons(trades: list[InsightTrade]) -> list[InsightTrade]:
    """Every loser exits at SL and every winner at TP: a group defined by the outcome."""
    return [
        trade(
            str(t.r),
            (t.day - MONDAY).days,
            session=t.session,
            symbol=t.symbol,
            exit_reason="sl" if t.r is not None and t.r < 0 else "tp",
        )
        for t in trades
    ]


def test_outcome_groups_are_never_findings() -> None:
    """«SL → win rate 0%» is a tautology: exit reasons stay in the execution analysis only."""
    result = build_insights(inp(_with_exit_reasons(golden_week())))
    assert [f for f in result.all_findings if f.dimension == "exit_reason"] == []
    assert result.execution.losers_full_sl.trades + result.execution.losers_early.trades > 0


def _pool_totals(
    f: Finding, current: list[InsightTrade], lookback: tuple[PeriodTrades, ...]
) -> tuple[int, Decimal]:
    pool = [*current, *(t for p in lookback for t in p.trades)] if f.pooled else current
    return len(pool), sum((t.r for t in pool if t.r is not None), D(0))


def test_group_plus_rest_is_the_scope_total_for_every_group() -> None:
    week = [*golden_week(), trade("-1.0", 1, symbol="USDJPY", session="london")]
    past = tuple(
        PeriodTrades(
            label=f"w{i}",
            trades=tuple(
                [trade("-1.0", -7 * (i + 1), symbol="USDJPY") for _ in range(2)]
                + [trade("1.0", -7 * (i + 1), symbol="EURUSD", session="london")]
            ),
        )
        for i in range(3)
    )
    result = build_insights(inp(week, lookback=past))
    groups = [f for f in result.all_findings if f.rest_trades is not None]
    assert groups
    assert any(f.pooled for f in groups)
    for f in groups:
        assert f.rest_trades is not None
        assert f.rest_sum_r is not None
        trades, sum_r = _pool_totals(f, week, past)
        assert f.trades + f.rest_trades == trades, f.title
        assert f.sum_r + f.rest_sum_r == sum_r, f.title


def test_titles_name_the_rest_as_a_sum_not_a_difference() -> None:
    result = build_insights(inp(golden_week()))
    ny = find(result, "Сесія", "Нью-Йорк")
    assert ny is not None
    assert "проти решти" not in ny.title
    assert ny.rest_trades is not None
    assert ny.rest_sum_r is not None
    assert f"решта угод: {ny.rest_trades}, сума {ny.rest_sum_r:+.2f}R" in ny.title


# --- owner review 2026-12-09: emotion after exit, complements, unknown labels ----------------


def test_emotion_after_exit_is_descriptive_only() -> None:
    week = [
        *(trade("1.0", i, session="london", emotion_after="calm") for i in range(5)),
        *(trade("-1.0", i, session="ny", emotion_after="revenge") for i in range(5)),
    ]
    result = build_insights(inp(week))
    assert [f for f in result.all_findings if f.dimension == "emotion_after"] == []
    after = {f.key_label: f for f in result.emotions_after}
    assert after["Помста"].trades == 5
    assert after["Помста"].sum_r == D("-5.0")
    assert not after["Помста"].focusable


def test_emotion_before_entry_stays_ranked() -> None:
    result = build_insights(inp(golden_week()))
    assert find(result, "Емоція до входу", "Помста") is not None


def test_complementary_groups_keep_the_one_with_more_trades() -> None:
    """Only London and NY traded: NY's «решта» is London. Keep NY (6 trades), drop London (5)."""
    week = [
        *(trade("1.5", i, session="london", symbol="EURUSD") for i in range(5)),
        *(trade("-1.0", i, session="ny", symbol=f"S{i}") for i in range(6)),
    ]
    result = build_insights(inp(week))
    assert find(result, "Сесія", "Нью-Йорк") is not None
    assert find(result, "Сесія", "Лондон") is None


def test_non_complementary_groups_both_stay() -> None:
    week = [
        *(trade("1.5", i, session="london") for i in range(5)),
        *(trade("-1.0", i, session="ny") for i in range(5)),
        *(trade("0.5", i, session="premarket") for i in range(3)),
    ]
    result = build_insights(inp(week))
    assert find(result, "Сесія", "Нью-Йорк") is not None
    assert find(result, "Сесія", "Лондон") is not None


def test_unknown_option_is_never_a_finding_and_is_reported() -> None:
    week = [
        *(trade("-1.0", i, emotion_before="opt_deadbeef") for i in range(5)),
        *(trade("1.0", i, emotion_before="calm") for i in range(5)),
    ]
    result = build_insights(inp(week))
    assert all("інше значення" not in f.title for f in result.all_findings)
    assert all("opt_" not in f.title for f in result.all_findings)
    assert "Емоція до входу: угод зі значенням, якого немає в списку: 5 (не в знахідках)." in (
        result.data_warnings
    )


def test_complements_of_equal_size_keep_only_the_higher_ranked() -> None:
    week = [
        *(trade("1.5", i, session="london", symbol=f"A{i}") for i in range(5)),
        *(trade("-1.0", i, session="ny", symbol=f"B{i}") for i in range(5)),
    ]
    result = build_insights(inp(week))
    sessions = [f for f in result.all_findings if f.dimension == "session"]
    assert len(sessions) == 1


def test_complement_rule_stays_within_one_dimension() -> None:
    """Revenge trades are exactly the non-London trades: the emotion finding stays."""
    week = [
        *(trade("1.5", i, session="london", emotion_before="calm") for i in range(3)),
        *(trade("1.5", i, session="london", emotion_before="fear") for i in range(3)),
        *(trade("-1.0", i, session="ny", emotion_before="revenge") for i in range(3)),
        *(trade("-1.0", i, session="premarket", emotion_before="revenge") for i in range(2)),
    ]
    result = build_insights(inp(week))
    assert find(result, "Сесія", "Лондон") is not None
    assert find(result, "Емоція до входу", "Помста") is not None


# --- owner review 2026-12-09 (call 3/6): execution ids, discipline over the lookback ---------


def test_execution_blocks_carry_their_trade_ids() -> None:
    trades = [
        trade("2.0", mfe_r=D("3.0")),
        trade("1.0", mfe_r=D("2.5")),
        trade("1.0"),
        trade("-1.0"),
        trade("-0.5"),
    ]
    e = build_insights(inp(trades)).execution
    assert e.mfe_trade_ids == (trades[0].id, trades[1].id)
    assert e.losers_full_sl.trade_ids == (trades[3].id,)
    assert e.losers_early.trade_ids == (trades[4].id,)


def test_weekly_discipline_has_the_four_week_violated_sum() -> None:
    week = [
        trade("2.0", violations=("entry_session",)),
        trade("1.0"),
    ]
    past = tuple(
        PeriodTrades(
            label=f"w{i}",
            trades=(trade("-1.5", -7 * (i + 1), violations=("entry_session",)), trade("1.0", -7)),
        )
        for i in range(3)
    )
    d = build_insights(inp(week, lookback=past)).discipline
    assert (d.violated_trades, d.violated_sum_r) == (1, D("2.0"))
    assert d.lookback_violated is not None
    assert (d.lookback_violated.trades, d.lookback_violated.sum_r) == (4, D("-2.5"))


def test_monthly_discipline_has_no_lookback_value() -> None:
    d = build_insights(
        inp([trade("1.0", violations=("entry_session",))], kind="monthly")
    ).discipline
    assert d.lookback_violated is None
