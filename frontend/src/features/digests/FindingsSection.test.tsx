import { screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { describe, expect, it } from 'vitest'
import { uk } from '@/i18n/uk'
import { renderWithProviders } from '@/test/render'
import { mockApi } from '@/test/server'
import { fixtureBlock, fixtureDigest } from './digest.fixture'
import { FindingsSection } from './FindingsSection'
import { fixtureFinding, fixtureInsights } from './review.fixture'

const t = uk.digests.insights

const FINDINGS = [
  fixtureFinding({ streak: 3 }),
  fixtureFinding({ id: 'f2', kind: 'worked', title: 'Лондон: 3 угоди, +4.00R.', trades: 3, sum_r: '4.00', small: true, evidence_trade_ids: [41] }),
  fixtureFinding({ id: 'f3', kind: 'emotion', title: 'Страх: 7 угод за 4 тижні.', trades: 7, pooled: true, streak: 1, evidence_trade_ids: [] }),
]

function serveInsights(insights = fixtureInsights({ all_findings: FINDINGS })) {
  const accounts: (string | null)[] = []
  mockApi(
    http.get('/api/digests/5/insights', ({ request }) => {
      accounts.push(new URL(request.url).searchParams.get('account_id'))
      return HttpResponse.json(insights)
    }),
  )
  return accounts
}

function rows(): HTMLElement[] {
  return screen.getAllByTestId('digest-finding')
}

describe('FindingsSection', () => {
  it('lists every finding collapsed, with kind, small, pooled and streak marks and trade chips', async () => {
    const accounts = serveInsights()
    renderWithProviders(<FindingsSection digest={fixtureDigest()} forceOpen={false} />)
    const summary = await screen.findByText(t.count(3))
    expect(summary.closest('details')).not.toHaveAttribute('open')
    expect(accounts).toEqual([null])

    const [first, second, third] = rows()
    if (!first || !second || !third) throw new Error('three rows expected')
    expect(first).toHaveTextContent('Нью-Йорк: 6 угод, −3.20R проти решти.')
    expect(within(first).getByText(t.kinds.cost)).toBeInTheDocument()
    expect(within(first).getByText(t.streak(3))).toBeInTheDocument()
    expect(within(first).getByRole('link', { name: uk.digests.ai.tradeChipLabel(45) })).toHaveAttribute('href', '/trades/45/describe')
    expect(within(second).getByText(t.small)).toBeInTheDocument()
    expect(within(second).queryByText('за 4 тижні')).not.toBeInTheDocument()
    expect(within(third).getByText('за 4 тижні')).toBeInTheDocument()
    expect(within(third).queryByText(t.small)).not.toBeInTheDocument()
    expect(within(third).queryByText(t.streak(1))).not.toBeInTheDocument()
  })

  it('opens the list when the AI review failed its check', async () => {
    serveInsights()
    renderWithProviders(<FindingsSection digest={fixtureDigest()} forceOpen />)
    expect((await screen.findByText(t.count(3))).closest('details')).toHaveAttribute('open')
  })

  it('shows the measured previous focus and the data warnings', async () => {
    serveInsights(
      fixtureInsights({
        previous_focus: {
          rule: 'Не торгувати після 15:00',
          metric: 'Сума R угод після 15:00',
          baseline: { trades: 3, sum_r: '-2.00' },
          measured: { trades: 1, sum_r: '-0.50' },
          verdict: 'покращилось',
        },
        data_warnings: ['1 угода без сесії.'],
      }),
    )
    renderWithProviders(<FindingsSection digest={fixtureDigest()} forceOpen={false} />)
    const focus = await screen.findByRole('region', { name: t.previousFocus })
    expect(focus).toHaveTextContent('Не торгувати після 15:00')
    expect(within(focus).getByText('покращилось')).toHaveAttribute('data-tone', 'profit')
    expect(focus).toHaveTextContent(`${t.baseline}: ${t.sideTrades(3)} −2.00R`)
    expect(screen.getByText(t.empty)).toBeInTheDocument()
    expect(screen.getByText('1 угода без сесії.')).toBeInTheDocument()
  })

  it('asks for one account when picked', async () => {
    const accounts = serveInsights()
    const digest = fixtureDigest()
    const twoAccounts = fixtureDigest({
      metrics: {
        ...digest.metrics,
        by_account: [
          { account_id: 1, account_name: 'Alpha', ...fixtureBlock() },
          { account_id: 2, account_name: 'Beta', ...fixtureBlock() },
        ],
      },
    })
    const { user } = renderWithProviders(<FindingsSection digest={twoAccounts} forceOpen={false} />)
    await screen.findByText(t.count(3))
    await user.click(screen.getByRole('radio', { name: 'Beta' }))
    await waitFor(() => expect(accounts).toEqual([null, '2']))
  })

  it('shows a load error with a working retry', async () => {
    let calls = 0
    mockApi(
      http.get('/api/digests/5/insights', () => {
        calls += 1
        if (calls === 1) return HttpResponse.json({ error: { code: 'internal', message: 'boom' } }, { status: 500 })
        return HttpResponse.json(fixtureInsights({ all_findings: FINDINGS }))
      }),
    )
    const { user } = renderWithProviders(<FindingsSection digest={fixtureDigest()} forceOpen={false} />)
    const alert = await screen.findByRole('alert')
    expect(alert).toHaveTextContent(t.loadError)
    await user.click(within(alert).getByRole('button', { name: uk.common.retry }))
    expect(await screen.findByText(t.count(3))).toBeInTheDocument()
    expect(calls).toBe(2)
  })

  it('shows emotion after exit as a description, outside the findings list', async () => {
    const after = fixtureFinding({ id: '', kind: 'emotion', key_label: 'Злість', title: 'Емоція після виходу «Злість» (за 4 тижні): угод 7, сума -7.84R' })
    serveInsights(fixtureInsights({ all_findings: FINDINGS, emotions_after: [after] }))
    renderWithProviders(<FindingsSection digest={fixtureDigest()} forceOpen={false} />)
    const block = await screen.findByRole('region', { name: new RegExp(t.emotionsAfter) })
    expect(block).toHaveTextContent('«Злість»')
    expect(block).toHaveTextContent(t.emotionsAfterHint)
    expect(screen.getByText(t.count(3))).toBeInTheDocument()
  })
})
