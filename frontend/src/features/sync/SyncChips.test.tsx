import { screen, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { describe, expect, it } from 'vitest'
import type { AccountPlatform } from '@/features/accounts/types'
import { account } from '@/features/calculator/calculator.fixture'
import { uk } from '@/i18n/uk'
import { renderWithProviders } from '@/test/render'
import { mockApi } from '@/test/server'
import type { SyncStatusRow } from './api'
import { syncErrorText } from './errors'
import { SyncChips } from './SyncChips'

function row(overrides: Partial<SyncStatusRow> = {}): SyncStatusRow {
  return {
    account_id: 2, account_name: 'CT Demo', state: 'error', last_attempt_utc: '2026-11-23T10:00:00Z',
    last_success_utc: null, error_code: 'token_expired', error_message: 'raw english', server_offset_hours: null,
    open_positions: 0, ...overrides,
  }
}

function serve(items: SyncStatusRow[], platform: AccountPlatform = 'ctrader') {
  mockApi(
    http.get('/api/sync/status', () => HttpResponse.json({ items })),
    http.get('/api/accounts', () => HttpResponse.json({ items: [account({ id: 2, platform })] })),
  )
}

describe('SyncChips: cTrader', () => {
  it.each(['token_expired', 'token_invalid'])('%s says to connect cTrader again', async (code) => {
    serve([row({ error_code: code })])
    renderWithProviders(<SyncChips />)
    expect(await screen.findByRole('button', { name: /CT Demo \(cTrader\).*Підключіть cTrader знову/ })).toBeInTheDocument()
    expect(screen.queryByText(/raw english/)).not.toBeInTheDocument()
  })

  it('details show the platform and open positions, and hide the MT5 server time', async () => {
    serve([row({ open_positions: 2 })])
    const { user } = renderWithProviders(<SyncChips />)
    await user.click(await screen.findByRole('button', { name: /CT Demo \(cTrader\)/ }))
    const details = await screen.findByRole('dialog')
    expect(within(details).getByText(uk.sync.details.platform)).toBeInTheDocument()
    expect(within(details).queryByText(uk.sync.details.serverOffset)).not.toBeInTheDocument()
    expect(within(details).getByText(uk.sync.details.openPositions)).toBeInTheDocument()
    expect(within(details).getByText('2')).toBeInTheDocument()
  })

  it('an MT5 account keeps its details and its timeout text', async () => {
    serve([row({ account_name: 'MT Acc', error_code: 'timeout', server_offset_hours: 2 })], 'mt5')
    const { user } = renderWithProviders(<SyncChips />)
    await user.click(await screen.findByRole('button', { name: `MT Acc (MT5): ${uk.sync.errors.timeout}` }))
    const details = await screen.findByRole('dialog')
    expect(within(details).getByText(uk.sync.details.serverOffset)).toBeInTheDocument()
    expect(within(details).getByText(uk.sync.details.openPositions)).toBeInTheDocument()
  })

  it('chips still render when the accounts list fails', async () => {
    mockApi(
      http.get('/api/sync/status', () => HttpResponse.json({ items: [row({ error_code: 'timeout' })] })),
      http.get('/api/accounts', () => HttpResponse.json({ error: { code: 'internal_error', message: 'x' } }, { status: 500 })),
    )
    renderWithProviders(<SyncChips />)
    expect(await screen.findByRole('button', { name: `CT Demo: ${uk.sync.timeoutUnknownPlatform}` })).toBeInTheDocument()
  })
})

describe('SyncChips: terminal watchdog (2026-12-08)', () => {
  const mt5 = (overrides: Partial<SyncStatusRow>) =>
    row({
      account_name: 'MT Acc',
      state: 'ok',
      error_code: null,
      error_message: null,
      last_success_utc: new Date().toISOString(),
      ...overrides,
    })

  it('a relaunch in the last 30 minutes shows «Термінал перезапущено» and the reason in the details', async () => {
    serve([mt5({ terminal_restarted_at: new Date().toISOString(), terminal_restart_reason: 'unresponsive' })], 'mt5')
    const { user } = renderWithProviders(<SyncChips />)
    const chip = await screen.findByRole('button', { name: new RegExp(uk.sync.terminalRestarted) })
    await user.click(chip)
    const details = await screen.findByRole('dialog')
    expect(within(details).getByText(uk.sync.terminalRestartReason.unresponsive ?? 'missing text')).toBeInTheDocument()
  })

  it('an old relaunch or a skipped one is not shown on the chip', async () => {
    serve(
      [
        mt5({ terminal_restarted_at: '2026-01-01T10:00:00Z', terminal_restart_reason: 'dead' }),
        mt5({
          account_id: 3,
          account_name: 'MT Two',
          terminal_restarted_at: new Date().toISOString(),
          terminal_restart_reason: 'skipped_not_ours',
        }),
      ],
      'mt5',
    )
    renderWithProviders(<SyncChips />)
    await screen.findByRole('button', { name: /MT Acc/ })
    expect(screen.queryByRole('button', { name: new RegExp(uk.sync.terminalRestarted) })).not.toBeInTheDocument()
  })

  it('a watchdog event older than a day is not shown in the details', async () => {
    serve([mt5({ terminal_restarted_at: '2026-01-01T10:00:00Z', terminal_restart_reason: 'limit_reached' })], 'mt5')
    const { user } = renderWithProviders(<SyncChips />)
    await user.click(await screen.findByRole('button', { name: /MT Acc/ }))
    const details = await screen.findByRole('dialog')
    expect(within(details).queryByText(uk.sync.details.terminalRestart)).not.toBeInTheDocument()
  })

  it('sl_lookup_pending has its own warning text', () => {
    expect(syncErrorText('sl_lookup_pending', 'mt5')).toBe(uk.sync.errors.sl_lookup_pending)
  })
})

describe('syncErrorText', () => {
  const WORKER_CODES = [
    'not_configured', 'token_expired', 'token_invalid', 'token_store_failed', 'not_authorized', 'client_auth_failed',
    'connection_failed', 'rate_limited', 'bad_response', 'account_disconnected', 'equity_unavailable', 'internal_error', 'timeout',
    'history_incomplete',
  ] as const

  it.each(WORKER_CODES)('cTrader %s uses the cTrader text', (code) => {
    expect(syncErrorText(code, 'ctrader')).toBe(uk.ctrader.errors[code])
  })

  it('shared codes keep the MT5 text on an MT5 account', () => {
    expect(syncErrorText('timeout', 'mt5')).toBe(uk.sync.errors.timeout)
    expect(syncErrorText('internal_error', 'mt5')).toBe(uk.sync.errors.internal_error)
  })

  it('an unknown code is never shown raw', () => {
    expect(syncErrorText('brand_new_code', 'ctrader')).toBe(uk.sync.errors.unknown)
  })
})

describe('SyncChips: a config file not applied (PM 2026-11-27)', () => {
  it('warns «Конфіг не застосовано: rules.yaml, див. лог» next to the chips that keep syncing', async () => {
    mockApi(
      http.get('/api/sync/status', () => HttpResponse.json({ items: [row({ state: 'ok', error_code: null })], config_not_applied: ['rules.yaml'] })),
      http.get('/api/accounts', () => HttpResponse.json({ items: [account({ id: 2, platform: 'ctrader' })] })),
    )
    renderWithProviders(<SyncChips />)
    expect(await screen.findByTestId('config-not-applied')).toHaveTextContent(uk.sync.configNotApplied('rules.yaml'))
    expect(screen.getByRole('list', { name: uk.sync.label })).toBeInTheDocument()
  })

  it('no warning when every config file is applied (or an older API without the field)', async () => {
    serve([row({ state: 'ok', error_code: null })])
    renderWithProviders(<SyncChips />)
    await screen.findByRole('list', { name: uk.sync.label })
    expect(screen.queryByTestId('config-not-applied')).not.toBeInTheDocument()
  })
})
