import { formatR, pnlClass } from '@/features/trades/format'
import { uk } from '@/i18n/uk'

interface RValueProps {
  /** Summed R; absent in some older digests. */
  total: string | undefined
  /** Trades with R; undefined = an older digest that did not count them. */
  n: number | undefined
  trades: number
}

/** Summed R of a group: «—» without any trade with R, «(за n/N угод)» when some have none. */
export function RValue({ total, n, trades }: RValueProps) {
  if (total === undefined || n === 0) return <span>{uk.common.empty}</span>
  return (
    <span>
      <span className={pnlClass(total)}>{formatR(total)}</span>
      {n !== undefined && n < trades && <span className="ml-1 text-xs font-normal text-ink-muted">({uk.digests.blocks.rOf(n, trades)})</span>}
    </span>
  )
}
