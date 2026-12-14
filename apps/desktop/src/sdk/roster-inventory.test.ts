// @vitest-environment jsdom
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { setApiRequestConnection } from '@/api/client'
import type { HermesApiRequest, HermesConnection } from '@/global'
import { disposeActiveBrowserClientLogs } from '@/lib/browser-client-logs'
import { createBrowserConnectionBridge } from '@/lib/browser-connection'
import { installBrowserDesktopBridge } from '@/lib/browser-desktop-bridge'
import { $lastRoster, rosterQueryOptions } from '@/plugins/hermes-bots/data'
import { $activeGatewayProfile, $profiles, invalidateProfileListFetches, refreshProfiles } from '@/store/profile'
import { $connection } from '@/store/session'
import { deferred } from '@/test/deferred'

import { host } from './index'

const mergeMeta = vi.hoisted(() => vi.fn())
vi.mock('@/plugins/hermes-bots/profile-ops', () => ({ mergeServerMeta: mergeMeta }))

const initial = ['default', 'alpha', 'bravo', 'charlie', 'delta', 'echo', 'foxtrot', 'golf']
const remote = ['default', 'other']
const rich = (names: string[]) => ({
  profiles: names.map(name => ({ name, last_session: { preview: `preview-${name}` } }))
})
let installed: string[]
let refuse = false
const reads: string[] = []

function select(connectionId: string) {
  setApiRequestConnection(connectionId)
  $connection.set({ connectionId, mode: 'remote' } as HermesConnection)
}

function install() {
  const api = async <T>(request: HermesApiRequest) => {
    if (request.path === '/api/status') {
      return { gateway_shared_with: installed.filter(id => id !== 'golf') } as T
    }
    if (request.path !== '/api/profiles') {
      throw new Error('unexpected request')
    }

    const id = request.connectionId || 'local'
    reads.push(id)
    if (refuse) {
      throw new Error('temporarily refused')
    }
    const names = id === 'local' ? installed : remote

    return { profiles: names.map(name => ({ name })) } as T
  }
  const bridge = createBrowserConnectionBridge({
    api,
    bootstrap: { authRequired: true, basePath: '', privateSession: false, token: '' }
  })
  window.hermesDesktop = { api, ...bridge } as Window['hermesDesktop']
}

beforeEach(() => {
  installed = [...initial]
  reads.length = 0
  refuse = false
  mergeMeta.mockClear()
  install()
  select('local')
  $activeGatewayProfile.set('default')
  vi.spyOn(host, 'requestProfile').mockImplementation(async () => rich(installed) as never)
  vi.spyOn(host, 'request').mockImplementation(async () => rich(remote) as never)
})

afterEach(() => {
  disposeActiveBrowserClientLogs()
  vi.unstubAllGlobals()
  document.documentElement.removeAttribute('data-hermes-desktop-host')
  vi.restoreAllMocks()
  vi.useRealTimers()
  $activeGatewayProfile.set('default')
  $connection.set(null)
  setApiRequestConnection(null)
  invalidateProfileListFetches()
  $lastRoster.set([])
  $profiles.set([])
  Reflect.deleteProperty(window, 'hermesDesktop')
})

it('uses one fresh serving inventory per poll while retaining rich rows, parked agents and the picker', async () => {
  const poll = rosterQueryOptions('local').queryFn
  const first = await poll()
  expect(first.profiles?.map(row => row.name)).toEqual(initial)
  expect(first.profiles?.find(row => row.name === 'golf')).toMatchObject({ unserved: true, sourceReachable: false })
  expect(first.profiles?.find(row => row.name === 'alpha')?.last_session?.preview).toBe('preview-alpha')
  expect(host.requestProfile).toHaveBeenCalledWith(
    expect.objectContaining({ connectionId: 'local', profile: 'default' }),
    'profiles.list',
    {}
  )
  expect($profiles.get().map(row => row.name)).toEqual(initial)
  expect(reads).toEqual(['local'])

  installed.splice(1, 1, 'new-agent')
  const second = await poll()
  expect(second.profiles?.map(row => row.name)).toEqual(installed)
  expect(second.profiles?.find(row => row.name === 'new-agent')?.sourceReachable).toBe(true)
  expect(reads).toEqual(['local', 'local'])
})

