/**
 * «Усі знахідки» (owner 2026-12-07): the deterministic findings of `GET /digests/{id}/insights`,
 * always available without AI, per account scope. Collapsed unless the AI review failed its check.
 */
import { useState } from 'react'
import { Pill } from '@/components/studio/Pill'
import { SegmentedControl } from '@/components/studio/SegmentedControl'
import { uk } from '@/i18n/uk'
import { useDigestInsights } from './api'
import { WarningLines } from './ReviewAnswerView'
import { RText, TradeChips, VerdictPill } from './ReviewBits'
import type { DigestInsights, Finding, FocusReview, TradesSumR } from './reviewTypes'
import { LoadErrorNote, LoadingNote } from './StateViews'
import type { Digest } from './types'

const t = uk.digests.insights
const ALL = 'all'

interface FindingsSectionProps {
  digest: Digest
  /** Opens the list (the AI review failed grounding); the user can still fold it. */
  forceOpen: boolean
}

export function FindingsSection({ digest, forceOpen }: FindingsSectionProps) {
  const [scope, setScope] = useState(ALL)
  const accountId = scope === ALL ? null : Number(scope)
  const insights = useDigestInsights(digest.id, accountId)
  const accounts = digest.metrics.by_account
  const options = [
    { value: ALL, label: t.allAccounts },
    ...accounts.map((block) => ({ value: String(block.account_id), label: block.account_name })),
  ]

  return (
    <section aria-labelledby="digest-findings" className="flex flex-col gap-3 rounded-card border border-line bg-card p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 id="digest-findings" className="type-card-title m-0 text-ink">{t.title}</h2>
        <span className="text-xs text-ink-muted">{t.hint}</span>
        {accounts.length > 1 && (
          <SegmentedControl className="ml-auto" label={t.scope} value={scope} options={options} onChange={setScope} />
        )}
      </div>
      {insights.data === undefined ? (
        insights.isPending ? (
          <LoadingNote text={t.loading} />
        ) : (
          <LoadErrorNote text={t.loadError} error={insights.error} onRetry={() => void insights.refetch()} busy={insights.isFetching} />
        )
      ) : (
        <InsightsBody insights={insights.data} forceOpen={forceOpen} />
      )}
    </section>
  )
}

function InsightsBody({ insights, forceOpen }: { insights: DigestInsights; forceOpen: boolean }) {
  // null = the user has not folded/unfolded it yet: follow `forceOpen`.
  const [userOpen, setUserOpen] = useState<boolean | null>(null)
  const findings = insights.all_findings
  return (
    <div className="flex flex-col gap-3">
      {insights.previous_focus && <PreviousFocus focus={insights.previous_focus} />}
      {findings.length === 0 ? (
        <p className="m-0 text-sm text-ink-muted">{t.empty}</p>
      ) : (
        <details open={userOpen ?? forceOpen} onToggle={(event) => setUserOpen(event.currentTarget.open)}>
          <summary className="w-fit cursor-pointer text-sm font-semibold text-ink">{t.count(findings.length)}</summary>
          <ul className="m-0 mt-2 flex list-none flex-col divide-y divide-line p-0">
            {findings.map((finding) => (
              <FindingRow key={finding.id} finding={finding} lookbackLabel={insights.lookback_label} />
            ))}
          </ul>
        </details>
      )}
      <EmotionsAfter findings={insights.emotions_after ?? []} />
      <WarningLines lines={insights.data_warnings} />
    </div>
  )
}

/** Emotion after exit: descriptive groups only (outcome-driven, never ranked). */
function EmotionsAfter({ findings }: { findings: Finding[] }) {
  if (findings.length === 0) return null
  return (
    <section aria-labelledby="digest-emotions-after" className="flex flex-col gap-1">
      <h3 id="digest-emotions-after" className="m-0 text-sm font-semibold text-ink">
        {t.emotionsAfter} <span className="text-xs font-normal text-ink-muted">({t.emotionsAfterHint})</span>
      </h3>
      <ul className="m-0 flex list-none flex-col gap-1 p-0">
        {findings.map((finding) => (
          <li key={finding.key_label} className="text-sm text-ink-muted">
            {finding.title}
          </li>
        ))}
      </ul>
    </section>
  )
}

function FindingRow({ finding, lookbackLabel }: { finding: Finding; lookbackLabel: string }) {
  return (
    <li
      data-testid="digest-finding"
      data-small={finding.small || undefined}
      className={`flex flex-col gap-1.5 py-2.5${finding.small ? ' opacity-70' : ''}`}
    >
      <div className="flex flex-wrap items-start gap-x-3 gap-y-1">
        <p className={`m-0 min-w-0 flex-1 text-sm leading-relaxed ${finding.small ? 'text-ink-muted' : 'text-ink'}`}>
          {finding.title}
        </p>
        <span className="num ml-auto flex items-baseline gap-2 text-right text-xs text-ink-muted">
          {t.groupSize(finding.trades)}
          {finding.sum_r !== null && <RText value={finding.sum_r} className="text-sm font-semibold" />}
        </span>
      </div>
      <div className="flex flex-wrap items-center gap-1.5">
        <Pill>{t.kinds[finding.kind] ?? finding.kind}</Pill>
        {finding.small && <Pill className="text-ink-muted">{t.small}</Pill>}
        {finding.pooled && <Pill tone="accent">{lookbackLabel}</Pill>}
        {finding.streak !== null && finding.streak >= 2 && (
          <span className="text-xs text-ink-muted">{t.streak(finding.streak)}</span>
        )}
      </div>
      <TradeChips ids={finding.evidence_trade_ids} />
    </li>
  )
}

function focusSide(side: TradesSumR) {
  return (
    <span className="num">
      {t.sideTrades(side.trades)} <RText value={side.sum_r} />
    </span>
  )
}

/** Last period's focus, measured by the backend (no AI): rule, metric, before/after and the verdict. */
function PreviousFocus({ focus }: { focus: FocusReview }) {
  return (
    <section aria-labelledby="digest-previous-focus" className="flex flex-col gap-1 rounded-xl border border-lavender-ring bg-lavender-soft p-4">
      <div className="flex flex-wrap items-center gap-2">
        <h3 id="digest-previous-focus" className="type-card-title m-0 text-lavender">{t.previousFocus}</h3>
        <VerdictPill verdict={focus.verdict} />
      </div>
      <p className="m-0 text-sm font-semibold text-ink">{focus.rule}</p>
      <p className="m-0 text-sm text-ink">{focus.metric}</p>
      <p className="m-0 flex flex-wrap gap-x-4 text-xs text-ink-muted">
        <span>{t.baseline}: {focusSide(focus.baseline)}</span>
        <span>{t.measured}: {focusSide(focus.measured)}</span>
      </p>
    </section>
  )
}
