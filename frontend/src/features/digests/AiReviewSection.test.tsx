import { screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { describe, expect, it } from 'vitest'
import { formatR } from '@/features/trades/format'
import { uk } from '@/i18n/uk'
import { renderWithProviders } from '@/test/render'
import { mockApi } from '@/test/server'
import { AiReviewSection } from './AiReviewSection'
import { fixtureDigest } from './digest.fixture'
import { fixtureAiReview, fixtureAnswer } from './review.fixture'

const t = uk.digests.ai

/** Handlers the digest write refreshes after a successful AI call. */
function serveAfterWrite() {
  mockApi(
    http.get('/api/digests', () => HttpResponse.json({ items: [] })),
    http.get('/api/digests/suggestion', () => HttpResponse.json({ weekly: null, monthly: null })),
  )
}

function region(name: string): HTMLElement {
  return screen.getByRole('region', { name })
}

describe('AiReviewSection: the review', () => {
  it('renders headline, worked / cost with numbers and trade links, discipline and focus', () => {
    renderWithProviders(<AiReviewSection digest={fixtureDigest({ ai_review: fixtureAiReview() })} />)
    expect(screen.getByText(fixtureAnswer().headline)).toBeInTheDocument()

    const worked = region(t.worked)
    expect(within(worked).getByText('Лондон дав основний результат.')).toBeInTheDocument()
    expect(within(worked).getByText('+5.00R')).toBeInTheDocument()
    expect(within(worked).getByRole('link', { name: t.tradeChipLabel(41) })).toHaveAttribute('href', '/trades/41/describe')

    const cost = region(t.costMe)
    expect(within(cost).getByText('−3.20R')).toBeInTheDocument()
    expect(within(cost).getByRole('link', { name: t.tradeChipLabel(45) })).toHaveTextContent('#45')
    expect(within(cost).getByRole('link', { name: t.tradeChipLabel(46) })).toHaveAttribute('href', '/trades/46/describe')

    const discipline = region(t.discipline)
    expect(discipline).toHaveTextContent(`${t.violations}2`)
    expect(within(discipline).getByText(formatR('-1.50'))).toHaveClass('text-loss')
    expect(discipline).toHaveTextContent('Вхід без QM')

    const focus = region(t.focusNext.weekly)
    expect(within(focus).getByText('Не входити в Нью-Йорку без QM')).toBeInTheDocument()
    expect(focus).toHaveTextContent('Сума R угод Нью-Йорка без QM')
    expect(within(focus).getByText('покращилось')).toHaveAttribute('data-tone', 'profit')
    expect(within(screen.getByRole('list', { name: t.warnings })).getByText('2 угоди без R не враховано.')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: t.refresh })).toBeEnabled()
  })

  it('shows the week and the 4-week cost of violations side by side', () => {
    const aiReview = fixtureAiReview({ discipline_sum_r: { period: '3.69', lookback: '-3.96' } })
    renderWithProviders(<AiReviewSection digest={fixtureDigest({ ai_review: aiReview })} />)
    const cost = within(region(t.discipline)).getByTestId('discipline-cost')
    expect(cost).toHaveTextContent(`${t.costPeriod.weekly}${formatR('3.69')}· ${t.costLookback}${formatR('-3.96')}`)
    expect(within(cost).getByText(formatR('3.69'))).toHaveClass('text-profit')
    expect(within(cost).getByText(formatR('-3.96'))).toHaveClass('text-loss')
  })

  it('shows only the period cost without a lookback (monthly)', () => {
    const aiReview = fixtureAiReview({ discipline_sum_r: { period: '-1.50', lookback: null } })
    renderWithProviders(<AiReviewSection digest={fixtureDigest({ kind: 'monthly', ai_review: aiReview })} />)
    const cost = within(region(t.discipline)).getByTestId('discipline-cost')
    expect(cost).toHaveTextContent(`${t.costPeriod.monthly}${formatR('-1.50')}`)
    expect(cost).not.toHaveTextContent(t.costLookback)
  })

  it('names the monthly focus and tones a worse verdict as a loss', () => {
    const answer = fixtureAnswer({
      last_focus_review: { focus: 'Без перезаходів', measured_result: '2 угоди, −1.00R', verdict: 'гірше' },
      emotions: [{ claim: 'Після страху входи гірші.', evidence_trade_ids: [47], numbers: [] }],
    })
    renderWithProviders(<AiReviewSection digest={fixtureDigest({ kind: 'monthly', ai_review: fixtureAiReview({ answer }) })} />)
    const focus = region(t.focusNext.monthly)
    expect(within(focus).getByText('гірше')).toHaveAttribute('data-tone', 'loss')
    expect(within(region(t.emotions)).getByRole('link', { name: t.tradeChipLabel(47) })).toBeInTheDocument()
  })

  it('marks a review stale after the numbers were recomputed', () => {
    renderWithProviders(
      <AiReviewSection digest={fixtureDigest({ ai_review: fixtureAiReview(), ai_summary_stale_at: '2026-11-12T14:00:00Z' })} />,
    )
    expect(screen.getByRole('status')).toHaveTextContent(t.stale('12.11, 15:00'))
  })
})

