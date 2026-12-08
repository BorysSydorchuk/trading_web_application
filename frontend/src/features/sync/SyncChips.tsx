import type { ReactNode } from 'react'
import { isApiError } from '@/api/client'
import { Popover, PopoverContent, PopoverTrigger } from '@/components/ui/popover'
import { uk } from '@/i18n/uk'
import { formatDateTimeBrussels, formatRecentBrussels } from '@/lib/time'
import { cn } from '@/lib/utils'
import type { AccountPlatform } from '@/features/accounts/types'
import {
  knownSyncState,
  RESTART_DETAILS_MS,
  RESTART_REASONS,
  RESTART_SHOWN_MS,
  useSyncPlatforms,
  useSyncStatus,
  type SyncState,
  type SyncStatusRow,
} from './api'
import { syncErrorText } from './errors'

const s = uk.sync

// Status dots, not P&L: kept small and muted except for problems («Студія» strong shades).
const dotClass: Record<SyncState, string> = {
  ok: 'bg-profit-strong',
  warning: 'bg-warning-strong',
  running: 'bg-faint animate-pulse motion-reduce:animate-none',
  never: 'bg-faint/50',
  stale: 'bg-warning-strong',
  error: 'bg-loss-strong',
}

const textClass: Record<SyncState, string> = {
  ok: 'text-muted-foreground',
  warning: 'text-warning',
  running: 'text-muted-foreground',
  never: 'text-muted-foreground',
  stale: 'text-warning',
  error: 'text-loss',
}

/** Unknown (future) states: neutral grey. */
const NEUTRAL_DOT = 'bg-faint'
const NEUTRAL_TEXT = 'text-muted-foreground'

function minutesSince(isoUtc: string, nowMs: number): number | null {
  const then = Date.parse(isoUtc)
  return Number.isNaN(then) ? null : Math.max(0, Math.floor((nowMs - then) / 60_000))
}

function syncedText(row: SyncStatusRow): string | null {
  return row.last_success_utc ? `${s.syncedAt} ${formatRecentBrussels(row.last_success_utc)}` : null
}

function shortText(row: SyncStatusRow, nowMs: number, platform: AccountPlatform | undefined): string {
  const state = knownSyncState(row.state)
  switch (state) {
    case 'ok':
      return syncedText(row) ?? s.states.ok
    case 'warning': {
      const synced = syncedText(row)
      return synced ? `${synced} · ${s.attention}` : s.states.warning
    }
    case 'running':
      return s.running
    case 'never':
      return s.never
    case 'stale': {
      // "stale" = the latest attempt is too old (docs/api.md), whatever its outcome.
      const since = row.last_attempt_utc ?? row.last_success_utc
      const minutes = since ? minutesSince(since, nowMs) : null
      return minutes === null ? s.staleNoSuccess : s.staleMinutes(minutes)
    }
    case 'error':
      return syncErrorText(row.error_code, platform)
    case null:
      return row.state
  }
}

/** The watchdog relaunched this account's terminal in the last 30 minutes. */
function recentlyRestarted(row: SyncStatusRow, nowMs: number): boolean {
  const at = row.terminal_restarted_at
  const reason = row.terminal_restart_reason
  if (!at || !reason || !(RESTART_REASONS as readonly string[]).includes(reason)) return false
  const then = Date.parse(at)
  return !Number.isNaN(then) && nowMs - then <= RESTART_SHOWN_MS
}

/** The latest watchdog event is recent enough for the details panel (24 h). */
function recentRestartEvent(row: SyncStatusRow, nowMs: number): boolean {
  if (!row.terminal_restarted_at || !row.terminal_restart_reason) return false
  const then = Date.parse(row.terminal_restarted_at)
  return !Number.isNaN(then) && nowMs - then <= RESTART_DETAILS_MS
}

function stateLabel(state: string): string {
  const known = knownSyncState(state)
  return known ? s.states[known] : state
}

/**
 * Per-account sync chips for the status bar. A failed poll keeps the last known data on screen.
 * Hidden only when the endpoint does not exist yet (404) and nothing was ever loaded.
 */
export function SyncChips() {
  const { data, error, dataUpdatedAt } = useSyncStatus()
  const platforms = useSyncPlatforms((data?.items.length ?? 0) > 0)
  if (!data) {
    if (!error || (isApiError(error) && error.code === 'not_found')) return null
    return (
      <span aria-live="off" className="flex shrink-0 items-center gap-1.5 px-1.5">
        <span className="size-2 shrink-0 rounded-full bg-muted-foreground/40" aria-hidden />
        {s.loadError}
      </span>
    )
  }
  const notApplied = data.config_not_applied ?? []
  if (data.items.length === 0 && notApplied.length === 0) return null

  return (
    <>
      {notApplied.length > 0 && <ConfigWarning files={notApplied} />}
      {data.items.length > 0 && (
        <ul aria-label={s.label} aria-live="off" className="flex min-w-0 items-center gap-1 overflow-x-auto">
          {data.items.map((row) => (
            <li key={row.account_id} className="shrink-0">
              <SyncChip row={row} nowMs={dataUpdatedAt} platform={platforms.data?.get(row.account_id)} />
            </li>
          ))}
        </ul>
      )}
    </>
  )
}

