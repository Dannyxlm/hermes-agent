import { type PointerEvent, useCallback, useEffect, useRef } from 'react'

import { getLatestSessionMessages } from '@/api/sessions'
import {
  currentAuthCacheEpoch,
  ensureAuthCacheAccess,
  registerAuthBoundCacheWiper,
  subscribeAuthCacheWipe
} from '@/lib/auth-cache-lifecycle'
import { type ChatMessage, toChatMessages } from '@/lib/chat-messages'
import { readSwrIdbTranscriptTail } from '@/lib/swr-idb'
import type { TranscriptTailScope } from '@/store/transcript-tail-cache'
import type { SessionMessagesResponse } from '@/types/hermes'

/** Pointermove-armed hover dwell before firing a speculative transcript read. */
export const HOVER_PREFETCH_DWELL_MS = 130
/** Maximum concurrent speculative hover/pointerdown transcript reads. */
export const HOVER_PREFETCH_MAX_CONCURRENT = 2
/** Bounded LRU capacity of pre-parsed transcript tails held in memory. */
export const HOVER_PREFETCH_MAX_ENTRIES = 24
/** Maximum age of a cached hover-prefetched entry before it is considered stale. */
export const HOVER_PREFETCH_TTL_MS = 60_000

export type HoverPrefetchPriority = 'hover' | 'pointerdown'

export interface HoverPrefetchEntry {
  epoch: number
  messages: ChatMessage[]
  page: SessionMessagesResponse
  savedAt: number
  scope: TranscriptTailScope
  sessionId: string
}

interface InFlightPrefetch {
  cancelled: boolean
  epoch: number
  generation: number
  key: string
  priority: HoverPrefetchPriority
  promise: Promise<HoverPrefetchEntry | null>
  scope: TranscriptTailScope
  sessionId: string
  startedAt: number
}

interface QueuedPrefetch {
  epoch: number
  generation: number
  key: string
  priority: HoverPrefetchPriority
  scope: TranscriptTailScope
  sessionId: string
}

type PrefetchFetcher = (
  sessionId: string,
  scope: TranscriptTailScope,
  options: { handoff: 'seed'; passive?: boolean }
) => Promise<SessionMessagesResponse>

const lruCache = new Map<string, HoverPrefetchEntry>()
const inFlight = new Map<string, InFlightPrefetch>()
const pendingQueue: QueuedPrefetch[] = []
let prefetchGeneration = 0

let fetcher: PrefetchFetcher = (sessionId, scope, options) => getLatestSessionMessages(sessionId, scope, options)

function normalizeScopeKey(scope: TranscriptTailScope): { connectionId: string; profile: string } | null {
  if (typeof scope === 'string') {
    const profile = scope.trim()

    return profile ? { connectionId: '', profile } : null
  }

  if (!scope) {
    return null
  }

  return {
    connectionId: String(scope.connectionId ?? '').trim(),
    profile: String(scope.profile ?? '').trim() || 'default'
  }
}

export function hoverPrefetchKey(sessionId: string, scope: TranscriptTailScope | undefined): null | string {
  const id = (sessionId ?? '').trim()

  if (!id || !scope) {
    return null
  }

  const normalized = normalizeScopeKey(scope)

  if (!normalized) {
    return null
  }

  return JSON.stringify([normalized.connectionId, normalized.profile, id])
}

function touchLruEntry(key: string, entry: HoverPrefetchEntry): void {
  lruCache.delete(key)
  lruCache.set(key, entry)

  while (lruCache.size > HOVER_PREFETCH_MAX_ENTRIES) {
    const oldest = lruCache.keys().next().value

    if (oldest === undefined) {
      break
    }

    lruCache.delete(oldest)
  }
}

function removeQueuedKey(key: string): void {
  const index = pendingQueue.findIndex(item => item.key === key)

  if (index !== -1) {
    pendingQueue.splice(index, 1)
  }
}

