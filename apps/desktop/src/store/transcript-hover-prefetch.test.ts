// @vitest-environment jsdom
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { createElement } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { _resetAuthCacheLifecycleForTests, wipeAuthBoundCaches } from '@/lib/auth-cache-lifecycle'
import { wipeSessionListsForGatewaySwitch } from '@/store/gateway-switch'
import type { SessionMessagesResponse } from '@/types/hermes'

import {
  _getHoverPrefetchStatsForTests,
  _setHoverPrefetchFetcherForTests,
  clearTranscriptHoverPrefetch,
  HOVER_PREFETCH_DWELL_MS,
  HOVER_PREFETCH_MAX_CONCURRENT,
  HOVER_PREFETCH_MAX_ENTRIES,
  peekHoverPrefetchedTranscript,
  prefetchTranscript,
  useTranscriptHoverPrefetch
} from './transcript-hover-prefetch'

function makePage(sessionId: string, text = `hello-${sessionId}`): SessionMessagesResponse {
  return {
    messages: [
      {
        content: text,
        id: 1,
        role: 'assistant',
        timestamp: 1000
      }
    ],
    session_id: sessionId
  }
}

function deferred<T>() {
  let resolve!: (value: T) => void
  let reject!: (error: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })

  return { promise, reject, resolve }
}

function HoverRowHarness({
  disabled = false,
  scope = { connectionId: 'local', profile: 'default' },
  sessionId
}: {
  disabled?: boolean
  scope?: { connectionId: string; profile: string }
  sessionId: string
}) {
  const handlers = useTranscriptHoverPrefetch({ disabled, scope, sessionId })

  return createElement(
    'div',
    {
      'data-testid': `row-${sessionId}`,
      onPointerDown: handlers.onPointerDown,
      onPointerEnter: handlers.onPointerEnter,
      onPointerLeave: handlers.onPointerLeave,
      onPointerMove: handlers.onPointerMove
    },
    sessionId
  )
}

beforeEach(() => {
  vi.useFakeTimers()
  window.localStorage.clear()
  _resetAuthCacheLifecycleForTests()
  clearTranscriptHoverPrefetch()
  _setHoverPrefetchFetcherForTests()
})

afterEach(() => {
  cleanup()
  clearTranscriptHoverPrefetch()
  _setHoverPrefetchFetcherForTests()
  _resetAuthCacheLifecycleForTests()
  window.localStorage.clear()
  vi.useRealTimers()
  vi.restoreAllMocks()
})

