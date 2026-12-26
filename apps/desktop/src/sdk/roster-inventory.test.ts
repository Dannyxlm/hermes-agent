// @vitest-environment jsdom
import { useStore } from '@nanostores/react'
import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { setApiRequestConnection } from '@/api/client'
import { useUnservedProfiles } from '@/app/chat/sidebar/unserved-profiles'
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
const mockQueryCtx = () => ({ client: { getQueryData: () => undefined, setQueryData: () => undefined }, queryKey: ['hermes-bots', 'roster'], signal: new AbortController().signal }) as never
let installed: string[]
let refuse = false
const reads: string[] = []

function select(connectionId: string) {
  setApiRequestConnection(connectionId)
  $connection.set({ connectionId, mode: 'remote' } as HermesConnection)
}

function install(status = async () => installed.filter(id => id !== 'golf')) {
  const api = async <T>(request: HermesApiRequest) => {
    if (request.path === '/api/status') {
      return { gateway_shared_with: await status() } as T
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
  cleanup()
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

it('starts a fresh profile read after a delete and strands the earlier response', async () => {
  const stale = Promise.withResolvers<{ profiles: { name: string }[] }>()
  const api = vi
    .fn()
    .mockReturnValueOnce(stale.promise)
    .mockResolvedValueOnce({ ok: true })
    .mockResolvedValueOnce({ profiles: [{ name: 'default' }] })
  window.hermesDesktop.api = api
  const oldRead = refreshProfiles()
  const deletion = host.deleteProfile({
    connectionId: 'local',
    mode: 'local',
    profile: 'alpha',
    targetProfile: 'alpha'
  })
  await vi.waitFor(() => expect(api).toHaveBeenCalledTimes(3))
  expect(api.mock.calls.map(([request]) => request.path)).toEqual([
    '/api/profiles',
    '/api/profiles/alpha',
    '/api/profiles'
  ])
  await deletion
  stale.resolve({ profiles: [{ name: 'default' }, { name: 'alpha' }] })
  await oldRead
  expect($profiles.get().map(row => row.name)).toEqual(['default'])
})

it('uses one fresh read per standalone relay route listing and excludes unserved profiles', async () => {
  const first = await host.profileRoutes()
  expect(first.map(route => route.profile)).toEqual(initial.filter(id => id !== 'golf'))
  expect(reads).toEqual(['local'])

  installed = installed.filter(id => id !== 'alpha')
  const second = await host.profileRoutes()
  expect(second.map(route => route.profile)).toEqual(installed.filter(id => id !== 'golf'))
  expect(reads).toEqual(['local', 'local'])
})

it('keeps both mounted browser pickers current without another inventory read, including concurrent polls', async () => {
  document.documentElement.dataset.hermesDesktopHost = 'browser'
  const menu = renderHook(() => useUnservedProfiles(useStore($profiles)))
  const rail = renderHook(() => useUnservedProfiles(useStore($profiles)))
  const poll = rosterQueryOptions('local').queryFn
  await act(async () => {
    await poll(mockQueryCtx())
  })

  expect([...menu.result.current]).toEqual(['golf'])
  expect([...rail.result.current]).toEqual(['golf'])
  expect(reads).toEqual(['local'])
  installed = installed.filter(name => name !== 'golf')
  await act(async () => {
    await Promise.all([poll(mockQueryCtx()), poll(mockQueryCtx())])
  })
  expect(menu.result.current.size).toBe(0)
  expect(rail.result.current.size).toBe(0)
  expect(reads).toEqual(['local', 'local'])
})

it('discards a delayed served list on reconnect without reviving stale menu or routing state', async () => {
  document.documentElement.dataset.hermesDesktopHost = 'browser'
  const stale = deferred<string[]>()
  const status = vi
    .fn()
    .mockReturnValueOnce(stale.promise)
    .mockResolvedValue(installed.filter(name => name !== 'alpha'))
  install(status)
  await refreshProfiles()
  const menu = renderHook(() => useUnservedProfiles(useStore($profiles)))
  expect(status).toHaveBeenCalledTimes(1)
  await act(async () => {
    await window.hermesDesktop.revalidateConnection()
    stale.resolve([])
  })
  expect(menu.result.current.size).toBe(0)
  expect((await window.hermesDesktop.getConnection('golf')).sharedPrimary).toBe(true)

  await act(async () => {
    await refreshProfiles()
  })
  expect(status).toHaveBeenCalledTimes(2)
  expect([...menu.result.current]).toEqual(['alpha'])
  expect(reads).toEqual(['local', 'local'])
})

it('uses one fresh serving inventory per poll while retaining rich rows, parked agents and the picker', async () => {
  const poll = rosterQueryOptions('local').queryFn
  const first = await poll(mockQueryCtx())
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
  const second = await poll(mockQueryCtx())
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
  const snapshot = await poll(mockQueryCtx())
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
  const next = await poll(mockQueryCtx())
  expect(next.profiles?.find(row => row.name === 'other')?.sourceReachable).toBe(true)
  expect(requests.slice(3).map(read => read.id)).toEqual(['vps', 'local', 'second'])
})

it('marks unavailable profiles on the selected relay without re-reading the hub or any sibling', async () => {
  const { requests } = installRelays()
  await rosterQueryOptions('vps').queryFn(mockQueryCtx())
  requests.length = 0
  const menu = renderHook(() => useUnservedProfiles(useStore($profiles)))
  await act(async () => {})

  expect([...menu.result.current]).toEqual(['other'])
  expect(requests).toEqual([])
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
  let fakeNow = Date.now() + 31_000
  const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => fakeNow)
  try {
    targets.vps.url = 'https://replacement.example'
    await window.hermesDesktop.connections!.list()
    if (change === 'round trip') {
      fakeNow += 31_000
      targets.vps.url = 'https://vps.example'
      await window.hermesDesktop.connections!.list()
    }
  } finally {
    nowSpy.mockRestore()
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
  const poll = rosterQueryOptions('local').queryFn(mockQueryCtx())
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
  await poll(mockQueryCtx())
  refuse = true
  vi.useFakeTimers()
  vi.spyOn(console, 'error').mockImplementation(() => undefined)
  const failed = poll(mockQueryCtx())
  await vi.advanceTimersByTimeAsync(2000)
  expect((await failed).sources).toBeUndefined()
  refuse = false
  reads.length = 0
  installed.push('replacement')
  const recovered = await poll(mockQueryCtx())
  expect(recovered.profiles?.map(row => row.name)).toEqual(installed)
  expect(reads).toEqual(['local'])
})

it('passes explicit serializable options.currentProfiles to getRosterInventory for Electron contextBridge', async () => {
  const getRosterInventory = vi.fn<NonNullable<Window['hermesDesktop']['getRosterInventory']>>(async () => ({
    agents: async () => ({ agents: [], primaryConnectionId: 'local', sources: [] }),
    routes: []
  }))
  window.hermesDesktop.getRosterInventory = getRosterInventory

  await host.rosterInventory()

  expect(getRosterInventory).toHaveBeenCalledTimes(1)
  const [names, current, options] = getRosterInventory.mock.calls[0]!
  expect(names).toEqual(initial)
  expect('connectionId' in current).toBe(false)
  expect(options).toEqual({
    currentProfiles: {
      connectionId: 'local',
      profiles: initial.map(name => ({ name }))
    }
  })
})
