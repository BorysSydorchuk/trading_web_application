import { formatPct } from '@/features/dashboard/format'
import { pnlClass } from '@/features/trades/format'
import { uk } from '@/i18n/uk'
import { cn } from '@/lib/utils'
import type { AccountPctBlock } from './types'

const t = uk.digests.accountPct

/**
 * «Усі рахунки»: the accounts' P&L as the sum of every trade's % of its own account (the «Головна»
 * rule, owner 2026-12-03: never % of the summed sizes, never an average). Hidden for one account.
 */
export function AccountPctLine({ block }: { block: AccountPctBlock | undefined }) {
  if (!block || block.accounts < 2) return null
  const pct = block.sum_pct ?? null
  return (
    <div data-testid="digest-account-pct" className="flex flex-col gap-0.5 text-sm">
      <p className="flex flex-wrap gap-x-4">
        <span className="text-ink-muted">{t.title}:</span>
        <span>
          {t.sum}{' '}
          <span data-testid="digest-pct-sum" className={cn('num font-semibold', pct !== null && pnlClass(pct))}>
            {pct === null ? uk.common.empty : formatPct(pct)}
          </span>
        </span>
      </p>
      <p className="text-xs text-ink-muted">{t.hint}</p>
    </div>
  )
}
