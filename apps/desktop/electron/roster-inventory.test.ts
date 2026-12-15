import { expect, it, vi } from 'vitest'

import { type ConnectionRegistry, normalizeRegistry } from './connection-registry'
import { registerRosterIpc } from './roster-inventory'

const bridge = vi.hoisted(() => ({ exposeInMainWorld: vi.fn(), invoke: vi.fn() }))

vi.mock('electron', () => ({
  contextBridge: { exposeInMainWorld: bridge.exposeInMainWorld },
  ipcRenderer: { invoke: bridge.invoke, sendSync: vi.fn(), on: vi.fn(), removeListener: vi.fn(), send: vi.fn() },
  webFrame: {},
  webUtils: {}
}))

async function desktop() {
  await import('./preload')
  let registry: ConnectionRegistry = {
    ...normalizeRegistry(null),
    connections: [
      { id: 'local', kind: 'local', label: 'Here' },
      { id: 'box', kind: 'remote', label: 'Box', url: 'https://example.invalid' },
      { id: 'lazy', kind: 'ssh', label: 'Lazy', remoteProfile: 'worker' }
    ]
  }
  const reads: string[] = []
  const handlers = new Map<string, (event: unknown, ...args: any[]) => unknown>()
  registerRosterIpc(
    { handle: (channel, listener) => void handlers.set(channel, listener) },
    () => registry,
    async (snapshot, currentProfiles) =>
      snapshot.connections.map(connection => {
        if (connection.kind === 'ssh') {
          return { connection, profiles: null, error: 'connect-on-demand' }
        }

        if (currentProfiles && currentProfiles.connectionId === connection.id) {
          return {
            connection,
            profiles: currentProfiles.profiles.map(p => String(p.name || '')).filter(Boolean)
          }
        }

        reads.push(connection.id)

        return connection.kind === 'local'
          ? { connection, profiles: null, error: 'offline' }
          : { connection, profiles: ['default', 'worker'] }
      })
  )
  bridge.invoke.mockImplementation(async (channel: string, ...args: unknown[]) =>
    structuredClone(await handlers.get(channel)!(null, ...structuredClone(args)))
  )

  const api = bridge.exposeInMainWorld.mock.calls.find(([name]) => name === 'hermesDesktop')![1]
  const dropBox = () => {
    registry = { ...registry, connections: registry.connections.filter(source => source.id !== 'box') }
  }

  return { api, dropBox, reads }
}

it('enumerates once per native poll and keeps fallback routes out of the union', async () => {
  const { api, reads } = await desktop()
  const current = () => {
    throw new Error('renderer data must stay out of IPC')
  }
  const inventory = await api.getRosterInventory(['cached'], current)
  const roster = await inventory.agents()
  expect(reads).toEqual(['local', 'box'])
  expect(inventory.routes).toContainEqual(expect.objectContaining({ connectionId: 'local', profile: 'cached' }))
  expect(inventory.routes).toContainEqual(expect.objectContaining({ connectionId: 'lazy', targetProfile: 'worker' }))
  expect(roster.agents.map(agent => agent.profile)).toEqual(['default', 'worker'])
  expect(JSON.stringify([roster, inventory.routes])).not.toContain('example.invalid')

  const next = await api.getRosterInventory(['cached'], current)
  expect(await next.agents()).toEqual(roster)
  expect(reads).toEqual(['local', 'box', 'local', 'box'])
  expect(await api.getProfileRoutes(['cached'])).toEqual(inventory.routes)
  expect(await api.getAgentRoster()).toEqual(roster)
  expect(reads).toHaveLength(8)
})

it.each(['enumeration', 'rich RPC'])('re-reads a registry replaced during %s', async phase => {
  const { api, dropBox, reads } = await desktop()
  const pending = api.getRosterInventory([])
  if (phase === 'enumeration') {
    dropBox()
  }
  const inventory = await pending
  if (phase === 'rich RPC') {
    dropBox()
  } else {
    expect(inventory.routes.some(route => route.connectionId === 'box')).toBe(false)
  }
  const roster = await inventory.agents()
  expect(reads).toEqual(['local', 'box', 'local'])
  expect(roster.sources.map(source => source.connectionId)).toEqual(['local', 'lazy'])
  expect(roster.agents).toEqual([])
})

it('forwards explicit options.currentProfiles over contextBridge IPC without relying on bridged function properties', async () => {
  const { api, reads } = await desktop()
  // Simulate Electron contextBridge: function args lose own properties and preload never invokes them.
  const current = () => {
    throw new Error('preload must read options.currentProfiles, never invoke bridged current')
  }

  const inventory = await api.getRosterInventory(['cached'], current, structuredClone({
    currentProfiles: {
      connectionId: 'box',
      profiles: [
        { name: 'default', bot_title: 'Main' },
        { name: 'alpha', bot_title: 'Alpha' }
      ]
    }
  }))
  const roster = await inventory.agents()

  // Only 'local' had to be enumerated; 'box' reused the renderer's fresh profile list.
  expect(reads).toEqual(['local'])
  expect(roster.agents.map(agent => agent.profile)).toEqual(['default', 'alpha'])
})
