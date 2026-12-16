// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { $connectionsRegistry } from '@/store/connection-registry-state'
import { notifySessionsChanged, resetLiveSync } from '@/store/live-sync'
import { installWebappBridge, setupWebappBridgeTest, teardownWebappBridgeTest } from '@/test/webapp-saved-gateway-harness'
import { MINI, registryWith } from '@/test/webapp-saved-gateways'

import { hermesApi, setApiRequestConnection } from './client'
import type { SidebarSessionsResponse } from './sessions'

beforeEach(setupWebappBridgeTest)
afterEach(() => {
  teardownWebappBridgeTest(window)
  $connectionsRegistry.set(null)
  setApiRequestConnection(null)
  resetLiveSync()
})

const path = '/api/profiles/sessions/sidebar?recents_profile=all&recents_limit=550'
const sidebar = (sessions: unknown[]) => ({ cron: { sessions: [] }, messaging: { sessions: [] }, recents: { sessions } })

it.each(['local', 'mini'])('uses the local floor and retries only the stale local slice with %s primary', async primary => {
  const registry = registryWith([MINI])
  const reads: Array<[string, string | null, string | null]> = []
  vi.stubGlobal('fetch', async (url: URL, init: RequestInit) => {
    if (url.pathname.endsWith('/api/gateway-connections')) {
      return Response.json(registry)
    }
    const id = url.pathname.includes('/relay/') ? 'mini' : 'local'
    const headers = new Headers(init.headers)
    reads.push([id, headers.get('X-Hermes-Min-Revision'), headers.get('X-Hermes-Background')])
    return Response.json(sidebar([{ profile: 'default', id }]), {
      headers: { 'X-Hermes-Cache-Stale': id === 'local' ? '1' : '0' }
    })
  })
  installWebappBridge(window)
  $connectionsRegistry.set(registry)
  setApiRequestConnection(primary)
  notifySessionsChanged({ cursor: 'c1', profile: 'default', list_revision: 9 }, { connectionId: 'local' })
  const result = await hermesApi<SidebarSessionsResponse>({ path })
  expect(result.recents.sessions.map(row => row.connection_id).sort()).toEqual(['local', 'mini'])
  const local = ['local', JSON.stringify({ default: { list_revision: 9 } }), primary === 'mini' ? '1' : null]
  expect(reads.filter(([id]) => id === 'local')).toEqual([local, local])
  expect(reads.filter(([id]) => id === 'mini')).toEqual([['mini', null, primary === 'local' ? '1' : null]])
})

it.each(['all', 'default'])('loads 550 local recents beyond the sidebar cap for %s', async profile => {
  const registry = registryWith([])
  const rows = Array.from({ length: 550 }, (_, i) => ({ id: String(i), profile: 'default', last_active: 550 - i }))
  vi.stubGlobal('fetch', async (url: URL) => {
    if (url.pathname.endsWith('/api/gateway-connections')) {
      return Response.json(registry)
    }
    if (url.pathname.endsWith('/sidebar')) {
      return Response.json(sidebar(rows.slice(0, 500)))
    }
    const offset = Number(url.searchParams.get('offset'))
    const limit = Number(url.searchParams.get('limit'))
    return Response.json({ sessions: rows.slice(offset, offset + Math.min(500, limit)), total: rows.length })
  })
  installWebappBridge(window)
  $connectionsRegistry.set(registry)
  setApiRequestConnection('local')
  const result = await hermesApi<SidebarSessionsResponse>({ path: path.replace('=all', '=' + profile) })
  expect(result.recents.sessions).toHaveLength(550)
  expect(result.recents.sessions.at(-1)).toMatchObject({ id: '549', connection_id: 'local' })
})
