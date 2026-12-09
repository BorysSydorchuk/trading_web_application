/** The AI review answer (docs/api.md "Digest AI review"): headline, worked / cost, discipline, focus. */
import type { ReactNode } from 'react'
import { Pill } from '@/components/studio/Pill'
import { uk } from '@/i18n/uk'
import { cn } from '@/lib/utils'
import { RText, TradeChips, VerdictPill } from './ReviewBits'
import type { AiReview, DigestReviewAnswer, ReviewItem } from './reviewTypes'
import type { DigestKind } from './types'

const t = uk.digests.ai

type DisciplineSumR = AiReview['discipline_sum_r']

export function ReviewAnswerView({
  answer,
  kind,
  disciplineSumR,
}: {
  answer: DigestReviewAnswer
  kind: DigestKind
  disciplineSumR?: DisciplineSumR
}) {
  return (
    <div className="flex flex-col gap-4">
      <p className="m-0 max-w-prose text-base leading-snug font-semibold text-ink">{answer.headline}</p>
      <div className="grid gap-3 md:grid-cols-2">
        <ItemsCard id="digest-ai-worked" title={t.worked} items={answer.worked} />
        <ItemsCard id="digest-ai-cost" title={t.costMe} items={answer.cost_me} />
      </div>
      <DisciplineStrip discipline={answer.discipline} sumR={disciplineSumR} kind={kind} />
      {answer.emotions.length > 0 && <ItemsCard id="digest-ai-emotions" title={t.emotions} items={answer.emotions} />}
      <FocusCard answer={answer} kind={kind} />
      <WarningLines lines={answer.data_warnings} />
    </div>
  )
}

function ItemsCard({ id, title, items }: { id: string; title: string; items: readonly ReviewItem[] }) {
  return (
    <section aria-labelledby={id} className="flex flex-col gap-2 rounded-xl border border-line bg-surface p-4">
      <h3 id={id} className="type-card-title m-0 text-ink">{title}</h3>
      {items.length === 0 ? (
        <p className="m-0 text-sm text-ink-muted">{t.nothingListed}</p>
      ) : (
        <ul className="m-0 flex list-none flex-col gap-3 p-0">
          {items.map((item, index) => (
            <ReviewItemRow key={`${index}-${item.claim}`} item={item} />
          ))}
        </ul>
      )}
    </section>
  )
}

function ReviewItemRow({ item }: { item: ReviewItem }) {
  return (
    <li className="flex flex-col gap-1.5">
      <p className="m-0 text-sm leading-relaxed text-ink">{item.claim}</p>
      {item.numbers.length > 0 && (
        <ul aria-label={t.numbers} className="m-0 flex list-none flex-wrap gap-1.5 p-0">
          {item.numbers.map((number, index) => (
            <li key={`${index}-${number}`}>
              <Pill mono>{number}</Pill>
            </li>
          ))}
        </ul>
      )}
      <TradeChips ids={item.evidence_trade_ids} />
    </li>
  )
}

function DisciplineStrip({
  discipline,
  sumR,
  kind,
}: {
  discipline: DigestReviewAnswer['discipline']
  sumR?: DisciplineSumR
  kind: DigestKind
}) {
  return (
    <section
      aria-label={t.discipline}
      className="flex flex-wrap items-center gap-x-6 gap-y-1 rounded-xl border border-line bg-surface px-4 py-2.5 text-sm"
    >
      <span className="type-card-title text-ink">{t.discipline}</span>
      <StripValue label={t.violations}>
        <span className="num font-semibold text-ink">{discipline.violations_count}</span>
      </StripValue>
      {sumR ? (
        <StripValue label={t.rCost}>
          <span data-testid="discipline-cost" className="flex items-baseline gap-1.5">
            <span className="text-xs text-ink-muted">{t.costPeriod[kind] ?? kind}</span>
            <RText value={sumR.period} className="font-semibold" />
            {sumR.lookback !== null && (
              <>
                <span className="text-xs text-ink-muted">· {t.costLookback}</span>
                <RText value={sumR.lookback} className="font-semibold" />
              </>
            )}
          </span>
        </StripValue>
      ) : (
        discipline.r_cost !== null && (
          <StripValue label={t.rCost}>
            <RText value={discipline.r_cost} className="font-semibold" />
          </StripValue>
        )
      )}
      {discipline.top_violation !== null && (
        <StripValue label={t.topViolation}>
          <span className="text-ink">{discipline.top_violation}</span>
        </StripValue>
      )}
    </section>
  )
}

function StripValue({ label, children }: { label: string; children: ReactNode }) {
  return (
    <span className="flex items-baseline gap-1.5">
      <span className="text-xs text-ink-muted">{label}</span>
      {children}
    </span>
  )
}

function FocusCard({ answer, kind }: { answer: DigestReviewAnswer; kind: DigestKind }) {
  const { next_focus: next, last_focus_review: last } = answer
  if (next === null && last === null) return null
  return (
    <section
      aria-labelledby="digest-ai-focus"
      className="flex flex-col gap-2 rounded-xl border border-lavender-ring bg-lavender-soft p-4"
    >
      <h3 id="digest-ai-focus" className="type-card-title m-0 text-lavender">{t.focusNext[kind]}</h3>
      {next !== null && (
        <div className="flex flex-col gap-1">
          <p className="m-0 text-sm font-semibold text-ink">{next.rule}</p>
          <p className="m-0 text-sm text-ink">
            <span className="text-ink-muted">{t.focusMetric}</span> {next.metric}
          </p>
        </div>
      )}
      {last !== null && (
        <div className={cn('flex flex-col gap-1', next !== null && 'border-t border-lavender-ring pt-2')}>
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs text-ink-muted">{t.lastFocus}</span>
            <VerdictPill verdict={last.verdict} />
          </div>
          <p className="m-0 text-sm text-ink">{last.focus}</p>
          <p className="m-0 text-sm text-ink">{last.measured_result}</p>
        </div>
      )}
    </section>
  )
}

/** Data caveats as calm muted lines (no warning colour: they are notes, not errors). */
export function WarningLines({ lines, label = t.warnings }: { lines: readonly string[]; label?: string }) {
  if (lines.length === 0) return null
  return (
    <ul aria-label={label} className="m-0 flex list-none flex-col gap-0.5 p-0 text-xs text-ink-muted">
      {lines.map((line, index) => (
        <li key={`${index}-${line}`}>{line}</li>
      ))}
    </ul>
  )
}
