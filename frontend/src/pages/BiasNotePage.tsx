import { useState, type ReactNode } from 'react'
import { ArrowLeft, Loader2 } from 'lucide-react'
import { Link, useLocation, useParams, useSearchParams } from 'react-router'
import { Button } from '@/components/ui/button'
import { useBiasConfig, useBiasNote, useBiasTargets } from '@/features/bias/api'
import { BiasEditor } from '@/features/bias/BiasEditor'
import { defaultKind } from '@/features/bias/period'
import { isBiasKind, type BiasKind, type BiasNote, type BiasTargets } from '@/features/bias/types'
import { uk } from '@/i18n/uk'
import { errorText } from '@/lib/errors'
import { isIsoDate } from '@/lib/time'

const e = uk.bias.editor
const NEW_ID = 'new'

function parseNoteId(raw: string | undefined): number | null {
  if (!raw || !/^\d+$/.test(raw)) return null
  const id = Number(raw)
  return Number.isSafeInteger(id) && id > 0 ? id : null
}

function urlDate(params: URLSearchParams): string | null {
  const date = params.get('date') ?? ''
  return isIsoDate(date) ? date : null
}

/**
 * Kind and date of a new note: `?kind=…&date=…` when valid; else the kind by Brussels time and
 * the server's target period (after Friday 16:00 the next trading day / week, owner 2026-12-07).
 */
function newNoteStart(params: URLSearchParams, targets: BiasTargets | undefined): { kind: BiasKind; date: string } {
  const raw = params.get('kind')
  const kind = isBiasKind(raw) ? raw : defaultKind()
  return { kind, date: urlDate(params) ?? targets?.[kind].target ?? '' }
}

/**
 * /bias/new?kind=…&date=… and /bias/:id — the bias note editor. A note created on this page
 * (for a voice upload, before the entries are saved) moves the URL to /bias/<id> but keeps the
 * same editor and its unsaved edits.
 */
export function BiasNotePage() {
  const rawId = useParams().id
  const isNew = rawId === NEW_ID
  const noteId = isNew ? null : parseNoteId(rawId)
  return (
    <section className="flex flex-col gap-5">
      <div className="flex flex-wrap items-center gap-3">
        <Button asChild variant="ghost" size="sm" className="h-7 text-xs text-ink-muted">
          <Link to="/bias">
            <ArrowLeft aria-hidden />
            {e.back}
          </Link>
        </Button>
        <h1 className="type-page-title m-0 text-ink">{isNew ? e.newTitle : e.editTitle}</h1>
      </div>
      {!isNew && noteId === null ? <Notice text={uk.errors.not_found} /> : <EditorContent noteId={noteId} />}
    </section>
  )
}

function EditorContent({ noteId }: { noteId: number | null }) {
  const location = useLocation()
  const [params] = useSearchParams()
  const [created, setCreated] = useState<{ id: number; key: string } | null>(null)
  const ownNote = noteId !== null && created?.id === noteId
  const config = useBiasConfig()
  const note = useBiasNote(ownNote ? null : noteId)
  const newEditor = noteId === null || ownNote
  const targets = useBiasTargets(newEditor)
  const editorKey = noteId === null ? `new:${location.key}` : ownNote ? created.key : `note:${noteId}`

  if (config.data === undefined) {
    if (config.isPending) return <Loading text={e.configLoading} />
    return <LoadError text={e.configError} error={config.error} onRetry={() => void config.refetch()} busy={config.isFetching} />
  }
  const symbols = config.data.symbols.map((s) => s.symbol)
  const onCreated = (saved: BiasNote) => setCreated({ id: saved.id, key: editorKey })

  if (noteId === null && urlDate(params) === null && targets.data === undefined) {
    if (targets.isPending) return <Loading text={e.targetsLoading} />
    return <LoadError text={e.targetsError} error={targets.error} onRetry={() => void targets.refetch()} busy={targets.isFetching} />
  }

  let loaded: BiasNote | null = null
  if (noteId !== null && !ownNote) {
    if (note.data === undefined) {
      if (note.isPending) return <Loading text={e.loading} />
      return <LoadError text={e.loadError} error={note.error} onRetry={() => void note.refetch()} busy={note.isFetching} />
    }
    loaded = note.data
  }
  const start = loaded ? { kind: loaded.kind, date: loaded.period_date } : newNoteStart(params, targets.data)
  // Same element type and position for a new note and the note it created, so the editor is kept.
  return (
    <BiasEditor
      key={editorKey}
      symbols={symbols}
      note={loaded}
      kind={start.kind}
      date={start.date}
      targets={newEditor ? targets.data : undefined}
      onCreated={onCreated}
    />
  )
}

function Loading({ text }: { text: string }) {
  return (
    <div role="status" className="flex items-center gap-2 text-xs text-ink-muted">
      <Loader2 className="size-4 animate-spin motion-reduce:animate-none" aria-hidden />
      {text}
    </div>
  )
}

function Notice({ text }: { text: ReactNode }) {
  return (
    <div className="flex min-h-32 items-center justify-center rounded-card border border-dashed border-input bg-surface px-6 py-8 text-center">
      <p className="text-ink-muted">{text}</p>
    </div>
  )
}

function LoadError({ text, error, onRetry, busy }: { text: string; error: unknown; onRetry: () => void; busy: boolean }) {
  return (
    <div role="alert" className="flex flex-col items-center gap-3 rounded-card border border-dashed border-input bg-surface px-6 py-8 text-center">
      <p>{text}</p>
      <p className="text-xs text-ink-muted">{errorText(error)}</p>
      <Button variant="outline" size="sm" onClick={onRetry} disabled={busy}>
        {busy && <Loader2 className="animate-spin motion-reduce:animate-none" aria-hidden />}
        {uk.common.retry}
      </Button>
    </div>
  )
}
