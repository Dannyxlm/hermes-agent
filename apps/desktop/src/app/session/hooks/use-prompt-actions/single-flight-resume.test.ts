import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  _resetSettledTurnsForTests,
  captureSettleWatermark,
  noteTurnSettled,
  settledRunning,
  turnSettledSinceAnyView
} from '../use-session-actions/settled-turns'

import { $activeGatewayProfile } from '@/store/profile'
import { $connection } from '@/store/session'

import {
  captureResumeScope,
  clearSingleFlightSessionResumeState,
  registerRecoveredRuntime,
  singleFlightSessionResume,
  takeRecoveredRuntime
} from './single-flight-resume'
import { resumeStoredRuntimeSession, SessionRecoveryAborted, withSessionNotFoundResume } from './utils'

beforeEach(() => {
  _resetSettledTurnsForTests()
})

afterEach(() => {
  clearSingleFlightSessionResumeState()
  vi.restoreAllMocks()
})

describe('singleFlightSessionResume', () => {
  it('two concurrent resume callers for the same stored id produce ONE session.resume RPC', async () => {
    const requestGateway = vi.fn(async (method: string) => {
      expect(method).toBe('session.resume')
      // Yield so both callers are in flight before either resolves.
      await new Promise(resolve => setTimeout(resolve, 10))

      return { session_id: 'rt-fresh' }
    })

    const deps = { requestGateway: requestGateway as never, resolveProfile: async () => undefined }

    const [a, b] = await Promise.all([
      resumeStoredRuntimeSession('stored-a', deps),
      resumeStoredRuntimeSession('stored-a', deps)
    ])

    expect(a).toBe('rt-fresh')
    expect(b).toBe('rt-fresh')
    expect(requestGateway).toHaveBeenCalledTimes(1)
  })

  it('different stored ids still resume independently', async () => {
    const requestGateway = vi.fn(async (_method: string, params?: Record<string, unknown>) => {
      await new Promise(resolve => setTimeout(resolve, 5))

      return { session_id: `rt-${String(params?.session_id)}` }
    })

    const deps = { requestGateway: requestGateway as never, resolveProfile: async () => undefined }

    const [a, b] = await Promise.all([
      resumeStoredRuntimeSession('stored-a', deps),
      resumeStoredRuntimeSession('stored-b', deps)
    ])

    expect(a).toBe('rt-stored-a')
    expect(b).toBe('rt-stored-b')
    expect(requestGateway).toHaveBeenCalledTimes(2)
  })

  it('does not coalesce the same stored id across backend owners', async () => {
    let release!: () => void
    const pending = new Promise<void>(resolve => (release = resolve))

    const runA = vi.fn(async () => {
      await pending

      return { session_id: 'runtime-a' }
    })

    const runB = vi.fn(async () => {
      await pending

      return { session_id: 'runtime-b' }
    })

    const a = singleFlightSessionResume('stored-shared', runA, {
      scope: { connectionId: 'backend-a', profile: 'default' }
    })

    const b = singleFlightSessionResume('stored-shared', runB, {
      scope: { connectionId: 'backend-b', profile: 'default' }
    })

    await vi.waitFor(() => {
      expect(runA).toHaveBeenCalledTimes(1)
      expect(runB).toHaveBeenCalledTimes(1)
    })
    release()

    await expect(Promise.all([a, b])).resolves.toEqual([
      { session_id: 'runtime-a' },
      { session_id: 'runtime-b' }
    ])
  })

  it('coalesces a scoped foreground resume with an unscoped recovery for the same runtime under a non-default profile', async () => {
    const previous = $activeGatewayProfile.get()
    $activeGatewayProfile.set('work')
    // use-session-actions passes the owner scope; submit/rewind recovery and
    // the route resolver pass none. Both dial the same socket, so they must
    // share ONE flight or a wake-up storm mints two runtimes (#91276).
    const run = vi.fn(async () => {
      await new Promise(resolve => setTimeout(resolve, 10))

      return { session_id: 'rt-work' }
    })

    const [scoped, unscoped] = await Promise.all([
      singleFlightSessionResume('stored-work', run, { scope: 'work' }),
      singleFlightSessionResume('stored-work', run)
    ])

    $activeGatewayProfile.set(previous)
    expect(scoped).toEqual({ session_id: 'rt-work' })
    expect(unscoped).toEqual({ session_id: 'rt-work' })
    expect(run).toHaveBeenCalledTimes(1)
  })

  it('a rejected flight is not cached: the next caller retries', async () => {
    const run = vi
      .fn<() => Promise<{ session_id: string }>>()
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce({ session_id: 'rt-second' })

    await expect(singleFlightSessionResume('stored-a', run)).rejects.toThrow('boom')
    await expect(singleFlightSessionResume('stored-a', run)).resolves.toEqual({ session_id: 'rt-second' })
    expect(run).toHaveBeenCalledTimes(2)
  })

  it('shares the flight start watermark with a joiner so a mid-RPC settle keeps the turn idle', async () => {
    const { promise: response, resolve: release } = Promise.withResolvers<{
      running: boolean
      session_id: string
    }>()
    const first = singleFlightSessionResume('stored-coalesce', () => response)
    const flightWatermark = first.settleWatermark

    expect(first.settleWatermark).toBe(captureSettleWatermark())

    // The turn completes while F1 is still reading its snapshot.
    noteTurnSettled('rt-coalesce', false)

    const joinedRun = vi.fn(async () => ({ running: false, session_id: 'rt-coalesce' }))
    const second = singleFlightSessionResume('stored-coalesce', joinedRun)

    expect(second.settleWatermark).toBe(flightWatermark)
    expect(joinedRun).not.toHaveBeenCalled()

    // F1 answers with the pre-settle `running: true` snapshot.
    release({ running: true, session_id: 'rt-coalesce' })
    const resumed = await second
    const completed = () => turnSettledSinceAnyView(resumed.session_id, second.settleWatermark)

    expect(completed()).toBe(true)
    expect(settledRunning(completed, false, resumed.running)).toBe(false)
  })

  it('preserves the earlier flight watermark when a fresh retry races an in-flight resume', async () => {
    const { promise: firstResponse, resolve: releaseFirst } = Promise.withResolvers<{
      running: boolean
      session_id: string
    }>()
    const { promise: retryResponse } = Promise.withResolvers<{
      running: boolean
      session_id: string
    }>()
    const first = singleFlightSessionResume('stored-fresh-race', () => firstResponse)
    const firstWatermark = first.settleWatermark

    noteTurnSettled('rt-fresh-race', false)

    const fresh = singleFlightSessionResume('stored-fresh-race', () => retryResponse, { fresh: true })

    expect(fresh.settleWatermark).toBe(firstWatermark)

    releaseFirst({ running: true, session_id: 'rt-fresh-race' })
    const resumed = await fresh
    const completed = () => turnSettledSinceAnyView(resumed.session_id, fresh.settleWatermark)

    expect(completed()).toBe(true)
    expect(settledRunning(completed, false, resumed.running)).toBe(false)
  })
})

