// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  installWebappBridge,
  type RelayWindow,
  servingGateway,
  setupWebappBridgeTest,
  teardownWebappBridgeTest
} from '@/test/webapp-saved-gateway-harness'

const win = window as unknown as RelayWindow

beforeEach(() => {
  setupWebappBridgeTest()
})

afterEach(() => {
  teardownWebappBridgeTest(win)
})

describe('saved gateway connections TTL cache', () => {
  it('caches GET /api/gateway-connections for 30s and invalidates on mutation and reconnect', async () => {
    const requests = servingGateway()
    const desktop = installWebappBridge(win)
    const gatewayGets = () =>
      requests.filter(r => r.method === 'GET' && r.path.endsWith('/api/gateway-connections')).length

    let now = Date.now()
    const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)

    try {
      await desktop.connections!.list()
      expect(gatewayGets()).toBe(1)

      // Within 30s TTL: cache hit, 0 network requests.
      now += 15_000
      await desktop.connections!.list()
      expect(gatewayGets()).toBe(1)

      // Reconnect invalidates the TTL cache immediately.
      await desktop.revalidateConnection!()
      await desktop.connections!.list()
      expect(gatewayGets()).toBe(2)

      // Mutation updates snapshot and resets TTL clock cleanly.
      await desktop.connections!.setLastUsed!('mini')
      await desktop.connections!.list()
      expect(gatewayGets()).toBe(2)

      // Expiry past 30s re-reads from server.
      now += 31_000
      await desktop.connections!.list()
      expect(gatewayGets()).toBe(3)
    } finally {
      nowSpy.mockRestore()
    }
  })
})