function installRelays(onRelayRead?: () => Promise<void>) {
  Reflect.deleteProperty(window, 'hermesDesktop')
  vi.stubGlobal('__HERMES_AUTH_REQUIRED__', true)
  vi.stubGlobal('__HERMES_UI_SURFACE__', 'webapp')
  const vps = { id: 'vps', kind: 'remote', label: 'VPS', url: 'https://vps.example' }
  const targets = { vps, names: [...remote], served: [] as string[], refused: false }
  const requests: { id: string; background: boolean }[] = []
  vi.stubGlobal('fetch', async (url: URL, init: RequestInit) => {
    const id = url.pathname.match(/^\/api\/relay\/([^/]+)\//)?.[1] || 'local'
    if (url.pathname.endsWith('/api/gateway-connections')) {
      return Response.json({
        primary: 'local',
        connections: [
          { id: 'local', kind: 'local', label: 'Hub' },
          targets.vps,
          { id: 'second', kind: 'remote', label: 'Second', url: 'https://second.example' }
        ]
      })
    }
    if (url.pathname.endsWith('/api/profiles')) {
      const background = new Headers(init.headers).get('X-Hermes-Background') === '1'
      requests.push({ id, background })
      if (id === 'vps' && !background && targets.refused) {
        return Response.json({}, { status: 503 })
      }
      const names = id === 'local' ? installed : id === 'vps' ? targets.names : ['default', 'elsewhere']
      if (id === 'vps') {
        await onRelayRead?.()
      }

      return Response.json({ profiles: names.map(name => ({ name })) })
    }
    if (url.pathname.endsWith('/api/status')) {
      return Response.json({ gateway_shared_with: id === 'vps' ? targets.served : installed })
    }

    return Response.json({ current: 'default' })
  })
  expect(installBrowserDesktopBridge()).toBe(true)
  select('vps')

  return { requests, targets }
}

it('reads each host once per browser poll and refreshes served membership on the active relay', async () => {
  const { requests, targets } = installRelays()
  const poll = rosterQueryOptions('vps').queryFn
  const snapshot = await poll()
  expect(snapshot.profiles?.map(row => `${row.connectionId}:${row.name}`)).toEqual([
    ...remote.map(name => `vps:${name}`),
    ...initial.map(name => `local:${name}`),
    'second:default',
    'second:elsewhere'
  ])
  expect(snapshot.profiles?.find(row => row.name === 'other')).toMatchObject({ unserved: true })
  expect($profiles.get().map(row => row.name)).toEqual(remote)
  expect(requests.map(read => read.id)).toEqual(['vps', 'local', 'second'])
  expect(requests.at(-1)?.background).toBe(true)

  targets.names.push('new')
  targets.served.push('other')
  const next = await poll()
  expect(next.profiles?.find(row => row.name === 'other')?.sourceReachable).toBe(true)
  expect(requests.slice(3).map(read => read.id)).toEqual(['vps', 'local', 'second'])
})

it.each(['new target', 'round trip'])('uses a passive read after an in-flight relay edit (%s)', async change => {
  const issued = deferred()
  const finish = deferred()
  const { requests, targets } = installRelays(() => {
    issued.resolve()

    return finish.promise
  })
  const picker = refreshProfiles()
  await issued.promise
  targets.vps.url = 'https://replacement.example'
  await window.hermesDesktop.connections!.list()
  if (change === 'round trip') {
    targets.vps.url = 'https://vps.example'
    await window.hermesDesktop.connections!.list()
  }
  targets.names = ['default', 'replacement']
  const pending = host.rosterInventory()
  finish.resolve()
  await picker
  const inventory = await pending
  const union = await inventory!.agents()
  expect(union.agents.filter(agent => agent.connectionId === 'vps').map(agent => agent.profile)).toEqual(targets.names)
  expect(requests.filter(read => read.id === 'vps').map(read => read.background)).toEqual([false, true])
})

it('does not reuse a cached picker list after a failed relay read', async () => {
  const { requests, targets } = installRelays()
  await host.rosterInventory()
  requests.length = 0
  targets.refused = true
  targets.names = ['default', 'passive']
  vi.useFakeTimers()
  vi.spyOn(console, 'error').mockImplementation(() => undefined)
  const pending = host.rosterInventory()
  await vi.advanceTimersByTimeAsync(2000)
  const inventory = await pending
  const union = await inventory!.agents()
  expect(union.agents.filter(agent => agent.connectionId === 'vps').map(agent => agent.profile)).toEqual(targets.names)
  expect(requests.filter(read => read.id === 'vps').at(-1)?.background).toBe(true)
})

it.each(['profile', 'connection', 'round trip'])('drops delayed rich rows after a %s change', async change => {
  const started = deferred()
  const reply = deferred()
  vi.mocked(host.requestProfile).mockImplementationOnce(async () => {
    started.resolve()
    await reply.promise

    return rich(installed) as never
  })
  const poll = rosterQueryOptions('local').queryFn()
  await started.promise
  if (change === 'profile') {
    $activeGatewayProfile.set('alpha')
  } else {
    select('vps')
  }
  if (change === 'round trip') {
    select('local')
  }
  reply.resolve()
  await expect(poll).rejects.toThrow(/outlived/)
  expect(mergeMeta).not.toHaveBeenCalled()
})

it('recovers from refused inventory without reusing a previous successful read as current', async () => {
  const poll = rosterQueryOptions('local').queryFn
  await poll()
  refuse = true
  vi.useFakeTimers()
  vi.spyOn(console, 'error').mockImplementation(() => undefined)
  const failed = poll()
  await vi.advanceTimersByTimeAsync(2000)
  expect((await failed).sources).toBeUndefined()
  refuse = false
  reads.length = 0
  installed.push('replacement')
  const recovered = await poll()
  expect(recovered.profiles?.map(row => row.name)).toEqual(installed)
  expect(reads).toEqual(['local'])
})
