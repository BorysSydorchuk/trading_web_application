import { screen, waitFor } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { describe, expect, it } from 'vitest'
import { uk } from '@/i18n/uk'
import { renderWithProviders } from '@/test/render'
import { mockApi } from '@/test/server'
import { AiSummarySection } from './AiSummarySection'
import { fixtureDigest } from './digest.fixture'

const t = uk.digests.ai

describe('AiSummarySection: stale mark (M8-01b)', () => {
  it('marks a saved summary stale after the numbers were recomputed', () => {
    renderWithProviders(
      <AiSummarySection digest={fixtureDigest({ ai_summary: 'Факт: 3 угоди.', ai_summary_stale_at: '2026-11-12T14:00:00Z' })} />,
    )
    expect(screen.getByRole('status')).toHaveTextContent(t.stale('12.11, 15:00'))
    expect(screen.getByText('Факт: 3 угоди.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t.refresh })).toBeInTheDocument()
  })

  it('shows no mark for a current summary or when there is no summary', () => {
    const { unmount } = renderWithProviders(<AiSummarySection digest={fixtureDigest({ ai_summary: 'Факт.', ai_summary_stale_at: null })} />)
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    unmount()
    renderWithProviders(<AiSummarySection digest={fixtureDigest({ ai_summary: null, ai_summary_stale_at: '2026-11-12T14:00:00Z' })} />)
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
  })
})

describe('AiSummarySection: money in the summary (owner 2026-12-01)', () => {
  const MONEY = 'Збиток 80 USD за тиждень.'
  const marked = fixtureDigest({ ai_summary: MONEY, ai_summary_has_money: true })

  it('marks it, folds the text and calls the AI only on «Оновити»', async () => {
    let posts = 0
    mockApi(
      http.post('/api/digests/5/ai-summary', () => {
        posts += 1
        return HttpResponse.json(fixtureDigest({ ai_summary: 'Тиждень +1.5%.' }))
      }),
      http.get('/api/digests', () => HttpResponse.json({ items: [] })),
      http.get('/api/digests/suggestion', () => HttpResponse.json({ weekly: null, monthly: null })),
    )
    const { user } = renderWithProviders(<AiSummarySection digest={marked} />)
    expect(screen.getByRole('status')).toHaveTextContent(t.money)
    expect(screen.getByText(MONEY).closest('details')).not.toHaveAttribute('open')
    expect(posts).toBe(0)
    await user.click(screen.getByRole('button', { name: t.moneyRefresh }))
    await waitFor(() => expect(posts).toBe(1))
  })

  it('a summary without money has no mark', () => {
    renderWithProviders(<AiSummarySection digest={fixtureDigest({ ai_summary: 'Тиждень +1.5%, +2R.' })} />)
    expect(screen.queryByText(t.money)).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: t.moneyRefresh })).not.toBeInTheDocument()
  })
})