function evictOldestHoverInFlight(): boolean {
  let oldest: InFlightPrefetch | null = null

  for (const entry of inFlight.values()) {
    if (entry.priority === 'hover' && (!oldest || entry.startedAt < oldest.startedAt)) {
      oldest = entry
    }
  }

  if (!oldest) {
    return false
  }

  oldest.cancelled = true
  inFlight.delete(oldest.key)

  return true
}

function drainQueue(): void {
  while (inFlight.size < HOVER_PREFETCH_MAX_CONCURRENT && pendingQueue.length > 0) {
    const next = pendingQueue.shift()!

    if (next.generation !== prefetchGeneration) {
      continue
    }

    if (!ensureAuthCacheAccess(next.epoch)) {
      continue
    }

    if (inFlight.has(next.key) || peekValidCacheEntry(next.key)) {
      continue
    }

    void startFetch(next.key, next.sessionId, next.scope, next.priority, next.epoch, next.generation)
  }
}

function startFetch(
  key: string,
  sessionId: string,
  scope: TranscriptTailScope,
  priority: HoverPrefetchPriority,
  epoch: number,
  generation: number
): Promise<HoverPrefetchEntry | null> {
  const record: InFlightPrefetch = {
    cancelled: false,
    epoch,
    generation,
    key,
    priority,
    promise: Promise.resolve(null),
    scope,
    sessionId,
    startedAt: Date.now()
  }

  let fetchPromise: Promise<SessionMessagesResponse>

  try {
    fetchPromise = fetcher(sessionId, scope, {
      handoff: 'seed',
      ...(priority === 'hover' ? { passive: true } : {})
    })
  } catch (error) {
    fetchPromise = Promise.reject(error)
  }

  const promise = fetchPromise
    .then(page => {
      if (
        record.cancelled ||
        record.generation !== prefetchGeneration ||
        !ensureAuthCacheAccess(epoch) ||
        !page ||
        !Array.isArray(page.messages)
      ) {
        return null
      }

      const messages = toChatMessages(page.messages)

      if (messages.length === 0) {
        return null
      }

      const entry: HoverPrefetchEntry = {
        epoch,
        messages,
        page,
        savedAt: Date.now(),
        scope,
        sessionId
      }

      touchLruEntry(key, entry)

      return entry
    })
    .catch(() => null)
    .finally(() => {
      if (inFlight.get(key) === record) {
        inFlight.delete(key)
      }

      drainQueue()
    })

  record.promise = promise
  inFlight.set(key, record)

  return promise
}

function peekValidCacheEntry(key: string): HoverPrefetchEntry | null {
  if (!ensureAuthCacheAccess()) {
    return null
  }

  const entry = lruCache.get(key)

  if (!entry) {
    return null
  }

  const epoch = currentAuthCacheEpoch()

  if (entry.epoch !== epoch || Date.now() - entry.savedAt > HOVER_PREFETCH_TTL_MS) {
    lruCache.delete(key)

    return null
  }

  // Refresh LRU recency on hit.
  lruCache.delete(key)
  lruCache.set(key, entry)

  return entry
}

/**
 * Trigger a speculative transcript prefetch for `(sessionId, scope)`.
 *
 * - Enforces `HOVER_PREFETCH_MAX_CONCURRENT = 2`.
 * - `'pointerdown'` (`0 ms` boost) evicts the oldest in-flight `'hover'` read
 *   if all slots are occupied so the clicked chat starts immediately.
 */