describe('transcript-hover-prefetch', () => {
  it('arms on pointerenter, fires after 130 ms pointermove dwell, and cancels on rapid leave', async () => {
    const fetcher = vi.fn(async (id: string) => makePage(id))
    _setHoverPrefetchFetcherForTests(fetcher)

    const { getByTestId } = render(createElement(HoverRowHarness, { sessionId: 's-dwell' }))
    const row = getByTestId('row-s-dwell')

    // pointerenter alone must NOT fire (protects stationary cursor over virtualized list).
    fireEvent.pointerEnter(row)
    await act(async () => {
      vi.advanceTimersByTime(500)
    })
    expect(fetcher).not.toHaveBeenCalled()

    // pointermove arms the 130 ms dwell timer; leaving before 130 ms cancels it.
    fireEvent.pointerMove(row)
    await act(async () => {
      vi.advanceTimersByTime(HOVER_PREFETCH_DWELL_MS - 1)
    })
    expect(fetcher).not.toHaveBeenCalled()
    fireEvent.pointerLeave(row)
    await act(async () => {
      vi.advanceTimersByTime(200)
    })
    expect(fetcher).not.toHaveBeenCalled()

    // Full 130 ms dwell fires with passive: true and populates sync click-paint cache.
    fireEvent.pointerEnter(row)
    fireEvent.pointerMove(row)
    await act(async () => {
      vi.advanceTimersByTime(HOVER_PREFETCH_DWELL_MS)
      await Promise.resolve()
    })
    expect(fetcher).toHaveBeenCalledTimes(1)
    expect(fetcher).toHaveBeenCalledWith(
      's-dwell',
      { connectionId: 'local', profile: 'default' },
      { handoff: 'seed', passive: true }
    )

    const cached = peekHoverPrefetchedTranscript('s-dwell', { connectionId: 'local', profile: 'default' })
    expect(cached).toHaveLength(1)
  })

  it('boosts immediately at 0 ms on primary pointerdown (ignoring right-click) and evicts oldest hover when saturated', async () => {
    const d1 = deferred<SessionMessagesResponse>()
    const d2 = deferred<SessionMessagesResponse>()
    const d3 = deferred<SessionMessagesResponse>()
    const calls: Array<{ id: string; passive?: boolean }> = []

    _setHoverPrefetchFetcherForTests(async (id, _scope, opts) => {
      calls.push({ id, passive: opts.passive })

      if (id === 's-hover-1') {
        return d1.promise
      }

      if (id === 's-hover-2') {
        return d2.promise
      }

      return d3.promise
    })

    const scope = { connectionId: 'local', profile: 'default' }
    void prefetchTranscript('s-hover-1', scope, 'hover')
    void prefetchTranscript('s-hover-2', scope, 'hover')
    expect(_getHoverPrefetchStatsForTests().inFlightCount).toBe(HOVER_PREFETCH_MAX_CONCURRENT)

    const { getByTestId } = render(createElement(HoverRowHarness, { sessionId: 's-click' }))
    const row = getByTestId('row-s-click')

    // Right click (button 2) must NOT boost.
    fireEvent.pointerDown(row, { button: 2 })
    expect(calls.some(c => c.id === 's-click')).toBe(false)

    // Primary pointerdown boosts at 0 ms, evicting oldest hover slot.
    fireEvent.pointerDown(row, { button: 0 })
    expect(calls.some(c => c.id === 's-click' && c.passive !== true)).toBe(true)
    expect(_getHoverPrefetchStatsForTests().inFlightCount).toBeLessThanOrEqual(HOVER_PREFETCH_MAX_CONCURRENT)

    d3.resolve(makePage('s-click', 'clicked-body'))
    d1.resolve(makePage('s-hover-1', 'evicted-body'))
    d2.resolve(makePage('s-hover-2', 'kept-body'))
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    // Clicked session is cached; evicted hover-1 was cancelled and discarded.
    expect(peekHoverPrefetchedTranscript('s-click', scope)).toHaveLength(1)
    expect(peekHoverPrefetchedTranscript('s-hover-1', scope)).toBeNull()
    expect(peekHoverPrefetchedTranscript('s-hover-2', scope)).toHaveLength(1)
  })

  it('enforces MAX_CONCURRENT=2 and 24-entry bounded LRU eviction', async () => {
    let active = 0
    let maxActive = 0
    const gates = new Map<string, ReturnType<typeof deferred<SessionMessagesResponse>>>()

    _setHoverPrefetchFetcherForTests(async id => {
      active += 1
      maxActive = Math.max(maxActive, active)
      const g = deferred<SessionMessagesResponse>()
      gates.set(id, g)

      try {
        return await g.promise
      } finally {
        active -= 1
      }
    })

    const scope = { connectionId: 'local', profile: 'default' }
    void prefetchTranscript('c1', scope, 'hover')
    void prefetchTranscript('c2', scope, 'hover')
    void prefetchTranscript('c3', scope, 'hover')
    void prefetchTranscript('c4', scope, 'hover')

    await Promise.resolve()
    expect(maxActive).toBe(HOVER_PREFETCH_MAX_CONCURRENT)
    expect(_getHoverPrefetchStatsForTests().inFlightCount).toBe(HOVER_PREFETCH_MAX_CONCURRENT)

    gates.get('c1')?.resolve(makePage('c1'))
    gates.get('c2')?.resolve(makePage('c2'))
    await Promise.resolve()
    await Promise.resolve()
    await Promise.resolve()

    gates.get('c3')?.resolve(makePage('c3'))
    gates.get('c4')?.resolve(makePage('c4'))
    await Promise.resolve()
    await Promise.resolve()
    expect(maxActive).toBe(HOVER_PREFETCH_MAX_CONCURRENT)

    // 24-entry bounded LRU test.
    clearTranscriptHoverPrefetch()
    _setHoverPrefetchFetcherForTests(async id => makePage(id))

    for (let i = 0; i < HOVER_PREFETCH_MAX_ENTRIES + 6; i += 1) {
      await prefetchTranscript(`lru-${i}`, scope, 'hover')
    }

    const stats = _getHoverPrefetchStatsForTests()
    expect(stats.cacheSize).toBe(HOVER_PREFETCH_MAX_ENTRIES)
    // Oldest 6 entries evicted; newest 24 retained.
    expect(peekHoverPrefetchedTranscript('lru-0', scope)).toBeNull()
    expect(peekHoverPrefetchedTranscript('lru-5', scope)).toBeNull()
    expect(peekHoverPrefetchedTranscript(`lru-${HOVER_PREFETCH_MAX_ENTRIES + 5}`, scope)).toHaveLength(1)
  })

  it('wipes LRU and cancels in-flight prefetches on gateway switch and logout', async () => {
    const inflight = deferred<SessionMessagesResponse>()
    const scope = { connectionId: 'local', profile: 'default' }

    _setHoverPrefetchFetcherForTests(async id => {
      if (id === 's-inflight') {
        return inflight.promise
      }

      return makePage(id)
    })

    await prefetchTranscript('s-cached', scope, 'hover')
    void prefetchTranscript('s-inflight', scope, 'hover')
    expect(peekHoverPrefetchedTranscript('s-cached', scope)).toHaveLength(1)

    // Gateway switch wipes cache & cancels in-flight read.
    wipeSessionListsForGatewaySwitch()
    expect(peekHoverPrefetchedTranscript('s-cached', scope)).toBeNull()
    expect(_getHoverPrefetchStatsForTests().cacheSize).toBe(0)
    expect(_getHoverPrefetchStatsForTests().inFlightCount).toBe(0)

    // Late resolution of pre-switch flight must NOT repopulate LRU.
    inflight.resolve(makePage('s-inflight'))
    await Promise.resolve()
    await Promise.resolve()
    expect(peekHoverPrefetchedTranscript('s-inflight', scope)).toBeNull()

    // Re-populate after switch (tab is still armed), then logout wipes permanently.
    await prefetchTranscript('s-after-switch', scope, 'hover')
    expect(peekHoverPrefetchedTranscript('s-after-switch', scope)).toHaveLength(1)

    wipeAuthBoundCaches({ reason: 'logout' })
    expect(peekHoverPrefetchedTranscript('s-after-switch', scope)).toBeNull()
    expect(_getHoverPrefetchStatsForTests().cacheSize).toBe(0)
  })
})
