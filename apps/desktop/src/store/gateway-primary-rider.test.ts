// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { deferred } from '@/test/deferred'

// gatewayRouteState keys a profile that rode the shared primary socket as
// `primary:<profile>`. That hint belongs to the primary socket it was learned
// on: after a soft re-home (connection apply) the same profile may be served by
// a different backend, and keying it under the new primary would merge two
// owners into one roster source and skip a backend.

vi.mock('@/hermes', () => ({
  setApiRequestConnection: vi.fn(),
  HermesGateway: class {
    connectionState = 'closed'
    connect = vi.fn()
    close = vi.fn()
    onEvent = vi.fn(() => () => {})
    onState = vi.fn(() => () => {})
  }
}))
vi.mock('@/store/session', () => ({ setConnection: vi.fn(), setGatewayState: vi.fn() }))
vi.mock('@/store/notify-baseline', () => ({ markNativeNotifyBaseline: vi.fn() }))

const {
  closeSecondaryGateways,
  configureGatewayRegistry,
  ensureGatewayForProfile,
  gatewayRouteState,
  requestGatewayForProfile,
  setPrimaryGateway,
  setPrimaryGatewayConnectionId
} = await import('./gateway')

const shared = () => ({
  getConnection: vi.fn(async () => ({ port: 4242, profile: 'venture', sharedPrimary: true, token: 't' }))
})

const primary = () => ({ connectionState: 'open', request: vi.fn(async () => ({})) })

beforeEach(() => {
  configureGatewayRegistry({ onEvent: vi.fn(), primaryProfile: 'default' } as never)
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = shared()
})

afterEach(() => {
  closeSecondaryGateways()
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
})