export function prefetchTranscript(
  sessionId: string,
  scope: TranscriptTailScope | undefined,
  priority: HoverPrefetchPriority = 'hover'
): Promise<HoverPrefetchEntry | null> {
  const key = hoverPrefetchKey(sessionId, scope)

  if (!key || !scope || !ensureAuthCacheAccess()) {
    return Promise.resolve(null)
  }

  const cached = peekValidCacheEntry(key)

  if (cached) {
    return Promise.resolve(cached)
  }

  const existing = inFlight.get(key)

  if (existing) {
    if (priority === 'pointerdown') {
      existing.priority = 'pointerdown'
    }

    return existing.promise
  }

  const epoch = currentAuthCacheEpoch()
  const generation = prefetchGeneration

  if (inFlight.size >= HOVER_PREFETCH_MAX_CONCURRENT) {
    if (priority === 'pointerdown' && evictOldestHoverInFlight()) {
      removeQueuedKey(key)

      return startFetch(key, sessionId, scope, priority, epoch, generation)
    }

    // Queue bounded work; pointerdown jumps to the front of the queue.
    removeQueuedKey(key)
    const queued: QueuedPrefetch = { epoch, generation, key, priority, scope, sessionId }

    if (priority === 'pointerdown') {
      pendingQueue.unshift(queued)
    } else {
      pendingQueue.push(queued)
      // Keep pending queue bounded so rapid sweeps don't accumulate unboundedly.
      while (pendingQueue.length > HOVER_PREFETCH_MAX_CONCURRENT) {
        pendingQueue.shift()
      }
    }

    return Promise.resolve(null)
  }

  return startFetch(key, sessionId, scope, priority, epoch, generation)
}

/** Cancel a pending or in-flight hover prefetch (e.g. on rapid pointer leave). */
export function cancelHoverPrefetch(sessionId: string, scope: TranscriptTailScope | undefined): void {
  const key = hoverPrefetchKey(sessionId, scope)

  if (!key) {
    return
  }

  removeQueuedKey(key)
  const active = inFlight.get(key)

  if (active && active.priority === 'hover') {
    active.cancelled = true
    inFlight.delete(key)
    drainQueue()
  }
}

/** Synchronous click-paint read of a hover-prefetched transcript tail (`<1 ms`). */
export function peekHoverPrefetchedTranscript(
  sessionId: string,
  scope: TranscriptTailScope | undefined
): ChatMessage[] | null {
  const key = hoverPrefetchKey(sessionId, scope)

  if (!key) {
    return null
  }

  return peekValidCacheEntry(key)?.messages ?? null
}

export interface EarlyTranscriptPreview {
  prepareColdTail: (
    provisional: { messages: ChatMessage[] | null; paint: (scope: TranscriptTailScope | undefined) => void },
    scope: TranscriptTailScope | undefined
  ) => {
    clearCachedTailPaint: () => void
    getCachedTailPaint: () => ChatMessage[] | null
    viewMessagesForReconcile: () => ChatMessage[]
  }
}

/**
 * Paint a clicked chat synchronously from the hover-prefetch LRU, falling back
 * to an async principal-scoped IDB tail read when the view is still empty.
 */
export function paintHoverOrIdbTranscriptPreview(input: {
  getMessages: () => ChatMessage[]
  isCurrent: () => boolean
  resumedSameSelectedSession: boolean
  scope: TranscriptTailScope | undefined
  setMessages: (messages: ChatMessage[]) => void
  storedSessionId: string
}): EarlyTranscriptPreview {
  let painted: ChatMessage[] | null = null

  if (!input.resumedSameSelectedSession && input.getMessages().length === 0 && input.scope) {
    const prefetched = peekHoverPrefetchedTranscript(input.storedSessionId, input.scope)

    if (prefetched && prefetched.length > 0) {
      painted = prefetched
      input.setMessages(prefetched)
    } else {
      void readSwrIdbTranscriptTail(input.storedSessionId, input.scope).then(idbTail => {
        if (idbTail && idbTail.length > 0 && input.isCurrent() && input.getMessages().length === 0) {
          painted = idbTail
          input.setMessages(idbTail)
        }
      })
    }
  }

  return {
    prepareColdTail: (provisional, scope) => {
      if (
        !input.resumedSameSelectedSession &&
        input.getMessages().length > 0 &&
        input.getMessages() !== (provisional.messages ?? painted)
      ) {
        input.setMessages([])
      }

      provisional.paint(scope)
      let cachedTailPaint = provisional.messages ?? painted

      return {
        clearCachedTailPaint: () => {
          cachedTailPaint = null
        },
        getCachedTailPaint: () => cachedTailPaint,
        viewMessagesForReconcile: () => {
          const current = input.getMessages()

          return cachedTailPaint !== null && current === cachedTailPaint ? [] : current
        }
      }
    }
  }
}

