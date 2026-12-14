import { describe, expect, it, vi } from 'vitest'

import { $activeGatewayProfile } from '@/store/profile'
import { $connection } from '@/store/session'

import { resolveSessionOwner } from '../use-session-actions/utils'

import { resolveTargetSessionId } from './resolve-target-session'
import { captureResumeScope, clearSingleFlightSessionResumeState, registerRecoveredRuntime } from './single-flight-resume'

vi.mock('../use-session-actions/utils', () => ({
  resolveSessionOwner: vi.fn(async () => 'work')
}))

const RECOVERED = 'rt-recovered'
const STORED = 'stored-goal-session'

function deps(overrides: Partial<Parameters<typeof resolveTargetSessionId>[0]> = {}) {
  return {
    activeRuntimeId: null,
    createSession: vi.fn(async () => 'rt-brand-new'),
    getRuntimeIdForStoredSession: () => null,
    requestGateway: vi.fn(async () => ({ session_id: RECOVERED })) as never,
    routedStoredSessionId: null,
    selectedStoredSessionId: null,
    ...overrides
  }
}

describe('resolveTargetSessionId', () => {
  it('resumes the routed stored session instead of minting a new one when the runtime binding is gone', async () => {
    // The exact condition behind "/goal status says No active goal": the
    // runtime binding was cleared (profile swap / reconnect / orphan-reap) but
    // the durable route still names the chat carrying the goal.
    const createSession = vi.fn(async () => 'rt-brand-new-WRONG')
    const requestGateway = vi.fn(async () => ({ session_id: RECOVERED }))

    const resolved = await resolveTargetSessionId(
      deps({ createSession, requestGateway: requestGateway as never, routedStoredSessionId: STORED })
    )

    expect(resolved).toBe(RECOVERED)
    expect(createSession).not.toHaveBeenCalled()
    expect(requestGateway).toHaveBeenCalledWith('session.resume', {
      session_id: STORED,
      source: 'desktop',
      profile: 'work',
      omit_messages: true
    })
  })

  it('reuses the live runtime id when the cache confirms it owns the targeted stored session', async () => {
    const createSession = vi.fn(async () => 'rt-brand-new-WRONG')
    const requestGateway = vi.fn(async () => ({ session_id: 'rt-resume-WRONG' }))

    const resolved = await resolveTargetSessionId(
      deps({
        activeRuntimeId: RECOVERED,
        createSession,
        getRuntimeIdForStoredSession: () => RECOVERED,
        requestGateway: requestGateway as never,
        selectedStoredSessionId: STORED
      })
    )

    expect(resolved).toBe(RECOVERED)
    expect(createSession).not.toHaveBeenCalled()
    expect(requestGateway).not.toHaveBeenCalled()
  })

  it('rejects a stale runtime id the route does not bind to the targeted session', async () => {
    // A stale ref left over from the previous profile must not capture the
    // command — that runs it against another profile's session. The durable
    // route outranks the ref here.
    const resolved = await resolveTargetSessionId(
      deps({
        activeRuntimeId: 'rt-wrong-profile',
        getRuntimeIdForStoredSession: () => null,
        routedStoredSessionId: STORED,
        selectedStoredSessionId: STORED
      })
    )

    expect(resolved).toBe(RECOVERED)
  })

  it('honors an explicit runtime id above everything else', async () => {
    const createSession = vi.fn(async () => 'rt-brand-new-WRONG')
    const requestGateway = vi.fn(async () => ({ session_id: 'rt-resume-WRONG' }))

    const resolved = await resolveTargetSessionId(
      deps({
        createSession,
        explicitRuntimeId: 'rt-explicit',
        requestGateway: requestGateway as never,
        routedStoredSessionId: STORED
      })
    )

    expect(resolved).toBe('rt-explicit')
    expect(createSession).not.toHaveBeenCalled()
    expect(requestGateway).not.toHaveBeenCalled()
  })

  it('creates a session only for a genuine new-chat draft', async () => {
    const createSession = vi.fn(async () => 'rt-brand-new')

    const resolved = await resolveTargetSessionId(deps({ createSession }))

    expect(resolved).toBe('rt-brand-new')
    expect(createSession).toHaveBeenCalledTimes(1)
  })

  it('reuses the live runtime for a new-chat draft without creating a second session', async () => {
    const createSession = vi.fn(async () => 'rt-brand-new-WRONG')

    const resolved = await resolveTargetSessionId(deps({ activeRuntimeId: 'rt-live', createSession }))

    expect(resolved).toBe('rt-live')
    expect(createSession).not.toHaveBeenCalled()
  })

  it('returns null rather than forking when a targeted durable session cannot be rebound', async () => {
    const createSession = vi.fn(async () => 'rt-brand-new-WRONG')

    const requestGateway = vi.fn(async () => {
      throw new Error('4007 session not found')
    })

    const resolved = await resolveTargetSessionId(
      deps({ createSession, requestGateway: requestGateway as never, routedStoredSessionId: STORED })
    )

    expect(resolved).toBeNull()
    expect(createSession).not.toHaveBeenCalled()
  })

  it('prefers the routed stored session over a differing selected one', async () => {
    const requestGateway = vi.fn(async () => ({ session_id: RECOVERED }))

    await resolveTargetSessionId(
      deps({
        requestGateway: requestGateway as never,
        routedStoredSessionId: STORED,
        selectedStoredSessionId: 'stored-stale-selection'
      })
    )

    expect(requestGateway).toHaveBeenCalledWith('session.resume', expect.objectContaining({ session_id: STORED }))
  })
})

it('keeps a slash command on its pinned target when the ambient profile owns the same stored id', async () => {
  const connection = $connection.get()
  const profile = $activeGatewayProfile.get()
  const owner = { connectionId: 'mux', profile: 'front', targetProfile: 'beta' }
  const requestGateway = vi.fn(async () => ({ session_id: 'rt-beta' }))
  try {
    $connection.set({ connectionId: 'mux', mode: 'remote' } as never)
    $activeGatewayProfile.set('alpha')
    registerRecoveredRuntime(STORED, 'rt-alpha')

    const selected = deps({ routedStoredSessionId: STORED, requestGateway: requestGateway as never })
    expect(await resolveTargetSessionId({ ...selected, owner })).toBe('rt-beta')
    expect(requestGateway).toHaveBeenCalledExactlyOnceWith('session.resume', expect.objectContaining({ profile: 'beta' }))
    // A cold slash command's probe can identify a different machine with
    // the same profile. It must not claim the ambient host's cached runtime.
    const other = { connectionId: 'other', profile: 'front', targetProfile: 'alpha' }
    registerRecoveredRuntime(STORED, 'rt-other', captureResumeScope(STORED, other))
    vi.mocked(resolveSessionOwner).mockResolvedValueOnce(other)
    expect(await resolveTargetSessionId(selected)).toBe('rt-other')
    expect(await resolveTargetSessionId({ ...selected, owner: 'alpha' })).toBe('rt-alpha')
    expect(requestGateway).toHaveBeenCalledOnce()
  } finally {
    clearSingleFlightSessionResumeState()
    $connection.set(connection)
    $activeGatewayProfile.set(profile)
  }
})
