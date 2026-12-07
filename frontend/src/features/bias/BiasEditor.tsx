import { useRef, useState, type ReactNode } from 'react'
import { Loader2, Trash2 } from 'lucide-react'
import { Button } from '@/components/ui/button'
import { ModelPicker } from '@/features/ai/ModelPicker'
import { useOneOffModel } from '@/features/ai/models'
import { DescriptionInput } from '@/features/describe/DescriptionInput'
import { AiBadge } from '@/features/describe/FieldControls'
import { UnsavedChangesGuard } from '@/features/describe/UnsavedChangesGuard'
import type { AudioNote } from '@/features/voice/types'
import { VoiceNotes } from '@/features/voice/VoiceNotes'
import { uk } from '@/i18n/uk'
import { useUploadBiasAudio } from './api'
import { BiasEntryCard } from './BiasEntryCard'
import { BiasPeriodFields } from './BiasPeriodFields'
import { DeleteBiasDialog } from './DeleteBiasDialog'
import type { BiasKind, BiasNote, BiasTargets } from './types'
import { useBiasActions, type BiasActions, type EmbeddedBiasCallbacks } from './useBiasActions'
import { useBiasForm, type BiasForm } from './useBiasForm'

const e = uk.bias.editor
const NO_NOTES: readonly AudioNote[] = []
const VOICE_LABELS = { title: e.voiceTitle, listLabel: e.voiceListLabel, hint: e.voiceHint }

export interface BiasEditorProps {
  symbols: readonly string[]
  /** The saved note (edit) or null (new). */
  note: BiasNote | null
  kind: BiasKind
  date: string
  /** New note on the bias page: target periods for the previous / current / next choice. */
  targets?: BiasTargets | undefined
  /** The editor created its note (voice upload or a save that stays): the page keeps this editor. */
  onCreated: (note: BiasNote) => void
  /**
   * Embedded in another screen (digest page): the period is fixed and shown as `title`
   * instead of the kind/date fields; save and delete stay on that screen.
   */
  embedded?: EmbeddedBiasCallbacks & {
    title: ReactNode
    /** Unsaved edits elsewhere on the host screen, guarded by this editor's (single) blocker. */
    extraDirty?: boolean
    unsavedDescription?: string
  }
}

/** Bias note editor (PRD 6.6): kind + date, text and voice, "Заповнити з тексту", one card per symbol. */
export function BiasEditor({ symbols, note, kind, date, targets, onCreated, embedded }: BiasEditorProps) {
  const form = useBiasForm({ symbols, note, kind, date })
  const [unsentRecording, setUnsentRecordingState] = useState(false)
  // Read when a save lands (after this render), so a ref next to the state.
  const unsentRecordingRef = useRef(false)
  const actions = useBiasActions({ form, initialNoteId: note?.id ?? null, unsentRecordingRef, onCreated, embedded })
  const pick = useOneOffModel('bias_extraction')
  const upload = useUploadBiasAudio(actions.ensureNoteId)

  function setUnsentRecording(unsent: boolean) {
    unsentRecordingRef.current = unsent
    setUnsentRecordingState(unsent)
  }

  return (
    <div data-bias-editor className="flex flex-col gap-4">
      <section aria-label={e.period} className="flex flex-col gap-3 rounded-card border border-line bg-card p-5">
        {embedded ? embedded.title : <BiasPeriodFields form={form} noteId={actions.noteId} targets={targets} />}
      </section>
      <div className="flex flex-col gap-4 rounded-card border border-line bg-card p-5">
        <DescriptionInput
          label={e.rawTextLabel}
          placeholder={e.rawTextPlaceholder}
          rawText={form.rawText}
          onRawText={form.setRawText}
          rawTextError={form.serverErrors.rawText}
          onExtract={() => actions.runExtract(pick.model)}
          modelPicker={<ModelPicker {...pick} disabled={actions.extract.isPending} />}
          extracting={actions.extract.isPending}
          startedAt={actions.extractStartedAt}
          extractError={actions.extract.isError ? actions.extract.error : null}
          lastApplied={form.lastApplied}
          voice={
            <VoiceNotes
              initialNotes={note?.audio_notes ?? NO_NOTES}
              upload={upload}
              onTranscript={form.appendTranscript}
              onUnsentChange={setUnsentRecording}
              labels={VOICE_LABELS}
            />
          }
        />
      </div>
      <Cards form={form} />
      <SaveBar form={form} actions={actions} />
      {/* A recording that only exists in the browser is lost on leaving, like unsaved edits. */}
      <UnsavedChangesGuard
        dirty={form.dirty || unsentRecording || (embedded?.extraDirty ?? false)}
        allowLeaveRef={actions.allowLeaveRef}
        description={embedded?.unsavedDescription ?? e.unsaved}
      />
    </div>
  )
}

function Cards({ form }: { form: BiasForm }) {
  return (
    <section aria-label={e.symbols} className="flex flex-col gap-3">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink-muted">
        <h2 className="type-card-title m-0 text-ink">{e.symbols}</h2>
        <span>
          <span className="text-ink">{uk.common.requiredMark}</span> {e.symbolsHint}
        </span>
        <span className="inline-flex items-center gap-1.5">
          <AiBadge /> {uk.describe.form.aiLegend}
        </span>
      </div>
      <div className="grid gap-3 lg:grid-cols-2">
        {form.drafts.map((draft) => (
          <BiasEntryCard
            key={draft.symbol}
            draft={draft}
            errors={form.cardErrors(draft.symbol)}
            onValue={(key, value) => form.setValue(draft.symbol, key, value)}
            onLinks={(links) => form.setLinks(draft.symbol, links)}
            onClear={() => form.clearCard(draft.symbol)}
          />
        ))}
      </div>
    </section>
  )
}

/** Sticky footer: general error, Видалити (saved note), Зберегти. */
function SaveBar({ form, actions }: { form: BiasForm; actions: BiasActions }) {
  const [confirmOpen, setConfirmOpen] = useState(false)
  const saving = actions.save.isPending
  return (
    <div className="sticky bottom-0 z-10 flex flex-wrap items-center gap-3 rounded-card border border-line bg-surface/95 px-5 py-3 shadow-soft backdrop-blur">
      <div className="flex min-w-0 flex-1 flex-col gap-0.5 text-xs">
        {form.serverErrors.general && (
          <p role="alert" className="text-destructive">
            {e.formError}
          </p>
        )}
      </div>
      {actions.noteId !== null && (
        <Button type="button" variant="ghost" size="sm" onClick={() => setConfirmOpen(true)} disabled={saving}>
          <Trash2 aria-hidden />
          {e.delete}
        </Button>
      )}
      <Button type="button" size="sm" onClick={actions.submit} disabled={saving}>
        {saving && <Loader2 className="animate-spin motion-reduce:animate-none" aria-hidden />}
        {saving ? e.saving : e.save}
      </Button>
      <DeleteBiasDialog
        open={confirmOpen}
        deleting={actions.remove.isPending}
        onOpenChange={setConfirmOpen}
        onConfirm={() => actions.deleteNote(() => setConfirmOpen(false))}
      />
    </div>
  )
}