/** Wipe the hover-prefetch LRU and cancel every queued/in-flight read (logout,
 *  401, cross-tab wipe, account change, gateway switch). */
export function clearTranscriptHoverPrefetch(): void {
  prefetchGeneration += 1
  pendingQueue.length = 0

  for (const active of inFlight.values()) {
    active.cancelled = true
  }

  inFlight.clear()
  lruCache.clear()
}

export interface UseTranscriptHoverPrefetchOptions {
  disabled?: boolean
  scope: TranscriptTailScope | undefined
  sessionId: string
}

/**
 * Pointermove-armed `130 ms` hover dwell + `onPointerDown` `0 ms` boost hook.
 *
 * Mirrors `useProfilePrewarm`: `pointerenter` alone only arms the hover so a
 * stationary cursor over a scrolling/virtualized list never triggers spurious
 * reads. A real `pointermove` starts the `130 ms` dwell timer; `pointerleave`
 * cancels the timer and any in-flight hover read; primary `pointerdown` boosts
 * immediately at `0 ms`.
 */
export function useTranscriptHoverPrefetch({ disabled = false, scope, sessionId }: UseTranscriptHoverPrefetchOptions) {
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null)
  const armedRef = useRef(false)
  const sessionIdRef = useRef(sessionId)
  const scopeRef = useRef(scope)
  const disabledRef = useRef(disabled)
  sessionIdRef.current = sessionId
  scopeRef.current = scope
  disabledRef.current = disabled

  const cancel = useCallback(() => {
    armedRef.current = false

    if (timerRef.current !== null) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }

    cancelHoverPrefetch(sessionIdRef.current, scopeRef.current)
  }, [])

  useEffect(() => cancel, [cancel, sessionId])

  const onPointerEnter = useCallback(() => {
    if (disabledRef.current) {
      return
    }

    if (timerRef.current !== null) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }

    armedRef.current = true
  }, [])

  const onPointerMove = useCallback(() => {
    if (disabledRef.current || !armedRef.current || timerRef.current !== null) {
      return
    }

    timerRef.current = setTimeout(() => {
      timerRef.current = null
      armedRef.current = false

      if (!disabledRef.current) {
        void prefetchTranscript(sessionIdRef.current, scopeRef.current, 'hover')
      }
    }, HOVER_PREFETCH_DWELL_MS)
  }, [])

  const onPointerLeave = useCallback(() => {
    cancel()
  }, [cancel])

  const onPointerDown = useCallback((event?: PointerEvent<HTMLElement>) => {
    if (disabledRef.current) {
      return
    }

    if (event && event.button !== 0) {
      return
    }

    armedRef.current = false

    if (timerRef.current !== null) {
      clearTimeout(timerRef.current)
      timerRef.current = null
    }

    void prefetchTranscript(sessionIdRef.current, scopeRef.current, 'pointerdown')
  }, [])

  return { onPointerDown, onPointerEnter, onPointerLeave, onPointerMove }
}

/** Diagnostics / test inspection helpers. */
export function _getHoverPrefetchStatsForTests(): {
  cacheKeys: string[]
  cacheSize: number
  inFlightCount: number
  queuedCount: number
} {
  return {
    cacheKeys: [...lruCache.keys()],
    cacheSize: lruCache.size,
    inFlightCount: inFlight.size,
    queuedCount: pendingQueue.length
  }
}

export function _setHoverPrefetchFetcherForTests(customFetcher?: PrefetchFetcher): void {
  fetcher = customFetcher ?? ((sessionId, scope, options) => getLatestSessionMessages(sessionId, scope, options))
}

registerAuthBoundCacheWiper({
  id: 'transcript-hover-prefetch',
  wipeMemory: clearTranscriptHoverPrefetch,
  wipeStorage: clearTranscriptHoverPrefetch
})

subscribeAuthCacheWipe(() => {
  clearTranscriptHoverPrefetch()
})
