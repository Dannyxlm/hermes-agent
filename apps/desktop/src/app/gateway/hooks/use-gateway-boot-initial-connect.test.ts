import { GatewayReauthRequiredError } from '@hermes/shared'
import { describe, expect, it, vi } from 'vitest'

import { connectInitialGateway, primaryRuntimeConnectionId } from './use-gateway-boot'

describe('primaryRuntimeConnectionId', () => {
  it('uses the registry identity when the primary connection has one', () => {
    expect(primaryRuntimeConnectionId({ connectionId: ' tower ', mode: 'remote' })).toBe('tower')
  })

  it('uses the stable local identity for an app-managed backend', () => {
    expect(primaryRuntimeConnectionId({ mode: 'local' })).toBe('local')
  })

  it('returns null for an unknown remote identity so the caller falls back to live-connection scoping', () => {
    expect(primaryRuntimeConnectionId({ mode: 'remote' })).toBeNull()
  })
})

const never = () => false

describe('connectInitialGateway (initial-boot dial retry, #49645)', () => {
  it('retries past transient transport failures and resolves once a connect succeeds', async () => {
    const connect = vi
      .fn<() => Promise<void>>()
      .mockRejectedValueOnce(new Error('WebSocket connection closed (1006)'))
      .mockRejectedValueOnce(new Error('connect ECONNREFUSED'))
      .mockResolvedValueOnce(undefined)

    await expect(connectInitialGateway({ connect, delayMs: 0, isCancelled: never })).resolves.toBeUndefined()
    expect(connect).toHaveBeenCalledTimes(3)
  })

  it('throws the last error after exhausting all attempts', async () => {
    const connect = vi.fn<() => Promise<void>>().mockRejectedValue(new Error('backend cold'))

    await expect(connectInitialGateway({ attempts: 3, connect, delayMs: 0, isCancelled: never })).rejects.toThrow(
      'backend cold'
    )
    expect(connect).toHaveBeenCalledTimes(3)
  })

  it('fails fast on reauth errors without retrying', async () => {
    const connect = vi.fn<() => Promise<void>>().mockRejectedValue(new GatewayReauthRequiredError('sign in again'))

    await expect(connectInitialGateway({ connect, delayMs: 0, isCancelled: never })).rejects.toBeInstanceOf(
      GatewayReauthRequiredError
    )
    expect(connect).toHaveBeenCalledTimes(1)
  })

  it('stops retrying once cancelled (component unmounted)', async () => {
    let cancelled = false

    const connect = vi.fn<() => Promise<void>>().mockImplementation(() => {
      cancelled = true

      return Promise.reject(new Error('connect ECONNREFUSED'))
    })

    await expect(connectInitialGateway({ connect, delayMs: 0, isCancelled: () => cancelled })).rejects.toThrow(
      'connect ECONNREFUSED'
    )
    expect(connect).toHaveBeenCalledTimes(1)
  })
})
