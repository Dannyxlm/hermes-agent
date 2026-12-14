import { atom } from 'nanostores'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import { hermesApi } from '@/hermes'
import { $gateway, activeGateway, activeGatewayConnectionId, isActivePrimary } from '@/store/gateway'
import { $gatewayReadyAt } from '@/store/live-sync'
import { $activeGatewayProfile, $profiles, setShowAllProfiles } from '@/store/profile'
import { $sessions } from '@/store/session'
import { sessionOwnerRouteFromRow } from '@/store/session-request-router'
import { deferred } from '@/test/deferred'

import {
  $activeProjectId,
  $projectsRpcAvailable,
  $projectTree,
  $projectTreeLoading,
  createProject,
  fetchProjectSessions,
  prepareWorkspaceTree,
  projectNameForCwd,
  refreshProjectTree,
  renameProject
} from './projects'

vi.mock('@/store/gateway', () => ({
  $gateway: atom(null),
  activeGateway: vi.fn(),
  activeGatewayConnectionId: vi.fn(),
  isActivePrimary: vi.fn(),
  ensureActiveGatewayOpen: vi.fn()
}))
vi.mock('@/i18n', () => ({ translateNow: (key: string) => key }))
vi.mock('@/hermes', () => ({
  getHermesConfig: vi.fn(),
  getProfiles: vi.fn(),
  hermesApi: vi.fn(),
  setApiRequestProfile: vi.fn(),
  STARTUP_REQUEST_TIMEOUT_MS: 1000
}))

function treeProject(): SidebarProjectTree {
  // Neither row is in the recents store; opening it must use tree provenance.
  const row = { id: 'tree-only', profile: 'default', title: 'Outside recents' }

  return {
    id: 'project',
    label: 'Project',
    path: '/project',
    sessionCount: 1,
    previewSessions: [row as never],
    repos: [
      {
        id: 'repo',
        label: 'Repo',
        path: '/project',
        sessionCount: 1,
        groups: [{ id: 'lane', label: 'main', path: '/project', sessions: [row as never] }]
      }
    ]
  }
}

// Default topology: Home is the window primary, so `local` is a secondary.
function selectConnection(connectionId: string | null, primary = connectionId !== 'local') {
  vi.mocked(activeGatewayConnectionId).mockReturnValue(connectionId)
  vi.mocked(isActivePrimary).mockReturnValue(primary)
}

function rows(project: SidebarProjectTree) {
  return [
    ...(project.previewSessions ?? []),
    ...project.repos.flatMap(repo => repo.groups.flatMap(group => group.sessions))
  ]
}

function connect(request = vi.fn()) {
  const gateway = { connectionState: 'open', request }
  vi.mocked(activeGateway).mockReturnValue(gateway as never)
  $gateway.set(gateway as never)

  return request
}

beforeEach(() => {
  vi.clearAllMocks()
  $activeGatewayProfile.set('default')
  // A real all-profiles window: the hidden single-profile preference never
  // counts as the effective scope (see projects.test.ts).
  $profiles.set([{ is_default: true, name: 'default' } as never, { is_default: false, name: 'coder' } as never])
  setShowAllProfiles(false)
  $sessions.set([])
  $projectTree.set([])
  selectConnection('home')
})