describe('drift-abort recovered-runtime cache', () => {
  it('drift-abort does not strand the recovered runtime — it is registered in the cache', async () => {
    const requestGateway = vi.fn(async (method: string) => {
      if (method === 'session.resume') {
        return { session_id: 'rt-recovered' }
      }

      throw new Error('unexpected call')
    })

    const call = vi.fn(async (liveId: string) => {
      if (liveId === 'rt-dead') {
        throw new Error('session not found: rt-dead')
      }

      return 'ok'
    })

    await expect(
      withSessionNotFoundResume('rt-dead', 'stored-a', call, {
        requestGateway: requestGateway as never,
        resolveProfile: async () => undefined,
        driftReason: () => 'user switched away'
      })
    ).rejects.toThrow(SessionRecoveryAborted)

    // The freshly-minted runtime is NOT abandoned: the next action reuses it.
    expect(takeRecoveredRuntime('stored-a')).toBe('rt-recovered')
    // Take-semantics: consumed exactly once.
    expect(takeRecoveredRuntime('stored-a')).toBeUndefined()
  })

  it('a later non-drifted recovery adopts the cached runtime instead of resuming again', async () => {
    registerRecoveredRuntime('stored-a', 'rt-cached')

    const requestGateway = vi.fn(async () => {
      throw new Error('session.resume must not be called when a cached runtime exists')
    })

    const onRecovered = vi.fn()

    const call = vi.fn(async (liveId: string) => {
      if (liveId === 'rt-dead') {
        throw new Error('session not found: rt-dead')
      }

      return `ran-on-${liveId}`
    })

    const outcome = await withSessionNotFoundResume('rt-dead', 'stored-a', call, {
      requestGateway: requestGateway as never,
      resolveProfile: async () => undefined,
      onRecovered
    })

    expect(outcome).toEqual({ recovered: true, result: 'ran-on-rt-cached', sessionId: 'rt-cached' })
    expect(onRecovered).toHaveBeenCalledWith('rt-cached')
    expect(requestGateway).not.toHaveBeenCalled()
  })

  it('takeRecoveredRuntime skips a cached id the caller already knows is dead', () => {
    registerRecoveredRuntime('stored-a', 'rt-dead')

    expect(takeRecoveredRuntime('stored-a', 'rt-dead')).toBeUndefined()
    expect(takeRecoveredRuntime('stored-a')).toBeUndefined()
  })
})