describe('AiReviewSection: failed grounding', () => {
  it('shows the check failure and its problems instead of the answer', () => {
    const review = fixtureAiReview({ status: 'failed_grounding', problems: ['Число 7.5 не з даних.', 'Угода #99 не з періоду.'] })
    renderWithProviders(<AiReviewSection digest={fixtureDigest({ ai_review: review })} />)
    expect(screen.getByRole('status')).toHaveTextContent(t.failed)
    const problems = screen.getByRole('list', { name: t.problems })
    expect(within(problems).getByText('Число 7.5 не з даних.')).toBeInTheDocument()
    expect(within(problems).getByText('Угода #99 не з періоду.')).toBeInTheDocument()
    expect(screen.queryByText(fixtureAnswer().headline)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: t.refresh })).toBeInTheDocument()
  })
})

describe('AiReviewSection: old summary fallback', () => {
  it('keeps the old text read-only with its stale mark; «Оновити» builds the new review', async () => {
    const posted: string[] = []
    serveAfterWrite()
    mockApi(
      http.post('/api/digests/5/ai-review', () => {
        posted.push('review')
        return HttpResponse.json(fixtureDigest({ ai_summary: 'Факт: 3 угоди.', ai_review: fixtureAiReview() }))
      }),
    )
    const { user } = renderWithProviders(
      <AiReviewSection digest={fixtureDigest({ ai_summary: 'Факт: 3 угоди.', ai_summary_stale_at: '2026-11-12T14:00:00Z' })} />,
    )
    expect(screen.getByText('Факт: 3 угоди.')).toBeInTheDocument()
    expect(screen.getByText(t.legacy)).toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent(t.stale('12.11, 15:00'))
    await user.click(screen.getByRole('button', { name: t.refresh }))
    await waitFor(() => expect(posted).toEqual(['review']))
  })

  it('folds an old summary with money behind a mark', () => {
    const MONEY = 'Збиток 80 USD за тиждень.'
    renderWithProviders(<AiReviewSection digest={fixtureDigest({ ai_summary: MONEY, ai_summary_has_money: true })} />)
    expect(screen.getByRole('status')).toHaveTextContent(t.money)
    expect(screen.getByText(MONEY).closest('details')).not.toHaveAttribute('open')
  })

  it('shows no stale mark without any review or summary', () => {
    renderWithProviders(<AiReviewSection digest={fixtureDigest({ ai_summary_stale_at: '2026-11-12T14:00:00Z' })} />)
    expect(screen.queryByRole('status')).not.toBeInTheDocument()
    expect(screen.getByText(t.empty)).toBeInTheDocument()
  })
})

describe('AiReviewSection: generate', () => {
  it('posts once on press, without a model when none was picked (server default)', async () => {
    const bodies: unknown[] = []
    serveAfterWrite()
    mockApi(
      http.post('/api/digests/5/ai-review', async ({ request }) => {
        bodies.push(await request.text().then((text) => (text ? JSON.parse(text) : null)))
        return HttpResponse.json(fixtureDigest({ ai_review: fixtureAiReview() }))
      }),
    )
    const { user } = renderWithProviders(<AiReviewSection digest={fixtureDigest()} />)
    await user.click(screen.getByRole('button', { name: t.generate }))
    await waitFor(() => expect(bodies).toHaveLength(1))
    expect(bodies[0]).toBeNull()
  })

  it.each([
    ['no_trades', 409, undefined, t.noTrades],
    ['ai_not_configured', 503, undefined, t.notConfigured],
    ['ai_error', 502, { kind: 'invalid_output' }, t.invalidOutput],
  ] as const)('shows %s inline and as a toast (%#)', async (code, status, details, message) => {
    mockApi(http.post('/api/digests/5/ai-review', () => HttpResponse.json({ error: { code, message: code, details } }, { status })))
    const { user } = renderWithProviders(<AiReviewSection digest={fixtureDigest()} />)
    await user.click(screen.getByRole('button', { name: t.generate }))
    expect(await screen.findByRole('alert')).toHaveTextContent(message)
    await waitFor(() => expect(screen.getAllByText(message)).toHaveLength(2))
    expect(screen.getByRole('button', { name: t.generate })).toBeEnabled()
  })
})