/** A config file failed validation: the last valid version is still used, sync goes on. */
function ConfigWarning({ files }: { files: string[] }) {
  return (
    <span role="status" data-testid="config-not-applied" className="flex shrink-0 items-center gap-1.5 px-1.5 text-warning">
      <span className="size-2 shrink-0 rounded-full bg-warning-strong" aria-hidden />
      {s.configNotApplied(files.join(', '))}
    </span>
  )
}

interface SyncChipProps {
  row: SyncStatusRow
  nowMs: number
  /** undefined until the accounts list is known. */
  platform: AccountPlatform | undefined
}

function SyncChip({ row, nowMs, platform }: SyncChipProps) {
  const base = shortText(row, nowMs, platform)
  const text = recentlyRestarted(row, nowMs) ? `${base} · ${s.terminalRestarted}` : base
  const platformLabel = platform ? uk.accounts.platform[platform] : null
  const state = knownSyncState(row.state)
  return (
    <Popover>
      <PopoverTrigger asChild>
        <button
          type="button"
          className={cn(
            'flex items-center gap-1.5 rounded border border-transparent px-1.5 py-0.5 hover:bg-sidebar-accent focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none',
            state === 'error' && 'border-loss/40',
            state === 'warning' && 'border-warning-strong/50',
          )}
          aria-label={`${row.account_name}${platformLabel ? ` (${platformLabel})` : ''}: ${text}`}
        >
          <span className={cn('size-2 shrink-0 rounded-full', state ? dotClass[state] : NEUTRAL_DOT)} aria-hidden />
          <span className="max-w-32 truncate text-sidebar-foreground">{row.account_name}</span>
          {platformLabel && <span className="text-faint">{platformLabel}</span>}
          <span className={cn('whitespace-nowrap tabular-nums', state ? textClass[state] : NEUTRAL_TEXT)}>
            {text}
          </span>
        </button>
      </PopoverTrigger>
      <PopoverContent side="top" align="start" className="w-80 text-xs">
        <SyncDetails row={row} platform={platform} nowMs={nowMs} />
      </PopoverContent>
    </Popover>
  )
}

function SyncDetails({
  row,
  platform,
  nowMs,
}: {
  row: SyncStatusRow
  platform: AccountPlatform | undefined
  nowMs: number
}) {
  const d = s.details
  const restartEvent = recentRestartEvent(row, nowMs)
  const state = knownSyncState(row.state)
  // Warning (sync worked, something needs attention) is amber; any error kept on the row is red.
  const isWarning =
    state === 'warning' ||
    row.error_code === 'positions_skipped' ||
    row.error_code === 'sl_lookup_pending' ||
    row.error_code === 'terminal_loading'
  const hasProblem = row.error_code !== null || row.error_message !== null
  const problemText =
    row.error_code === null && isWarning ? s.states.warning : syncErrorText(row.error_code, platform)
  return (
    <div className="flex flex-col gap-2">
      <p className="text-sm font-medium">{row.account_name}</p>
      <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1">
        {platform && <DetailRow label={d.platform}>{uk.accounts.platform[platform]}</DetailRow>}
        <DetailRow label={d.state}>
          <span className={state ? textClass[state] : NEUTRAL_TEXT}>{stateLabel(row.state)}</span>
        </DetailRow>
        <DetailRow label={d.lastAttempt}>
          <TimeValue value={row.last_attempt_utc} />
        </DetailRow>
        <DetailRow label={d.lastSuccess}>
          <TimeValue value={row.last_success_utc} />
        </DetailRow>
        {/* cTrader times are UTC already: no MT5 server offset to show. */}
        {platform !== 'ctrader' && (
          <DetailRow label={d.serverOffset}>
            {row.server_offset_hours === null ? (
              uk.common.empty
            ) : (
              <span className="num">{s.utcOffset(row.server_offset_hours)}</span>
            )}
          </DetailRow>
        )}
        <DetailRow label={d.openPositions}>
          <span className="num">{row.open_positions ?? uk.common.empty}</span>
        </DetailRow>
        {restartEvent && row.terminal_restarted_at && (
          <DetailRow label={d.terminalRestart}>
            <TimeValue value={row.terminal_restarted_at} />
          </DetailRow>
        )}
      </dl>
      {restartEvent && row.terminal_restart_reason && (
        <p className="text-warning">
          {s.terminalRestartReason[row.terminal_restart_reason] ?? s.terminalRestarted}
        </p>
      )}
      {hasProblem && (
        <div
          className={cn(
            'flex flex-col gap-0.5 rounded border px-2 py-1.5',
            isWarning ? 'border-warning-strong/50' : 'border-loss/40',
          )}
        >
          <p className={isWarning ? 'text-warning' : 'text-loss'}>
            {isWarning ? d.warning : d.error}
            {': '}
            {problemText}
          </p>
          {!isWarning && <p className="text-muted-foreground">{d.logsHint}</p>}
        </div>
      )}
      <p className="text-muted-foreground">{d.timeZoneNote}</p>
    </div>
  )
}

function DetailRow({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-muted-foreground">{label}</dt>
      <dd className="text-right">{children}</dd>
    </>
  )
}

function TimeValue({ value }: { value: string | null }) {
  if (value === null) return <>{uk.common.empty}</>
  return <span className="num">{formatDateTimeBrussels(value)}</span>
}
