import { screen, waitFor, within } from '@testing-library/react'
import { http, HttpResponse } from 'msw'
import { describe, expect, it } from 'vitest'
import { uk } from '@/i18n/uk'
import { renderWithProviders } from '@/test/render'
import { mockApi } from '@/test/server'
import { Sidebar } from './Sidebar'

const t = uk.digests.unviewed

/** Every other menu request is irrelevant here. */
function serve(answer: () => Response) {
  mockApi(
    http.get('/api/digests/unviewed', answer),
    http.get('/api/*', () => HttpResponse.json({}, { status: 503 })),
  )
}

const digestsItem = () => screen.getByRole('link', { name: new RegExp(uk.nav.digests) })

describe('Sidebar «Дайджести» badge (owner 2026-12-01)', () => {
  it('shows the number of unopened closed periods in lavender, not red', async () => {
    serve(() => HttpResponse.json({ count: 2 }))
    renderWithProviders(<Sidebar />)
    const badge = await screen.findByLabelText(t.badge(2))
    expect(badge).toHaveTextContent('2')
    expect(badge).toHaveAttribute('data-tone', 'accent')
    expect(badge).toHaveClass('bg-lavender-soft', 'text-lavender')
    expect(digestsItem()).toContainElement(badge)
  })

  it('has no badge at zero', async () => {
    let asked = 0
    serve(() => {
      asked += 1
      return HttpResponse.json({ count: 0 })
    })
    renderWithProviders(<Sidebar />)
    await waitFor(() => expect(asked).toBe(1))
    expect(within(digestsItem()).queryByText('0')).not.toBeInTheDocument()
  })

  it('a failed check is visible', async () => {
    serve(() => HttpResponse.json({ error: { code: 'internal_error', message: 'x' } }, { status: 500 }))
    renderWithProviders(<Sidebar />)
    expect(await screen.findByLabelText(t.loadError)).toBeInTheDocument()
  })
})