describe('multiplexed session recovery', () => {
  const a = { connectionId: 'mux', profile: 'front', targetProfile: 'alpha' }
  const b = { ...a, targetProfile: 'beta' }
  const id = 'same-stored'
  const dead = async (live: string) => {
    if (live === 'dead') {
      throw new Error('session not found: dead')
    }

    return live
  }

  it('keeps A and B apart on one host but coalesces the alias of A with its direct profile', async () => {
    const first = vi.fn(async () => 'rt-a')
    const second = vi.fn(async () => 'rt-b')
    const again = vi.fn(async () => 'should not run')
    const results = await Promise.all([
      singleFlightSessionResume(id, first, { scope: a }),
      singleFlightSessionResume(id, second, { scope: b }),
      singleFlightSessionResume(id, again, { scope: { connectionId: 'mux', profile: 'alpha' } })
    ])

    expect(results).toEqual(['rt-a', 'rt-b', 'rt-a'])
    expect(first).toHaveBeenCalledOnce()
    expect(second).toHaveBeenCalledOnce()
    expect(again).not.toHaveBeenCalled()
  })

  it('shares a routed wakeup with the matching foreground flight only', async () => {
    const resume = vi.fn(async () => ({ session_id: 'rt-b' }))
    const foreground = vi.fn(async () => ({ session_id: 'rt-a' }))
    const ownerA = { owner: a, requestGateway: resume as never, resolveProfile: async () => 'alpha' }
    const ownerB = { owner: b, requestGateway: resume as never, resolveProfile: async () => 'beta' }

    const result = await Promise.all([
      singleFlightSessionResume(id, foreground, { scope: a }),
      resumeStoredRuntimeSession(id, ownerA),
      resumeStoredRuntimeSession(id, ownerB)
    ])

    expect(result).toEqual([{ session_id: 'rt-a' }, 'rt-a', 'rt-b'])
    expect(foreground).toHaveBeenCalledOnce()
    expect(resume).toHaveBeenCalledExactlyOnceWith('session.resume', expect.objectContaining({ profile: 'beta' }))
  })

  it('uses the profile discovered on a cold lookup before joining a resume flight', async () => {
    const requestGateway = vi.fn(async (_method: string, params: { profile: string }) => ({
      session_id: `rt-${params.profile}`
    }))
    const resume = (profile: string) => resumeStoredRuntimeSession(id, {
      requestGateway: requestGateway as never, resolveProfile: async () => profile
    })

    expect(await Promise.all([resume('alpha'), resume('beta'), resume('beta')]))
      .toEqual(['rt-alpha', 'rt-beta', 'rt-beta'])
    expect(requestGateway).toHaveBeenCalledTimes(2)
  })

  it('a cold probe keeps the captured host, bypasses a foreign cache and records drift under the discovered profile', async () => {
    const connection = $connection.get()
    const profile = $activeGatewayProfile.get()
    try {
      $connection.set({ connectionId: 'mux', mode: 'remote' } as never)
      $activeGatewayProfile.set('alpha')
      registerRecoveredRuntime(id, 'rt-alpha')
      const requestGateway = vi.fn(async () => ({ session_id: 'rt-beta' }))
      const resolveProfile = vi.fn(async () => {
        $connection.set({ connectionId: 'other', mode: 'remote' } as never)
        return 'beta'
      })

      await expect(withSessionNotFoundResume('dead', id, dead, {
        requestGateway: requestGateway as never, resolveProfile, driftReason: () => 'moved'
      })).rejects.toThrow(SessionRecoveryAborted)

      expect(resolveProfile).toHaveBeenCalledOnce()
      expect(requestGateway).toHaveBeenCalledExactlyOnceWith('session.resume', expect.objectContaining({ profile: 'beta' }))
      expect(takeRecoveredRuntime(id, undefined, captureResumeScope(id, a))).toBe('rt-alpha')
      expect(takeRecoveredRuntime(id, undefined, captureResumeScope(id, b))).toBe('rt-beta')
      expect(takeRecoveredRuntime(id, undefined, captureResumeScope(id, 'beta'))).toBeUndefined()
    } finally {
      $connection.set(connection)
      $activeGatewayProfile.set(profile)
    }
  })

  it('keeps the drift-abort cache on the original profile, even when the gateway switches before the error', async () => {
    const previous = $activeGatewayProfile.get()
    const connection = $connection.get()
    const requestA = vi.fn(async () => ({ session_id: 'rt-a' }))
    const requestB = vi.fn(async () => ({ session_id: 'rt-b' }))
    const ownerA = { owner: a, requestGateway: requestA as never, resolveProfile: async () => 'alpha' }
    const ownerB = { owner: b, requestGateway: requestB as never, resolveProfile: async () => 'beta' }
    try {
      $connection.set({ connectionId: 'mux', mode: 'remote' } as never)
      $activeGatewayProfile.set('alpha')
      const drift = async (live: string) => {
        $activeGatewayProfile.set('beta')
        return dead(live)
      }

      await expect(withSessionNotFoundResume('dead', id, drift, {
        ...ownerA, driftReason: () => 'changed'
      })).rejects.toThrow(SessionRecoveryAborted)

      const next = await withSessionNotFoundResume('dead', id, dead, ownerB)
      const original = await withSessionNotFoundResume('dead', id, dead, ownerA)
      expect([next.result, original.result]).toEqual(['rt-b', 'rt-a'])
      expect(requestB).toHaveBeenCalledOnce()
      expect(requestA).toHaveBeenCalledOnce()
    } finally {
      $activeGatewayProfile.set(previous)
      $connection.set(connection)
    }
  })

  it('never consumes a recovered runtime on another host with the same profile', () => {
    const connection = $connection.get()
    try {
      $connection.set({ connectionId: 'source-a', mode: 'remote' } as never)
      registerRecoveredRuntime(id, 'rt-a')
      $connection.set({ connectionId: 'source-b', mode: 'remote' } as never)
      expect(takeRecoveredRuntime(id)).toBeUndefined()
      $connection.set({ connectionId: 'source-a', mode: 'remote' } as never)
      expect(takeRecoveredRuntime(id)).toBe('rt-a')
      expect(takeRecoveredRuntime(id)).toBeUndefined()
    } finally {
      $connection.set(connection)
    }
  })
})

it('captures the ambient source before a stale request yields, preserving the original drifted runtime', async () => {
  const previous = $activeGatewayProfile.get()
  const id = 'drift-before-error'
  try {
    $activeGatewayProfile.set('alpha')
    const call = async () => {
      $activeGatewayProfile.set('beta')
      throw new Error('session not found: dead')
    }
    const requestGateway = vi.fn(async () => ({ session_id: 'rt-original' }))

    await expect(withSessionNotFoundResume('dead', id, call, {
      requestGateway: requestGateway as never,
      resolveProfile: async () => 'alpha',
      driftReason: () => 'changed'
    })).rejects.toThrow(SessionRecoveryAborted)
    expect(takeRecoveredRuntime(id)).toBeUndefined()
    $activeGatewayProfile.set('alpha')
    expect(takeRecoveredRuntime(id)).toBe('rt-original')
  } finally {
    $activeGatewayProfile.set(previous)
  }
})
