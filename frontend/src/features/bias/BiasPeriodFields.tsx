import { useId } from 'react'
import { AlertCircle, ExternalLink } from 'lucide-react'
import { Link } from 'react-router'
import { Input } from '@/components/ui/input'
import { NativeSelect } from '@/components/ui/native-select'
import { uk } from '@/i18n/uk'
import { cn } from '@/lib/utils'
import { useBiasNoteByPeriod } from './api'
import { formatIsoDate, periodLabel } from './period'
import { BIAS_KINDS, isBiasKind, type BiasKind, type BiasPeriodChoice, type BiasTargets } from './types'
import type { BiasForm } from './useBiasForm'

const e = uk.bias.editor
const LABEL = 'text-xs font-medium text-ink-muted'

interface BiasPeriodFieldsProps {
  form: BiasForm
  noteId: number | null
  /** New note: the server's target periods; a kind change moves the date to that kind's target. */
  targets?: BiasTargets | undefined
}

/** Kind select + date picker, the resulting period («Тиждень 07–11.12») and, for a new note, previous / current / next. */
export function BiasPeriodFields({ form, noteId, targets }: BiasPeriodFieldsProps) {
  const id = useId()
  const byPeriod = useBiasNoteByPeriod(form.kind, form.periodDate, form.dateValid)
  const other = byPeriod.data && byPeriod.data.id !== noteId ? byPeriod.data.id : null
  const found = form.serverErrors.existingId ?? other
  // Never point at the note this editor already edits (e.g. a stale 409 after its own create).
  const existingId = found !== noteId ? found : null
  const label = periodLabel(form.kind, form.periodDate)
  const dateError = form.dateError ? e.dateRequired : form.serverErrors.periodDate
  return (
    <div className="flex flex-col gap-2">
      <div className="flex flex-wrap items-start gap-4">
        <div className="flex flex-col gap-1.5">
          <label htmlFor={`${id}-kind`} className={LABEL}>
            {e.kind}
            <span className="text-ink" aria-hidden>
              {uk.common.requiredMark}
            </span>
          </label>
          <NativeSelect
            id={`${id}-kind`}
            className="h-8 w-52 text-sm"
            wrapperClassName="w-auto"
            value={form.kind}
            aria-invalid={form.serverErrors.kind ? true : undefined}
            onChange={(event) => {
              const next = event.target.value
              if (!isBiasKind(next)) return
              form.setKind(next)
              if (targets) form.setDate(targets[next].target)
            }}
          >
            {BIAS_KINDS.map((kind) => (
              <option key={kind} value={kind}>
                {uk.bias.kinds[kind]}
              </option>
            ))}
          </NativeSelect>
          {form.serverErrors.kind && (
            <p role="alert" className="text-xs text-destructive">
              {form.serverErrors.kind}
            </p>
          )}
        </div>
        <div className="flex flex-col gap-1.5">
          <label htmlFor={`${id}-date`} className={cn(LABEL, dateError && 'text-destructive')}>
            {e.date}
            <span className="text-ink" aria-hidden>
              {uk.common.requiredMark}
            </span>
          </label>
          <Input
            id={`${id}-date`}
            type="date"
            className="num h-8 w-44 text-sm"
            value={form.date}
            required
            aria-invalid={dateError ? true : undefined}
            onChange={(event) => form.setDate(event.target.value)}
          />
          {dateError && (
            <p role="alert" className="text-xs text-destructive">
              {dateError}
            </p>
          )}
        </div>
      </div>
      {label && (
        <p className="text-xs text-ink-muted">
          {e.periodLabel}: <span className="font-semibold text-ink">{label}</span>
        </p>
      )}
      {targets && <PeriodChoice kind={form.kind} choice={targets[form.kind]} periodDate={form.periodDate} onPick={form.setDate} />}
      {existingId !== null && <ExistingNoteNotice id={existingId} kind={form.kind} periodDate={form.periodDate} />}
    </div>
  )
}

interface ExistingNoteNoticeProps {
  id: number
  kind: BiasKind
  periodDate: string
}

/** 409 bias_note_exists (or found ahead by by-period): one note per kind + period, link to it. */
function ExistingNoteNotice({ id, kind, periodDate }: ExistingNoteNoticeProps) {
  return (
    <div role="alert" className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-tile border border-dashed border-input bg-surface px-3 py-2 text-xs">
      <span className="flex items-center gap-1.5">
        <AlertCircle className="size-3.5 shrink-0 text-destructive" aria-hidden />
        {e.exists(uk.bias.kinds[kind], formatIsoDate(periodDate))}
      </span>
      <Link to={`/bias/${id}`} className="inline-flex items-center gap-1 font-semibold text-lavender underline underline-offset-2">
        <ExternalLink className="size-3" aria-hidden />
        {e.openExisting}
      </Link>
    </div>
  )
}

interface PeriodChoiceProps {
  kind: BiasKind
  choice: BiasPeriodChoice
  periodDate: string
  onPick: (isoDate: string) => void
}

/** Previous / current (target by the time of writing) / next period of the selected kind. */
function PeriodChoice({ kind, choice, periodDate, onPick }: PeriodChoiceProps) {
  const options = [
    { key: 'previous', name: e.periodPrevious, date: choice.previous },
    { key: 'target', name: e.periodCurrent, date: choice.target },
    { key: 'next', name: e.periodNext, date: choice.next },
  ] as const
  return (
    <div className="flex flex-col gap-1.5">
      <div role="group" aria-label={e.periodChoice} className="flex flex-wrap gap-1.5">
        {options.map((option) => {
          const pressed = option.date === periodDate
          return (
            <button
              key={option.key}
              type="button"
              aria-pressed={pressed}
              onClick={() => onPick(option.date)}
              className={cn(
                'rounded-tile border px-2.5 py-1 text-xs outline-none focus-visible:ring-[3px] focus-visible:ring-ring',
                pressed ? 'border-lavender bg-lavender-button font-semibold text-lavender' : 'border-line bg-surface text-ink-muted hover:text-ink',
              )}
            >
              {option.name}: {periodLabel(kind, option.date)}
            </button>
          )
        })}
      </div>
      <p className="text-xs text-ink-muted">{e.periodAutoHint}</p>
    </div>
  )
}
