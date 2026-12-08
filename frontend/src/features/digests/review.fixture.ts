/** Test fixtures in the docs/api.md "Digest AI review" shapes. Tests only. */
import type { AiReview, DigestInsights, DigestReviewAnswer, Finding } from './reviewTypes'

export function fixtureFinding(overrides: Partial<Finding> = {}): Finding {
  return {
    id: 'f1',
    kind: 'cost',
    dimension_label: 'Сесія',
    key_label: 'Нью-Йорк',
    title: 'Нью-Йорк: 6 угод, −3.20R проти решти.',
    trades: 6,
    r_n: 6,
    win_rate: '16.67',
    sum_r: '-3.20',
    avg_r: '-0.53',
    sum_pct: '-1.60',
    impact_r: '-3.21',
    score: '2.01',
    small: false,
    pooled: false,
    streak: null,
    evidence_trade_ids: [45, 46],
    focusable: true,
    ...overrides,
  }
}

export function fixtureInsights(overrides: Partial<DigestInsights> = {}): DigestInsights {
  return {
    scope: { account_id: null, label: 'Усі рахунки' },
    kind: 'weekly',
    period_label: '09.11–15.11.2026',
    lookback_label: 'за 4 тижні',
    totals: {
      in_stats: { label: 'у статистиці', trades: 4, r_n: 3, sum_r: '3.50', win_rate: '25.00', sum_pct: '-1.21' },
      with_excluded: { label: 'з виключеними', trades: 4, sum_pct: '-1.21' },
    },
    findings: [],
    all_findings: [],
    discipline: {
      violations_count: 0,
      violated_trades: 0,
      violated_sum_r: '0.00',
      clean_trades: 4,
      clean_sum_r: '3.50',
      top_violation: null,
      by_type: [],
    },
    execution: {
      winners_with_mfe: 0,
      avg_mfe_r: null,
      avg_realized_r: null,
      mfe_left_r: null,
      losers_full_sl: { trades: 0, sum_r: '0.00' },
      losers_early: { trades: 0, sum_r: '0.00' },
      planned_rr: { trades: 0, avg_planned_rr: null, avg_realized_r: null },
    },
    bias: {
      days_with_bias: 0,
      days_marked: 0,
      days_correct: 0,
      days_wrong: 0,
      days_mixed: 0,
      aligned: { trades: 0, sum_r: '0.00' },
      counter: { trades: 0, sum_r: '0.00' },
    },
    trend: { periods: [], streaks: [] },
    weeks: null,
    previous_focus: null,
    data_warnings: [],
    ...overrides,
  }
}

export function fixtureAnswer(overrides: Partial<DigestReviewAnswer> = {}): DigestReviewAnswer {
  return {
    headline: 'Тиждень у плюсі завдяки Лондону, Нью-Йорк забрав 3.2R.',
    worked: [{ claim: 'Лондон дав основний результат.', evidence_trade_ids: [41], numbers: ['+5.00R', '4 угоди'] }],
    cost_me: [{ claim: 'Входи в Нью-Йорку коштували найбільше.', evidence_trade_ids: [45, 46], numbers: ['−3.20R'] }],
    discipline: { violations_count: 2, r_cost: '-1.50', top_violation: 'Вхід без QM' },
    emotions: [],
    last_focus_review: { focus: 'Не торгувати після 15:00', measured_result: '1 угода, −0.50R проти 3 угод, −2.00R', verdict: 'покращилось' },
    next_focus: { finding_id: 'f1', rule: 'Не входити в Нью-Йорку без QM', metric: 'Сума R угод Нью-Йорка без QM' },
    data_warnings: ['2 угоди без R не враховано.'],
    ...overrides,
  }
}

export function fixtureAiReview(overrides: Partial<AiReview> = {}): AiReview {
  return {
    status: 'ok',
    answer: fixtureAnswer(),
    problems: [],
    next_focus: {
      rule: 'Не входити в Нью-Йорку без QM',
      metric: 'Сума R угод Нью-Йорка без QM',
      finding_id: 'f1',
      definition: { dimension: 'session', key: 'ny', label: 'Сесія: Нью-Йорк' },
      baseline: { trades: 6, sum_r: '-3.20' },
    },
    model: 'claude-opus-5-5',
    created_at: '2026-11-16T09:00:00Z',
    ...overrides,
  }
}
