import { formatPct } from '@/features/dashboard/format'
import { uk } from '@/i18n/uk'
import { decimalSign } from '@/lib/decimal'
import { cn } from '@/lib/utils'
import type { EquityPoint } from '../types'
import { ChartEmpty } from './ChartEmpty'
import { linearScale } from './scale'

const c = uk.digests.charts
const WIDTH = 320
const HEIGHT = 120
const PAD = 6

/**
 * Running P&L in % after each trade of the period (plain SVG, DECISIONS: no chart library): one
 * account in % of its size, all accounts as the running sum of the trades' % (owner 2026-12-03).
 * The API curve already starts with a 0 point at the period start, so it is drawn as given
 * and the trade count is the points after that origin.
 * Floats are used only for the geometry; the shown total is the API string.
 */
interface EquityChartProps {
  title: string
  points: readonly EquityPoint[]
}

export function EquityChart({ title, points }: EquityChartProps) {
  if (points.length <= 1) return <ChartEmpty title={title} />
  // A digest saved before 2026-12-01 has no % points until «Оновити»; null = an account without a size.
  if (points.some((p) => p.cum_pct === undefined)) return <ChartEmpty title={title} text={c.equityOutdated} />
  const pcts = points.flatMap((p) => (p.cum_pct == null ? [] : [p.cum_pct]))
  if (pcts.length < points.length) return <ChartEmpty title={title} text={c.equityNoSize} />
  const values = pcts.map(Number)
  const y = linearScale(Math.min(...values), Math.max(...values), HEIGHT - PAD, PAD)
  const x = (i: number) => PAD + (i / (values.length - 1)) * (WIDTH - 2 * PAD)
  const path = values.map((v, i) => `${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(' ')
  const last = pcts[pcts.length - 1] ?? '0'
  const sign = decimalSign(last)
  const end = formatPct(last)
  return (
    <figure className="flex flex-col gap-2 rounded-card border border-line bg-card p-4">
      <figcaption className="flex items-baseline justify-between gap-2 text-xs">
        <span className="font-display text-sm font-extrabold text-ink">{title}</span>
        <span className="num text-ink-muted">{c.equityEnd(end)}</span>
      </figcaption>
      <svg role="img" aria-label={c.equitySummary(title, end, points.length - 1)} viewBox={`0 0 ${WIDTH} ${HEIGHT}`} className="h-32 w-full">
        <line x1={PAD} x2={WIDTH - PAD} y1={y(0)} y2={y(0)} className="stroke-faint" strokeWidth={0.75} strokeDasharray="3 3" />
        <polyline
          data-testid="equity-line"
          points={path}
          fill="none"
          strokeWidth={2}
          strokeLinejoin="round"
          strokeLinecap="round"
          className={cn(sign > 0 ? 'stroke-profit-strong' : sign < 0 ? 'stroke-loss-strong' : 'stroke-faint')}
        />
      </svg>
    </figure>
  )
}