describe('primary rider hint', () => {
  it('remembers the shared route for passive reads before the first profile RPC', async () => {
    setPrimaryGateway(primary() as never)
    await ensureGatewayForProfile('venture')

    expect(gatewayRouteState(null, 'venture').key).toBe('primary:venture')
  })

  it.each(['activate', 'request', 'superseded'])('rejects a late route across a primary change during %s', async kind => {
    const socket = primary()
    setPrimaryGateway(socket as never)
    setPrimaryGatewayConnectionId('first', 'remote')
    const lookup = deferred<void>()
    const started = deferred<void>()
    const getConnection = vi.fn(async () => {
      started.resolve()
      await lookup.promise

      return { profile: 'venture', sharedPrimary: true }
    })
    vi.stubGlobal('hermesDesktop', { getConnection })
    try {
      const pending =
        kind === 'request'
          ? requestGatewayForProfile('venture', 'subagent.roster')
          : ensureGatewayForProfile('venture')
      await started.promise
      setPrimaryGatewayConnectionId('second', 'remote')
      if (kind === 'superseded') {
        await ensureGatewayForProfile('default')
      }
      lookup.resolve()

      await expect(pending).rejects.toThrow(/primary gateway/i)
      expect(gatewayRouteState(null, 'venture').key).toBe('venture')
      expect(socket.request).not.toHaveBeenCalled()
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it.each(['here', null])('rejects a shared descriptor naming a different connection from %s', async id => {
    setPrimaryGateway(primary() as never)
    setPrimaryGatewayConnectionId(id, id ? 'remote' : 'local')
    const getConnection = vi.fn(async () => ({ connectionId: 'away', profile: 'venture', sharedPrimary: true }))

    vi.stubGlobal('hermesDesktop', { getConnection })
    try {
      await expect(ensureGatewayForProfile('venture')).rejects.toThrow(/primary gateway/i)
      expect(gatewayRouteState(null, 'venture').key).toBe('venture')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('accepts a local descriptor on the legacy local primary', async () => {
    setPrimaryGateway(primary() as never)
    setPrimaryGatewayConnectionId(null, 'local')
    const getConnection = vi.fn(async () => ({ connectionId: 'local', profile: 'venture', sharedPrimary: true }))

    vi.stubGlobal('hermesDesktop', { getConnection })
    try {
      await ensureGatewayForProfile('venture')
      expect(gatewayRouteState(null, 'venture').key).toBe('primary:venture')
    } finally {
      vi.unstubAllGlobals()
    }
  })

  it('keys a shared profile on the primary it was learned on, and drops it when the primary socket changes', async () => {
    setPrimaryGateway(primary() as never, 'default')
    await requestGatewayForProfile('venture', 'subagent.roster')

    expect(gatewayRouteState(null, 'venture').key).toBe('primary:venture')

    setPrimaryGateway(primary() as never, 'default')

    expect(gatewayRouteState(null, 'venture').key).toBe('venture')
  })

  it('drops the hint when the same primary socket is re-homed to another connection', async () => {
    setPrimaryGateway(primary() as never, 'default')
    setPrimaryGatewayConnectionId('conn-a', 'remote')
    await requestGatewayForProfile('venture', 'subagent.roster')

    expect(gatewayRouteState(null, 'venture').key).toBe('primary:venture')

    setPrimaryGatewayConnectionId('conn-b', 'remote')

    expect(gatewayRouteState(null, 'venture').key).toBe('venture')
  })

  it('normalizes bare and composite scopes for the primary connection without colliding across connections', async () => {
    const { registryBackendScopeKey } = await import('@hermes/shared')
    const { isPrimaryRider, notePrimaryRider, primaryIdentity } = await import('./gateway-shared-route')
    const gw = primary()
    setPrimaryGateway(gw as never, 'default')
    setPrimaryGatewayConnectionId('conn-a', 'remote')

    // Bare-profile lookup (gatewayForProfile) matches the composite primary scope.
    await requestGatewayForProfile('venture', 'subagent.roster')
    expect(gatewayRouteState(null, 'venture').key).toBe('primary:venture')
    expect(gatewayRouteState('conn-a', 'venture').key).toBe('primary:venture')
    expect(gatewayRouteState('conn-b', 'venture').key).toBe('conn:conn-b::venture')
    expect(isPrimaryRider(registryBackendScopeKey('conn-a', 'venture'))).toBe(true)
    expect(isPrimaryRider(registryBackendScopeKey('conn-b', 'venture'))).toBe(false)

    // Composite-scope lookup (probePrimaryRider) matches bare-profile reads on the same primary.
    const composite = registryBackendScopeKey('conn-a', 'ops')
    notePrimaryRider(primaryIdentity(composite), composite, true)
    expect(isPrimaryRider('ops')).toBe(true)
    expect(gatewayRouteState(null, 'ops').key).toBe('primary:ops')
    expect(isPrimaryRider(registryBackendScopeKey('conn-b', 'ops'))).toBe(false)
  })

  it('forgetPrimaryRiders with a bare local profile does not drop an unrelated remote primary rider or bump state', async () => {
    const { registryBackendScopeKey } = await import('@hermes/shared')
    const { forgetPrimaryRiders, isPrimaryRider, notePrimaryRider, primaryIdentity } = await import('./gateway-shared-route')
    const { $gatewaySocketStates } = await import('./gateway-socket-states')
    const gw = primary()
    setPrimaryGateway(gw as never, 'default')
    setPrimaryGatewayConnectionId('remote-1', 'remote')

    const remoteWork = registryBackendScopeKey('remote-1', 'work')
    notePrimaryRider(primaryIdentity(remoteWork), remoteWork, true)
    expect(isPrimaryRider(remoteWork)).toBe(true)

    const before = $gatewaySocketStates.get()
    forgetPrimaryRiders(['conn:local::work', 'work'])
    expect(isPrimaryRider(remoteWork)).toBe(true)
    expect($gatewaySocketStates.get()).toBe(before)

    // Explicit remote composite scope still forgets the remote rider.
    forgetPrimaryRiders([remoteWork])
    expect(isPrimaryRider(remoteWork)).toBe(false)
    expect($gatewaySocketStates.get()).toBe(before + 1)

    // When primary is local, bare and composite local scopes still normalize and forget together.
    setPrimaryGatewayConnectionId('local', 'local')
    notePrimaryRider(primaryIdentity('work'), 'work', true)
    expect(isPrimaryRider('conn:local::work')).toBe(true)
    expect(isPrimaryRider('work')).toBe(true)
    forgetPrimaryRiders(['work'])
    expect(isPrimaryRider('conn:local::work')).toBe(false)
    expect(isPrimaryRider('work')).toBe(false)
  })
})
