/** Digests API hooks (docs/api.md "Digests API"). */
import { useEffect } from 'react'
import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { ApiError, apiGet, apiRequest, isApiError } from '@/api/client'
import { aiKeys } from '@/features/ai/api'
import { dashboardKeys } from '@/features/dashboard/api'
import { uk } from '@/i18n/uk'
import { showErrorToast } from '@/lib/errors'
import type { DigestInsights } from './reviewTypes'
import type { Digest, DigestKind, DigestListItem, ReviewInput } from './types'

/** Generating a snapshot reads the period and the norm window; allow more than the default 10 s. */
const GENERATE_TIMEOUT_MS = 30_000
/** Up to two Claude calls on the server (one schema retry, 30 s budget each); leave room for the DB and network. */
const AI_REVIEW_TIMEOUT_MS = 90_000

export const digestKeys = {
  all: ['digests'] as const,
  lists: ['digests', 'list'] as const,
  list: (kind: DigestKind) => ['digests', 'list', kind] as const,
  period: (kind: DigestKind, date: string) => ['digests', 'period', kind, date] as const,
  unviewed: ['digests', 'unviewed'] as const,
  insightsOf: (id: number) => ['digests', 'insights', id] as const,
  insights: (id: number, accountId: number | null) => ['digests', 'insights', id, accountId ?? 'all'] as const,
}

const UNVIEWED_POLL_MS = 60_000

/** Menu badge: closed weeks and months whose digest was not opened yet. */
export function useUnviewedDigests() {
  return useQuery({
    queryKey: digestKeys.unviewed,
    queryFn: ({ signal }) => apiGet<{ count: number }>('/digests/unviewed', { signal, timeoutMs: 5_000 }),
    refetchInterval: UNVIEWED_POLL_MS,
    retry: false,
    meta: { silentError: true },
  })
}

/**
 * Reports that the digest page was opened (any account view). The server keeps the first opening of
 * a closed period and ignores a running one, so an already viewed digest is not reported again.
 */
export function useReportViewed(digest: Digest) {
  const queryClient = useQueryClient()
  const { mutate } = useMutation({
    mutationFn: (id: number) => apiRequest<Digest>(`/digests/${id}/viewed`, { method: 'POST' }),
    meta: { silentError: true },
    onSuccess: ({ kind, period_start, viewed_at }) => {
      if (viewed_at === null) return undefined
      // Only the date: a regenerate or AI answer that came in meanwhile is not overwritten.
      queryClient.setQueryData<Digest>(digestKeys.period(kind, period_start), (old) => old && { ...old, viewed_at })
      return Promise.all([
        queryClient.invalidateQueries({ queryKey: digestKeys.unviewed }),
        queryClient.invalidateQueries({ queryKey: digestKeys.lists }),
      ])
    },
    onError: showErrorToast,
  })
  const { id, generated_at } = digest
  const pending = digest.viewed_at === null
  useEffect(() => {
    if (pending) mutate(id)
    // generated_at: a page left open over the period end reports again after «Оновити».
  }, [id, generated_at, pending, mutate])
}

export function useDigestList(kind: DigestKind) {
  return useQuery({
    queryKey: digestKeys.list(kind),
    queryFn: ({ signal }) => apiGet<{ items: DigestListItem[] }>('/digests', { signal, query: { kind } }),
  })
}

function generateDigest(kind: DigestKind, date: string): Promise<Digest> {
  return apiRequest<Digest>('/digests', { method: 'POST', body: { kind, date }, timeoutMs: GENERATE_TIMEOUT_MS })
}

/**
 * The digest of a period: `GET by-period`; on 404 it is created on demand (`POST`), so a virtual
 * list row or the Home suggestion opens a full digest. Errors (409 mixed_currency, 422
 * period_in_future) get the global toast and the page's inline error state.
 */
export function usePeriodDigest(kind: DigestKind, date: string) {
  const queryClient = useQueryClient()
  return useQuery({
    queryKey: digestKeys.period(kind, date),
    queryFn: async ({ signal }) => {
      try {
        return await apiGet<Digest>('/digests/by-period', { signal, query: { kind, date } })
      } catch (error) {
        if (!isApiError(error) || error.status !== 404) throw error
      }
      const created = await generateDigest(kind, date)
      void queryClient.invalidateQueries({ queryKey: digestKeys.lists })
      return created
    },
    retry: false,
  })
}

function afterWrite(queryClient: QueryClient, digest: Digest) {
  queryClient.setQueryData(digestKeys.period(digest.kind, digest.period_start), digest)
  return Promise.all([
    queryClient.invalidateQueries({ queryKey: digestKeys.lists }),
    queryClient.invalidateQueries({ queryKey: dashboardKeys.suggestion }),
  ])
}

/** «Оновити»: POST regenerates the snapshot; review texts and ai_summary are kept by the server. */
export function useRegenerateDigest() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (digest: Digest) => generateDigest(digest.kind, digest.period_start),
    meta: { silentError: true },
    onSuccess: (digest) => {
      toast(uk.digests.page.regenerated, { id: 'digest-regenerated' })
      return Promise.all([
        afterWrite(queryClient, digest),
        queryClient.invalidateQueries({ queryKey: digestKeys.insightsOf(digest.id) }),
      ])
    },
    onError: showErrorToast,
  })
}

/** PATCH the three review texts (`""` clears a field on the server). */
export function useSaveReview(id: number) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (input: ReviewInput) => apiRequest<Digest>(`/digests/${id}`, { method: 'PATCH', body: input }),
    meta: { silentError: true },
    onSuccess: (digest) => {
      toast(uk.digests.review.saved, { id: 'digest-review-saved' })
      return afterWrite(queryClient, digest)
    },
    onError: showErrorToast,
  })
}

/** A client-side timeout is shown as the AI timeout, not as "server unavailable" (as in M2 extraction). */
async function requestAiReview(id: number, model?: string): Promise<Digest> {
  try {
    return await apiRequest<Digest>(`/digests/${id}/ai-review`, {
      method: 'POST',
      timeoutMs: AI_REVIEW_TIMEOUT_MS,
      ...(model === undefined ? {} : { body: { model } }),
    })
  } catch (error) {
    if (isApiError(error) && error.code === 'timeout') {
      throw new ApiError('ai_error', error.message, 0, { kind: 'timeout' })
    }
    throw error
  }
}

/**
 * Deterministic findings of a digest (`GET /digests/{id}/insights`, no AI): computed on request from
 * the current trades; `accountId` null = «Усі рахунки». Errors: global toast + the section's retry.
 */
export function useDigestInsights(id: number, accountId: number | null) {
  return useQuery({
    queryKey: digestKeys.insights(id, accountId),
    queryFn: ({ signal }) =>
      apiGet<DigestInsights>(`/digests/${id}/insights`, {
        signal,
        ...(accountId === null ? {} : { query: { account_id: accountId } }),
      }),
  })
}

/** «Огляд від ШІ» (owner 2026-12-07): only on button press; the returned digest replaces the cached one. */
export function useDigestAiReview() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: ({ digest, model }: { digest: Digest; model?: string }) => requestAiReview(digest.id, model),
    // The section shows the error inline and raises its own toast with the review-specific text.
    meta: { silentError: true },
    onSuccess: (digest) =>
      Promise.all([
        afterWrite(queryClient, digest),
        queryClient.invalidateQueries({ queryKey: digestKeys.insightsOf(digest.id) }),
      ]),
    onSettled: () => queryClient.invalidateQueries({ queryKey: aiKeys.usage }),
  })
}
