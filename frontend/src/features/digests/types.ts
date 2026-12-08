/** Digests API types (docs/api.md "## M6", backend/tests/test_digests_api.py). Decimals are strings. */
import type { AiReview } from './reviewTypes'

export const DIGEST_KINDS = ['weekly', 'monthly'] as const
export type DigestKind = (typeof DIGEST_KINDS)[number]

export function isDigestKind(value: string | null | undefined): value is DigestKind {
  return value != null && (DIGEST_KINDS as readonly string[]).includes(value)
}

/** One row of `GET /api/digests?kind=`; a virtual row (no digest yet) has `id: null`. */
export interface DigestListItem {
  id: number | null
  kind: DigestKind
  period_start: string
  period_end: string
  generated_at: string | null
  trades: number
  net_pnl_pct: string | null
  total_r: string | null
  win_rate: string | null
  reviewed: boolean
  /** UTC ISO or null. */
  reviewed_at: string | null
  /** The period is closed and its digest was not opened yet (owner 2026-12-01). */
  unviewed: boolean
}

export type Deviation = 'worse' | 'better' | null

export interface MetricValue {
  /** Counts are numbers, the rest 4 dp strings; null when undefined. */
  value: string | number | null
  norm_mean: string | null
  norm_sd: string | null
  deviation: Deviation
  /** `total_r` only: trades with an R multiple. */
  n?: number
}

/** Shown rows: % / R / counts only; the snapshot's money metrics are not shown (PM 2026-12-01). */
export const METRIC_NAMES = [
  'trades',
  'wins',
  'losses',
  'breakeven',
  'net_pnl_pct',
  'win_rate',
  'total_r',
  'avg_win_r',
  'avg_loss_r',
  'expectancy_r',
  'profit_factor',
  'max_drawdown_pct',
  'violations',
] as const
export type MetricName = (typeof METRIC_NAMES)[number]

export interface TradeRef {
  trade_id: number
  symbol: string
  /** % of the trade's own account size. */
  pnl_pct: string | null
  r_multiple: string | null
  close_time: string
}

export interface MetricBlock {
  norm_available: boolean
  metrics: Partial<Record<MetricName, MetricValue>>
  best_trade: TradeRef | null
  worst_trade: TradeRef | null
}

export interface AccountMetricBlock extends MetricBlock {
  account_id: number
  account_name: string
}

/** A `matrix` breakdown key is a pair (e.g. `[h1, h4]`, either part may be null). */
export type GroupKey = string | number | boolean | null | readonly (string | null)[]

export interface BreakdownGroup {
  key: GroupKey
  trades: number
  total_r: string
  /** Trades with R; absent in older digests. */
  r_n?: number
  win_rate: string | null
}

/** M8-04..08; a snapshot entry without `kind` (older digests) is a `field` breakdown. */
export type BreakdownKind = 'field' | 'combination' | 'matrix'

export interface Breakdown {
  kind?: BreakdownKind
  groups: BreakdownGroup[]
  coverage: { filled: number; total: number }
}

export interface RuleLine {
  rule_key: string
  violations: number
  trades: number
  /** Summed R of the trades that have one (`r_n`); absent in older digests. */
  total_r?: string
  r_n?: number
}

export interface RulesSection {
  rules: RuleLine[]
  violated_trades: number
  violated_total_r?: string
  violated_r_n?: number
}

export interface BiasSide {
  trades: number
  total_r: string
  r_n?: number
}

export interface BiasScope {
  accuracy: { value: string | null; marked: number; total: number }
  aligned: BiasSide
  counter: BiasSide
}

export const BIAS_SCOPES = ['daily', 'weekly', 'monthly'] as const
export type BiasScopeName = (typeof BIAS_SCOPES)[number]

export interface EquityPoint {
  time: string
  cum_pnl: string
  /** Running % (sum of the trades' % of their own account); absent in older digests. */
  cum_pct?: string | null
}

export interface RBucket {
  lower: string
  upper: string
  count: number
}

export interface HeatCell {
  weekday: number
  hour: number
  trades: number
  /** Summed R; null = no trade with R; absent in older digests. */
  total_r?: string | null
}

export interface DigestCharts {
  equity: { combined: EquityPoint[]; by_account: { account_id: number; points: EquityPoint[] }[] }
  r_distribution: RBucket[]
  /** Absent in digests saved before 2026-11-23 until they are recomputed. */
  r_exactly_minus_one?: number
  hour_heatmap: HeatCell[]
}

export interface DigestSnapshot {
  combined: MetricBlock
  by_account: AccountMetricBlock[]
  breakdowns: Record<string, Breakdown>
  rules: RulesSection
  bias: Partial<Record<BiasScopeName, BiasScope>>
  charts: DigestCharts
  trade_ids: number[]
  /** M8-01; absent in snapshots generated before M8-01. */
  excluded?: ExcludedBlock
  /** The accounts' P&L % (sum of the trades' %); absent in older snapshots (until «Оновити»). */
  account_pct?: AccountPctBlock
  /** M8-16; absent in snapshots generated before M8-16. */
  excursions?: ExcursionsBlock
}

/** M8-16: MFE of winners / losers (R strings, 4 dp) over trades with a final MFE. */
export interface ExcursionsBlock {
  n_winners: number
  n_losers: number
  winners_avg_mfe_r: string | null
  losers_avg_mfe_r: string | null
  losers_reached_1r: number
  /** Percent of losers, e.g. "50.0000". */
  losers_reached_1r_share: string | null
}

/** The accounts' real P&L (excluded included) as the sum of the trades' % (the «Головна»
 *  rule); null without a usable size. */
export interface AccountPctBlock {
  accounts: number
  /** Absent in snapshots made before 2026-12-03 (until recomputed). */
  sum_pct?: string | null
}

/** M8-01 «Виключені угоди» (shown in % and R only). */
export interface ExcludedBlock {
  trades: number
  /** account_net_pnl in % (sum of the trades' %, 4 dp); null without a size; absent in older snapshots. */
  account_net_pnl_pct?: string | null
  items: ExcludedTradeItem[]
}

export interface ExcludedTradeItem {
  trade_id: number
  account_id: number
  account_name: string | null
  symbol: string
  close_time: string
  /** % of the trade's own account and R; absent in older digests. */
  pnl_pct?: string | null
  r_multiple?: string | null
  reason: string
}

export interface Digest {
  id: number
  kind: DigestKind
  period_start: string
  period_end: string
  generated_at: string | null
  what_worked: string | null
  what_to_fix: string | null
  focus_next: string | null
  ai_summary: string | null
  /** M8-01b: ISO UTC; the numbers changed after the summary was written (null = current). */
  ai_summary_stale_at?: string | null
  /** The saved summary holds currency amounts: never shown as a normal one. */
  ai_summary_has_money: boolean
  /** Digest AI review (owner 2026-12-07); null until generated. Old `ai_summary` shows only while null. */
  ai_review: AiReview | null
  reviewed: boolean
  /** UTC ISO or null. */
  reviewed_at: string | null
  /** UTC ISO of the first opening after the period closed, or null. */
  viewed_at: string | null
  next_bias_note_id: number | null
  metrics: DigestSnapshot
}

export const REVIEW_FIELDS = ['what_worked', 'what_to_fix', 'focus_next'] as const
export type ReviewField = (typeof REVIEW_FIELDS)[number]
export type ReviewInput = Record<ReviewField, string>

/** Server limit per review text (docs/api.md PATCH). */
export const REVIEW_MAX_LENGTH = 10_000