describe('project session connection provenance', () => {
  it('does not keep a previous profile workspace label while the picker is closed', async () => {
    const request = connect(vi.fn().mockResolvedValue({ projects: [treeProject()] }))
    await refreshProjectTree()
    expect(projectNameForCwd('/project')).toBe('Project')
    $activeGatewayProfile.set('coder')
    expect(projectNameForCwd('/project')).toBeNull()
    expect($projectTree.get()).toEqual([])
    expect(request).toHaveBeenCalledOnce()
  })

  it('keeps the All result when the roster expands during a single-owner lookup', async () => {
    const gate = deferred<unknown>()
    const roster = $profiles.get()
    $profiles.set(roster.slice(0, 1))
    setShowAllProfiles(true)
    const request = connect(vi.fn().mockResolvedValue({ projects: [treeProject()] }))
    vi.mocked(hermesApi).mockImplementationOnce(() => gate.promise as never)
    const earlier = refreshProjectTree()
    $profiles.set(roster)
    const latest = refreshProjectTree()
    await earlier
    gate.resolve({ projects: [{ ...treeProject(), label: 'Live' }] })
    await latest
    expect($projectTree.get()[0]?.label).toBe('Live')
    expect(request).not.toHaveBeenCalled()
  })

  it.each(['profile', 'gateway', 'scope'])('never reuses picker rows across a %s change', async change => {
    connect(vi.fn().mockResolvedValue({ projects: [treeProject()] }))
    await refreshProjectTree()
    prepareWorkspaceTree()
    expect($projectTree.get()).toHaveLength(1)

    if (change === 'profile') {
      $activeGatewayProfile.set('coder')
    } else if (change === 'gateway') {
      selectConnection('second')
    } else {
      setShowAllProfiles(true)
    }

    prepareWorkspaceTree()
    expect($projectTree.get()).toEqual([])
  })

  it('keeps cached options visible but revalidates after gateway.ready on the same connection', async () => {
    connect(vi.fn().mockResolvedValue({ projects: [treeProject()] }))
    await refreshProjectTree()
    const rows = $projectTree.get()
    expect(prepareWorkspaceTree()).toBe(true)
    $gatewayReadyAt.set(($gatewayReadyAt.get() ?? 0) + 1)
    expect(prepareWorkspaceTree()).toBe(false)
    expect($projectTree.get()).toBe(rows)
    await refreshProjectTree()
    expect(prepareWorkspaceTree()).toBe(true)
  })

  it.each(['rpc', 'all-profiles'])('drops an old %s response after a same-address reconnect', async route => {
    const late = deferred<unknown>()
    const started = deferred()
    const request = vi.fn().mockImplementation(() => {
      started.resolve()

      return late.promise
    })
    connect(request)
    vi.mocked(hermesApi).mockImplementation(request as never)
    setShowAllProfiles(route === 'all-profiles')
    const existing = [{ ...treeProject(), label: 'Current' }]
    $projectTree.set(existing)
    $activeProjectId.set('current')
    $projectsRpcAvailable.set(null)
    const read = refreshProjectTree()
    await started.promise
    $gatewayReadyAt.set(($gatewayReadyAt.get() ?? 0) + 1)
    late.resolve({ active_id: 'stale', projects: [treeProject()] })
    await read
    expect($projectTree.get()).toBe(existing)
    expect($activeProjectId.get()).toBe('current')
    expect($projectsRpcAvailable.get()).toBeNull()
  })

  it('tags a newly created row before reconciliation on an empty tree', async () => {
    const project = { id: 'new', name: 'New', folders: [], primary_path: '/new' }
    const late = deferred<unknown>()
    connect(vi.fn().mockImplementation(method => (method === 'projects.create' ? { project } : late.promise)))
    await createProject({ name: project.name })
    expect($projectTree.get()[0].id).toBe(project.id)
    $activeGatewayProfile.set('coder')
    expect(prepareWorkspaceTree()).toBe(false)
    expect($projectTree.get()).toEqual([])
    late.resolve({ projects: [] })
  })

  it.each([true, false])('restores only the matching tree after a failed edit (switch %s)', async switched => {
    const started = deferred()
    const edit = deferred()
    connect(
      vi.fn().mockImplementation(method => {
        if (method === 'projects.update') {
          started.resolve()

          return edit.promise
        }

        return { projects: [{ ...treeProject(), label: $activeGatewayProfile.get() }] }
      })
    )
    await refreshProjectTree()
    const failure = expect(renameProject('project', 'temporary')).rejects.toThrow('offline')
    await started.promise
    expect($projectTree.get()[0].label).toBe('temporary')

    if (switched) {
      $activeGatewayProfile.set('coder')
      await refreshProjectTree()
    }

    edit.reject(new Error('offline'))
    await failure
    expect(prepareWorkspaceTree()).toBe(true)
    expect($projectTree.get()[0].label).toBe(switched ? 'coder' : 'default')
  })

  it.each([false, true])('releases only the retired gateway read (replacement read %s)', async refresh => {
    const start = async () => {
      const result = deferred<unknown>()
      const started = deferred()
      connect(
        vi.fn(() => {
          started.resolve()

          return result.promise
        })
      )
      const read = refreshProjectTree()
      await started.promise
      expect($projectTreeLoading.get()).toBe(true)

      return () => {
        result.resolve({ projects: [] })

        return read
      }
    }

    const finishOld = await start()
    selectConnection('local')
    connect()
    const finishNew = refresh ? await start() : undefined
    await finishOld()
    expect($projectTreeLoading.get()).toBe(refresh)
    await finishNew?.()
    expect($projectTreeLoading.get()).toBe(false)
  })

  it('tags tree-only overview and hydrated rows across Home → local → Home', async () => {
    for (const connectionId of ['home', 'local', 'home']) {
      const project = treeProject()
      connect(vi.fn().mockResolvedValue({ projects: [project], project, scoped_session_ids: [] }))
      selectConnection(connectionId)

      await refreshProjectTree()
      const hydrated = await fetchProjectSessions(project.id)

      expect($sessions.get()).toEqual([])
      expect(hydrated).not.toBeNull()

      for (const row of [...rows($projectTree.get()[0]), ...rows(hydrated!)]) {
        expect(sessionOwnerRouteFromRow(row)).toEqual({ connectionId, profile: row.profile })
      }

      // Stamp renderer copies, not the response object shared by transport caches.
      expect(rows(project).every(row => row.connection_id === undefined)).toBe(true)
      const before = $projectTree.get()
      await refreshProjectTree()
      expect($projectTree.get()).toBe(before)
    }
  })

  it.each(['overview', 'hydrated', 'all-profiles'])(
    'drops a late %s response when only the connection identity changes',
    async surface => {
      const pending = deferred<unknown>()
      const started = deferred<void>()

      const request = vi.fn(() => {
        started.resolve()

        return pending.promise
      })

      connect(request)
      vi.mocked(hermesApi).mockImplementation(request as never)
      setShowAllProfiles(surface === 'all-profiles')

      const result = surface === 'hydrated' ? fetchProjectSessions('project') : refreshProjectTree()
      await started.promise
      // Same profile and socket object: the registry identity itself must be guarded.
      selectConnection('local')
      pending.resolve({ projects: [treeProject()], project: treeProject(), scoped_session_ids: [] })
      const value = await result

      expect($projectTree.get()).toEqual([])

      if (surface === 'hydrated') {
        expect(value).toBeNull()
      }
    }
  )

  it('tags the all-profiles tree without replacing each row profile', async () => {
    const project = treeProject()
    project.previewSessions![0].profile = 'coder'
    vi.mocked(hermesApi).mockResolvedValue({ projects: [project], scoped_session_ids: [] })
    selectConnection('local')
    setShowAllProfiles(true)

    await refreshProjectTree()

    for (const row of rows($projectTree.get()[0])) {
      expect(sessionOwnerRouteFromRow(row)).toEqual({ connectionId: 'local', profile: 'coder' })
    }
  })

  it('leaves This device rows bare on the primary path (legacy profile door)', async () => {
    const project = treeProject()
    connect(vi.fn().mockResolvedValue({ projects: [project], project, scoped_session_ids: [] }))
    selectConnection('local', true)

    await refreshProjectTree()
    const hydrated = await fetchProjectSessions(project.id)

    for (const row of [...rows($projectTree.get()[0]), ...rows(hydrated!)]) {
      expect(row).not.toHaveProperty('connection_id')
      expect(sessionOwnerRouteFromRow(row)).toBeUndefined()
    }
  })

  it.each(['home', 'local'])('never re-owns a row that already names its connection (%s active)', async active => {
    const project = treeProject()

    for (const row of rows(project)) {
      row.connection_id = 'elsewhere'
    }

    vi.mocked(hermesApi).mockResolvedValue({ projects: [project], scoped_session_ids: [] })
    selectConnection(active)
    setShowAllProfiles(true)

    await refreshProjectTree()

    for (const row of rows($projectTree.get()[0])) {
      expect(sessionOwnerRouteFromRow(row)).toEqual({ connectionId: 'elsewhere', profile: 'default' })
    }
  })

  it('leaves legacy rows untagged when no registry identity exists', async () => {
    const project = treeProject()
    connect(vi.fn().mockResolvedValue({ projects: [project], project, scoped_session_ids: [] }))
    selectConnection(null)

    await refreshProjectTree()
    const hydrated = await fetchProjectSessions(project.id)

    for (const row of [...rows($projectTree.get()[0]), ...rows(hydrated!)]) {
      expect(row).not.toHaveProperty('connection_id')
      expect(sessionOwnerRouteFromRow(row)).toBeUndefined()
    }
  })
})
