/**
 * MSW server for component tests (started in setup.ts). Each test declares its API answers
 * with `mockApi(...)`; they are reset after every test. A request without a handler fails
 * the test (checked in setup.ts).
 */
import { http, HttpResponse, type RequestHandler } from 'msw'
import { setupServer } from 'msw/node'
import { fixtureInsights } from '@/features/digests/review.fixture'

/**
 * Initial handlers (kept by resetHandlers): M8-13 AI model list. Empty, so the model picker
 * stays hidden and requests carry no `model` unless a test mocks its own list.
 */
const DEFAULTS: RequestHandler[] = [
  // M8-14 Home charts: empty unless a test mocks its own data.
  http.get('/api/dashboard/charts', ({ request }) => {
    const url = new URL(request.url)
    return HttpResponse.json({
      from: url.searchParams.get('from'),
      to: url.searchParams.get('to'),
      currency: null,
      trades: 0,
      equity: [],
      daily: [],
      rolling: [],
      rolling_window: 20,
    })
  }),
  // Bias target periods (new bias note): a Friday before the 16:00 close unless a test mocks its own.
  http.get('/api/bias/targets', () =>
    HttpResponse.json({
      now: '2026-11-06T10:00:00Z',
      pre_london: { previous: '2026-11-05', target: '2026-11-06', next: '2026-11-09' },
      pre_ny: { previous: '2026-11-05', target: '2026-11-06', next: '2026-11-09' },
      weekly: { previous: '2026-10-26', target: '2026-11-02', next: '2026-11-09' },
      monthly: { previous: '2026-10-01', target: '2026-11-01', next: '2026-12-01' },
    }),
  ),
  // Sidebar badge «Дайджести»: nothing new unless a test mocks its own count.
  http.get('/api/digests/unviewed', () => HttpResponse.json({ count: 0 })),
  // Digest «Усі знахідки» (owner 2026-12-07): no findings unless a test mocks its own.
  http.get('/api/digests/:id/insights', () => HttpResponse.json(fixtureInsights())),
  http.get('/api/ai/models', () =>
    HttpResponse.json({
      models: [],
      defaults: { trade_extraction: 'claude-sonnet-5-5', bias_extraction: 'claude-sonnet-5-5', digest_summary: 'claude-opus-5-5' },
    }),
  ),
]

export const server = setupServer(...DEFAULTS)

/** Requests that reached no handler in the current test. */
export const unhandledRequests: string[] = []

/** Declare the API answers for the current test. */
export function mockApi(...handlers: RequestHandler[]): void {
  server.use(...handlers)
}
