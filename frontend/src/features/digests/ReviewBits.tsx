/** Small shared pieces of the digest review and findings: trade chips, verdict pill, R value. */
import { Link } from 'react-router'
import { Pill } from '@/components/studio/Pill'
import type { Tone } from '@/components/studio/tones'
import { formatR, pnlClass } from '@/features/trades/format'
import { describePath } from '@/features/trades/links'
import { uk } from '@/i18n/uk'
import { cn } from '@/lib/utils'
import type { FocusVerdict } from './reviewTypes'

const t = uk.digests.ai

/** A plain decimal ("-3.21", "+0.5"); anything else (model text) is shown as is. */
const DECIMAL_TEXT = /^[+-]?\d+(\.\d+)?$/

/** «#45» chips linking to each evidence trade's page. */
export function TradeChips({ ids }: { ids: readonly number[] }) {
  if (ids.length === 0) return null
  return (
    <ul className="m-0 flex list-none flex-wrap gap-1.5 p-0">
      {ids.map((id) => (
        <li key={id}>
          <Link
            to={describePath(id)}
            aria-label={t.tradeChipLabel(id)}
            className="num inline-flex rounded-full border border-lavender-ring bg-lavender-soft px-2 py-0.5 text-xs font-semibold text-lavender underline-offset-2 hover:underline"
          >
            {t.tradeChip(id)}
          </Link>
        </li>
      ))}
    </ul>
  )
}

const VERDICT_TONE: Record<FocusVerdict, Tone> = {
  покращилось: 'profit',
  гірше: 'loss',
  'без змін': 'neutral',
  'без угод': 'neutral',
  'не виміряно': 'neutral',
}

/** Backend-measured focus verdict: better = profit tone, worse = loss tone, unchanged = neutral. */
export function VerdictPill({ verdict }: { verdict: FocusVerdict }) {
  return <Pill tone={VERDICT_TONE[verdict] ?? 'neutral'}>{verdict}</Pill>
}

/** Summed R in the RValue style (signed, 2 dp, green/red); a non-decimal string stays as is. */
export function RText({ value, className }: { value: string; className?: string }) {
  if (!DECIMAL_TEXT.test(value)) return <span className={cn('num', className)}>{value}</span>
  return <span className={cn('num', pnlClass(value), className)}>{formatR(value)}</span>
}
