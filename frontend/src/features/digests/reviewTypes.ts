/**
 * Digest AI review types (docs/api.md "## Digest AI review", owner 2026-12-07). Decimals are
 * strings (2 dp); every label is already Ukrainian, no raw keys.
 */
import type { DigestKind } from './types'

export const FINDING_KINDS = ['worked', 'cost', 'discipline', 'execution', 'trend', 'bias', 'emotion'] as const
export type FindingKind = (typeof FINDING_KINDS)[number]

export interface Finding {
  id: string
  kind: FindingKind
  dimension_label: string
  key_label: string
  /** Ukrainian sentence with the numbers. */
  title: string
  trades: number
  r_n: number
  win_rate: string | null
  sum_r: string | null
  avg_r: string | null
  sum_pct: string | null
  impact_r: string
  score: string
  /** «решта»: the same scope and period minus the group (owner 2026-12-08); absent for non-group findings and older data. */
  rest_trades?: number | null
  rest_sum_r?: string | null
  /** 3 ≤ n < 5: «мало даних». */
  small: boolean
  /** Weekly only: counted over the 4-week lookback. */
  pooled: boolean
  /** Consecutive periods (incl. this one) with the same sign. */
  streak: number | null
  evidence_trade_ids: number[]
  focusable: boolean
}

/** Measured by the backend; the AI only repeats it. */
/** «без угод»: the focus group was not traded; «не виміряно»: its dimension no longer exists. */
export type FocusVerdict = 'покращилось' | 'без змін' | 'гірше' | 'без угод' | 'не виміряно'

export interface TradesSumR {
  trades: number
  sum_r: string
}

export interface FocusReview {
  rule: string
  metric: string
  baseline: TradesSumR
  measured: TradesSumR
  verdict: FocusVerdict
}

export interface DisciplineGroup {
  label: string
  trades: number
  sum_r: string
}

export interface DigestInsights {
  scope: { account_id: number | null; label: string }
  kind: DigestKind
  period_label: string
  lookback_label: string
  totals: {
    in_stats: { label: string; trades: number; r_n: number; sum_r: string; win_rate: string | null; sum_pct: string | null }
    with_excluded: { label: string; trades: number; sum_pct: string | null }
  }
  findings: Finding[]
  all_findings: Finding[]
  /** Owner 2026-12-09: outcome-driven, shown only (never ranked, never a focus); absent in older data. */
  emotions_after?: Finding[]
  discipline: {
    violations_count: number
    violated_trades: number
    violated_sum_r: string
    clean_trades: number
    clean_sum_r: string
    top_violation: DisciplineGroup | null
    by_type: (DisciplineGroup & { evidence_trade_ids: number[] })[]
  }
  execution: {
    winners_with_mfe: number
    avg_mfe_r: string | null
    avg_realized_r: string | null
    mfe_left_r: string | null
    losers_full_sl: TradesSumR
    losers_early: TradesSumR
    planned_rr: { trades: number; avg_planned_rr: string | null; avg_realized_r: string | null }
  }
  bias: {
    days_with_bias: number
    days_marked: number
    days_correct: number
    days_wrong: number
    days_mixed: number
    aligned: TradesSumR
    counter: TradesSumR
  }
  trend: {
    periods: { label: string; trades: number; sum_r: string; win_rate: string | null; violations: number; violations_sum_r: string }[]
    streaks: { label: string; periods: number }[]
  }
  /** Monthly only: its weeks. */
  weeks: { label: string; trades: number; sum_r: string; violations: number }[] | null
  previous_focus: FocusReview | null
  data_warnings: string[]
}

export interface ReviewItem {
  claim: string
  evidence_trade_ids: number[]
  numbers: string[]
}

export interface DigestReviewAnswer {
  headline: string
  worked: ReviewItem[]
  cost_me: ReviewItem[]
  discipline: { violations_count: number; r_cost: string | null; top_violation: string | null }
  emotions: ReviewItem[]
  last_focus_review: { focus: string; measured_result: string; verdict: FocusVerdict } | null
  next_focus: { finding_id: string; rule: string; metric: string } | null
  data_warnings: string[]
}

export interface AiReview {
  status: 'ok' | 'failed_grounding' | 'failed_schema'
  answer: DigestReviewAnswer | null
  problems: string[]
  /** Soft-limit fixes made by the backend (owner 2026-12-08); absent in older reviews. */
  fixups?: string[]
  /** Backend R of violated trades: this period and (weekly) the 4-week lookback (owner 2026-12-09); absent in older reviews. */
  discipline_sum_r?: { period: string; lookback: string | null }
  next_focus: {
    rule: string
    metric: string
    finding_id: string
    definition: { dimension: string; key: string | number | boolean; label: string }
    baseline: TradesSumR
  } | null
  model: string | null
  created_at: string
}
