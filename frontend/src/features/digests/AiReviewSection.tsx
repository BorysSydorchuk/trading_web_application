import { AlertCircle, Info, Loader2, Sparkles } from 'lucide-react'
import { toast } from 'sonner'
import { isApiError } from '@/api/client'
import { Button } from '@/components/ui/button'
import { ModelPicker } from '@/features/ai/ModelPicker'
import { useOneOffModel } from '@/features/ai/models'
import { uk } from '@/i18n/uk'
import { errorText } from '@/lib/errors'
import { formatShortDateTimeBrussels } from '@/lib/time'
import { cn } from '@/lib/utils'
import { useDigestAiReview } from './api'
import { ReviewAnswerView, WarningLines } from './ReviewAnswerView'
import type { AiReview } from './reviewTypes'
import type { Digest } from './types'

const t = uk.digests.ai

/** Transient AI failures reuse the shared texts; the form-oriented ones get review-specific wording. */
const SHARED_AI_KINDS = new Set(['auth', 'rate_limit', 'overloaded', 'timeout', 'connection', 'api', 'model_not_found'])

const STATUS_NOTE = 'm-0 flex w-fit items-center gap-1.5 rounded-full border border-warning-border bg-warning-soft px-2.5 py-0.5 text-xs font-semibold text-warning'

/** Readable Ukrainian text for a failed review call (docs/api.md: ai_not_configured / ai_error / no_trades). */
function aiReviewErrorText(error: unknown): string {
  if (!isApiError(error)) return errorText(error)
  if (error.code === 'ai_not_configured') return t.notConfigured
  if (error.code === 'no_trades') return t.noTrades
  if (error.code !== 'ai_error') return errorText(error)
  const kind = error.details?.kind
  if (typeof kind === 'string' && SHARED_AI_KINDS.has(kind)) return errorText(error)
  if (kind === 'refusal') return t.refusal
  if (kind === 'invalid_output') return t.invalidOutput
  return t.error
}

/**
 * «Огляд ШІ» (owner 2026-12-07): always visible on a created digest; the Claude call runs only on
 * button press. Shows the new review, or the old `ai_summary` text read-only while there is none.
 */
export function AiReviewSection({ digest }: { digest: Digest }) {
  const review = useDigestAiReview()
  const pick = useOneOffModel('digest_summary')
  // `?? null`: a digest answer from before the migration has no `ai_review` key.
  const hasContent = (digest.ai_review ?? null) !== null || Boolean(digest.ai_summary)

  function run() {
    review.mutate({ digest, model: pick.model }, {
      onError: (error) => {
        const id = isApiError(error) ? `digest-ai:${error.code}` : 'digest-ai:unknown'
        toast.error(aiReviewErrorText(error), { id })
      },
    })
  }

  return (
    <section aria-labelledby="digest-ai" className="flex flex-col gap-3 rounded-card border border-line bg-card p-5">
      <div className="flex flex-wrap items-center gap-2">
        <h2 id="digest-ai" className="type-card-title m-0 flex items-center gap-1.5 text-ink">
          <Sparkles className="size-4 text-ai" aria-hidden />
          {uk.digests.page.aiSummary}
        </h2>
        <div className="ml-auto">
          <ModelPicker {...pick} disabled={review.isPending} />
        </div>
        <Button type="button" variant="outline" size="sm" onClick={run} disabled={review.isPending}>
          {review.isPending ? <Loader2 className="animate-spin motion-reduce:animate-none" aria-hidden /> : <Sparkles aria-hidden />}
          {review.isPending ? t.generating : hasContent ? t.refresh : t.generate}
        </Button>
      </div>
      {hasContent && digest.ai_summary_stale_at && (
        <p role="status" className={STATUS_NOTE}>
          <AlertCircle className="size-3.5 shrink-0" aria-hidden />
          {t.stale(formatShortDateTimeBrussels(digest.ai_summary_stale_at))}
        </p>
      )}
      <ReviewBody digest={digest} />
      {review.isError && <AiReviewErrorNote error={review.error} />}
    </section>
  )
}

function ReviewBody({ digest }: { digest: Digest }) {
  const aiReview = digest.ai_review ?? null
  if (aiReview !== null) {
    if (aiReview.status !== 'ok' || aiReview.answer === null) return <FailedReview review={aiReview} />
    return <ReviewAnswerView answer={aiReview.answer} kind={digest.kind} disciplineSumR={aiReview.discipline_sum_r} />
  }
  if (!digest.ai_summary) return <p className="m-0 text-sm text-ink-muted">{t.empty}</p>
  if (digest.ai_summary_has_money) return <MoneySummary text={digest.ai_summary} />
  return (
    <div className="flex flex-col gap-1.5">
      <p className="m-0 text-xs text-ink-muted">{t.legacy}</p>
      <p className="m-0 max-w-prose text-sm leading-relaxed whitespace-pre-line text-ink">{digest.ai_summary}</p>
    </div>
  )
}

/** The answer failed the backend check (format or grounding) twice: not shown; the deterministic findings open below. */
function FailedReview({ review }: { review: AiReview }) {
  return (
    <div className="flex flex-col gap-1.5">
      <p role="status" className={STATUS_NOTE}>
        <AlertCircle className="size-3.5 shrink-0" aria-hidden />
        {t.failed}
      </p>
      <p className="m-0 max-w-prose text-sm text-ink-muted">{t.failedHint}</p>
      {review.problems.length > 0 && (
        <div className="flex flex-col gap-0.5">
          <p className="m-0 text-xs text-ink-muted">{t.problems}:</p>
          <WarningLines lines={review.problems} label={t.problems} />
        </div>
      )}
    </div>
  )
}

/** An old summary with currency amounts (owner 2026-12-01: % and R only): marked, text folded; «Оновити» replaces it. */
function MoneySummary({ text }: { text: string }) {
  return (
    <div className="flex flex-col gap-2">
      <p role="status" className={STATUS_NOTE}>
        <AlertCircle className="size-3.5 shrink-0" aria-hidden />
        {t.money}
      </p>
      <details className="text-sm text-ink-muted">
        <summary className="w-fit cursor-pointer text-xs">{t.moneyShow}</summary>
        <p className="mt-1 max-w-prose leading-relaxed whitespace-pre-line">{text}</p>
      </details>
    </div>
  )
}

function AiReviewErrorNote({ error }: { error: unknown }) {
  // The key is simply not set: a calm note, the digest itself works without the review.
  const notConfigured = isApiError(error) && error.code === 'ai_not_configured'
  const Icon = notConfigured ? Info : AlertCircle
  return (
    <p
      role="alert"
      className={cn(
        'm-0 flex max-w-prose items-start gap-1.5 text-xs',
        notConfigured ? 'text-ink-muted' : 'text-destructive',
      )}
    >
      <Icon className="mt-px size-3.5 shrink-0" aria-hidden />
      <span>{aiReviewErrorText(error)}</span>
    </p>
  )
}
