import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { interruptedSessionTabs } from '@/app/chat/pending-session-recovery'
import { $pendingSessionTiles, closePendingSessionTile } from '@/app/chat/pending-session-tile'
import { newSessionSplitTarget } from '@/app/chat/sidebar/simplified-new-session-model'
import type { DesktopProfileRoute } from '@/global'
import { createClientSessionState } from '@/lib/chat-runtime'
import { clearSessionDraft, stashSessionDraft, takeSessionDraft } from '@/store/composer'
import { draftStorageKey } from '@/store/composer-draft-owner'
import { $defaultProfileRoute, setDefaultProfile } from '@/store/default-profile'
import { activeGatewayConnectionId, requestGatewayForAgent } from '@/store/gateway'
import { setNewSessionTitle } from '@/store/new-session-title'
import {
  $pendingPortalProjectForNewChat,
  $portalAgentProjects,
  agentPortalProjectsFor,
  armPortalProjectNewChat,
  claimPendingPortalProjectSession,
  createPortalProject
} from '@/store/portal-projects'
import {
  $activeGatewayProfile,
  $newChatConnectionId,
  $newChatProfile,
  $newChatRoute,
  $profiles,
  captureNewChatSource,
  ensureGatewayAgent,
  ensureGatewayProfile,
  newSessionInAgent,
  pinLegacyNewChatProfile,
  resolveNewChatOwnerRoute
} from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import {
  $activeSessionId,
  $sessions,
  _resetSessionOwnerHintsForTests,
  applyConfiguredDefaultProjectDir,
  getSessionOwnerHint,
  setActiveSessionId,
  setConnection,
  setSelectedStoredSessionId,
  setSessionOwnerHint,
  setSessions
} from '@/store/session'
import { $sessionTiles } from '@/store/session-states'
import { deferred } from '@/test/deferred'

import { useSlashCommand } from './use-prompt-actions/slash'
import { useSessionActions } from './use-session-actions'
import { buildSendSessionCreate } from './use-session-actions/pending-project-create'

vi.mock('@/store/profile', async original => ({
  ...(await original<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn(async () => undefined),
  ensureGatewayProfile: vi.fn(async () => undefined)
}))
vi.mock('@/store/gateway', async original => ({
  ...(await original<Record<string, unknown>>()),
  activeGatewayConnectionId: vi.fn(() => 'previous'),
  ensureGatewayForAgent: vi.fn(async () => true),
  requestGatewayForAgent: vi.fn(),
  retainGatewayForAgent: vi.fn(async () => () => undefined),
  retainGatewayForSessionTurn: vi.fn(async () => () => undefined)
}))

// Routed session.create dials are user gestures (send / "New session"), so the
// hook tags them foreground (#105104); the two undefineds are timeout/signal.
const FOREGROUND_CREATE_DIAL = [undefined, undefined, { spawnPriority: 'foreground' }] as const

function mountActions() {
  const ref = <T,>(current: T) => ({ current })
  const requestGateway = vi.fn(
    async () => ({ info: {}, session_id: 'ambient', stored_session_id: 'ambient-stored' }) as never
  )
  const navigate = vi.fn()
  const state = createClientSessionState()

  const result = renderHook(() =>
    useSessionActions({
      activeSessionId: 'existing-runtime',
      activeSessionIdRef: ref<string | null>('existing-runtime'),
      busyRef: ref(false),
      creatingSessionRef: ref(false),
      ensureSessionState: () => state,
      getRouteToken: () => 'route',
      getRoutedStoredSessionId: () => null,
      navigate,
      requestGateway,
      resetViewSync: vi.fn(),
      routedSessionId: null,
      runtimeIdByStoredSessionIdRef: ref(new Map()),
      selectedStoredSessionId: null,
      selectedStoredSessionIdRef: ref<string | null>(null),
      sessionStateByRuntimeIdRef: ref(new Map()),
      syncSessionStateToView: vi.fn(),
      updateSessionState: () => state
    })
  )

  return { ...result, navigate, requestGateway }
}

function mountSlashCommand(startFreshSessionDraft: () => void, routedStoredSessionId: null | string = null) {
  return renderHook(() =>
    useSlashCommand({
      activeSessionIdRef: { current: 'existing-runtime' },
      busyRef: { current: false },
      selectedStoredSessionIdRef: { current: null },
      startFreshSessionDraft,
      requestGateway: vi.fn(async () => ({})),
      copy: {},
      getRoutedStoredSessionId: () => routedStoredSessionId,
      getRuntimeIdForStoredSession: () => null
    } as never)
  )
}

beforeEach(() => {
  vi.mocked(activeGatewayConnectionId).mockReturnValue('previous')
  vi.mocked(ensureGatewayProfile).mockImplementation(async (profile, options) => {
    if (options?.forceLegacyRoute && profile) {
      $activeGatewayProfile.set(profile)
      vi.mocked(activeGatewayConnectionId).mockReturnValue(null)
    }
  })
  _resetSessionOwnerHintsForTests()
  $defaultProfileRoute.set(null)
  $newChatRoute.set({ connectionId: 'previous', profile: 'other' })
  $newChatProfile.set('other')
  $newChatConnectionId.set('previous')
  $activeGatewayProfile.set('other')
  $projectScope.set(ALL_PROJECTS)
  setSessions([])
  setActiveSessionId('existing-runtime')
  setConnection({
    baseUrl: 'http://localhost:7070',
    connectionId: 'previous',
    isFullscreen: false,
    logs: [],
    mode: 'remote',
    nativeOverlayWidth: 0,
    token: '',
    windowButtonPosition: null,
    wsUrl: 'ws://localhost:7070'
  })
  window.hermesDesktop = { profile: { setDefault: async (route: DesktopProfileRoute) => route } } as never
  vi.mocked(requestGatewayForAgent).mockReset()
  vi.mocked(requestGatewayForAgent).mockResolvedValue({
    session_id: 'created',
    stored_session_id: 'created-stored',
    info: {}
  })
})

afterEach(() => {
  cleanup()
  for (const draft of $pendingSessionTiles.get()) {
    closePendingSessionTile(draft.key)
  }
  $pendingPortalProjectForNewChat.set(null)
  setNewSessionTitle(null)
  applyConfiguredDefaultProjectDir('')
  window.history.replaceState(null, '', '/')
  $defaultProfileRoute.set(null)
  $newChatRoute.set(null)
  $newChatProfile.set(null)
  $newChatConnectionId.set(null)
  $profiles.set([])
  captureNewChatSource(null)
  setActiveSessionId(null)
  setSelectedStoredSessionId(null)
  setConnection(null)
  setSessions([])
  $sessionTiles.set([])
  vi.clearAllMocks()
})

describe('generic new session default routing', () => {
  it('keeps a new chat title on the backend alias that accepted the create', async () => {
    const { result, requestGateway } = mountActions()
    $newChatRoute.set({ connectionId: 'lab', profile: 'office', targetProfile: 'research' })
    $newChatProfile.set('office')
    setNewSessionTitle('weekly plan')

    await act(() => result.current.createBackendSessionForSend('hello'))
    expect(requestGateway).not.toHaveBeenCalled()
    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      'lab', 'office', 'session.title', { session_id: 'created', title: 'weekly plan', profile: 'research' },
      undefined, undefined, { targetProfile: 'research' }
    )
  })

  it('keeps Quick Entry create, prompt and optimistic row on the same backend alias after a host switch', async () => {
    const { result, requestGateway } = mountActions()
    const owner = { connectionId: 'lab', profile: 'office', targetProfile: 'research' }
    $newChatRoute.set(owner)
    $newChatProfile.set(owner.profile)
    vi.mocked(requestGatewayForAgent).mockImplementationOnce(async () => {
      vi.mocked(activeGatewayConnectionId).mockReturnValue('replacement')
      $newChatRoute.set({ ...owner, connectionId: 'replacement' })
      return { session_id: 'quick', stored_session_id: 'quick-id', info: {} }
    }).mockResolvedValueOnce({ status: 'complete' })

    await act(() => result.current.submitTextToNewSession('hello'))
    expect(requestGateway).not.toHaveBeenCalled()
    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      'lab', 'office', 'session.create', expect.objectContaining({ profile: 'research' }),
      undefined, undefined, { spawnPriority: 'foreground', targetProfile: 'research' }
    )
    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      'lab', 'office', 'prompt.submit', { session_id: 'quick', text: 'hello', profile: 'research' },
      undefined, undefined, { targetProfile: 'research' }
    )
    expect(getSessionOwnerHint('quick-id')).toEqual(owner)
    expect($sessions.get().find(row => row.id === 'quick-id')).toMatchObject({
      connection_id: 'lab', profile: 'research'
    })
  })

  it.each(['primary', 'Quick Entry'])('refuses a lost legacy activation before dispatch on %s', async action => {
    const { result, requestGateway } = mountActions()
    pinLegacyNewChatProfile('personal')
    vi.mocked(ensureGatewayProfile).mockImplementationOnce(async () => {
      vi.mocked(activeGatewayConnectionId).mockReturnValue(null)
      $activeGatewayProfile.set('different')
    })

    const send = action === 'primary' ? result.current.createBackendSessionForSend() :
      result.current.submitTextToNewSession('hello')
    await expect(send).rejects.toThrow()
    expect(ensureGatewayProfile).toHaveBeenCalledWith('personal', { forceLegacyRoute: true })
    expect(requestGateway).not.toHaveBeenCalled()
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
  })

  it.each([
    ['primary', 'success'], ['primary', 'compatibility retry'],
    ['Quick Entry', 'success'], ['Quick Entry', 'compatibility retry']
  ])('refuses a replacement legacy host on %s after create %s', async (action, response) => {
    const { result, requestGateway, navigate } = mountActions()
    applyConfiguredDefaultProjectDir('/folder')
    pinLegacyNewChatProfile('personal')
    requestGateway.mockImplementationOnce(async () => {
      vi.mocked(activeGatewayConnectionId).mockReturnValue('replacement')
      if (response === 'compatibility retry') {
        throw new Error('invalid params for session.create: cwd_explicit: unknown field')
      }
      return { session_id: 'old-runtime', stored_session_id: 'old-stored', info: {} } as never
    })

    const send = action === 'primary' ? result.current.createBackendSessionForSend() :
      result.current.submitTextToNewSession('hello')
    await expect(send).rejects.toThrow()
    expect(requestGateway).toHaveBeenCalledWith('session.create', expect.objectContaining({
      cwd_explicit: expect.any(Boolean), profile: 'personal'
    }))
    expect(requestGateway).toHaveBeenCalledTimes(1)
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
    expect($sessions.get()).toEqual([])
    expect(navigate).not.toHaveBeenCalled()
  })

  it.each(['saved', 'explicit'])('pins the legacy source across blocked %s create and retry', async kind => {
    const { result, requestGateway } = mountActions()
    const dial = deferred()
    const owner = { connectionId: null, profile: 'personal' }
    await act(() => setDefaultProfile(owner))
    vi.mocked(ensureGatewayProfile).mockImplementationOnce(async () => {
      await dial.promise
      $activeGatewayProfile.set(owner.profile)
      vi.mocked(activeGatewayConnectionId).mockReturnValue(null)
    })
    const id = `ambient-${kind}`
    requestGateway.mockRejectedValueOnce(new Error('temporarily unavailable'))
      .mockResolvedValueOnce({ session_id: `rt-${kind}`, stored_session_id: id, info: {} } as never)
    const target = kind === 'saved' ? undefined : { profile: owner.profile, route: null }
    const open = result.current.openNewSessionTile('center', target)
    const tile = $pendingSessionTiles.get()[0]
    expect(tile.profile).toBe(owner.profile)
    expect(requestGateway).not.toHaveBeenCalled()
    await act(async () => {
      dial.resolve()
      await open
    })
    expect(requestGateway).toHaveBeenCalledWith('session.create', expect.objectContaining({ profile: owner.profile }))
    expect(tile.$phase.get()).toBe('failed')
    expect(interruptedSessionTabs()).toMatchObject([owner])
    await act(async () => tile.retry())
    expect(requestGateway).toHaveBeenCalledTimes(2)
    expect(requestGateway.mock.calls[1]).toEqual(requestGateway.mock.calls[0])
    expect($sessionTiles.get()).toContainEqual(expect.objectContaining({ storedSessionId: id }))
    expect(interruptedSessionTabs()).toEqual([])
  })

  it.each(['held', 'failed'])('retains the draft and frozen request across a reload with a %s profile activation', async outcome => {
    const first = mountActions()
    const dial = deferred()
    const oldProjects = $portalAgentProjects.get()
    const owner = { connectionId: null, profile: 'personal' }
    const { project } = createPortalProject(owner, 'Local notes')!
    armPortalProjectNewChat(owner, project.id, [], null, { backend: false })
    vi.mocked(ensureGatewayProfile).mockImplementationOnce(() => dial.promise)
    const opening = first.result.current.openNewSessionTile('center', {
      ...newSessionSplitTarget(owner), claimPendingProject: true, cwd: '/initial'
    })
    const { key } = $pendingSessionTiles.get()[0]
    const stored = `activation-${outcome}`
    const destination = draftStorageKey(stored, 'personal')
    stashSessionDraft(key, 'still typing', [])
    try {
      await act(async () => {
        if (outcome === 'failed') {
          dial.reject(new Error('timed out'))
          await opening
        }
      })
      const [held] = interruptedSessionTabs()
      expect(held).toMatchObject({ key, connectionId: 'previous', params: { profile: 'personal', cwd: '/initial' } })
      expect(JSON.stringify(held)).not.toContain('still typing')

      cleanup()
      $pendingSessionTiles.set([])
      vi.mocked(activeGatewayConnectionId).mockReturnValue('replacement')
      const next = mountActions()
      const tile = $pendingSessionTiles.get()[0]
      expect(tile.key).toBe(key)
      expect(tile.$phase.get()).toBe('interrupted')
      expect(takeSessionDraft(tile.key).text).toBe('still typing')
      await act(async () => tile.retry())
      expect(next.requestGateway).not.toHaveBeenCalled()
      expect(tile.$phase.get()).toBe('failed')

      vi.mocked(activeGatewayConnectionId).mockReturnValue('previous')
      next.requestGateway.mockResolvedValueOnce({ session_id: 'recovered', stored_session_id: stored, info: {} } as never)
      await act(async () => tile.retry())
      expect(next.requestGateway).toHaveBeenCalledExactlyOnceWith('session.create', held.params)
      expect(takeSessionDraft(destination).text).toBe('still typing')
      expect(agentPortalProjectsFor($portalAgentProjects.get(), owner).sessionProject[stored]).toBe(project.id)
      expect(interruptedSessionTabs()).toEqual([])
    } finally {
      dial.resolve()
      await opening
      $portalAgentProjects.set(oldProjects)
      clearSessionDraft(key)
      clearSessionDraft(destination)
    }
    expect(first.requestGateway).not.toHaveBeenCalled()
  })

  it.each(['profile', 'host'])('refuses a different %s that won the legacy tile activation', async moved => {
    const { result, requestGateway } = mountActions()
    if (moved === 'profile') {vi.mocked(activeGatewayConnectionId).mockReturnValue(null)}
    vi.mocked(ensureGatewayProfile).mockImplementationOnce(async () => {
      $activeGatewayProfile.set(moved === 'profile' ? 'wrong' : 'personal')
      vi.mocked(activeGatewayConnectionId).mockReturnValue(moved === 'profile' ? null : 'replacement')
    })
    await act(() => result.current.openNewSessionTile('center', { profile: 'personal', route: null }))
    expect(requestGateway).not.toHaveBeenCalled()
    expect($pendingSessionTiles.get()[0].$phase.get()).toBe('failed')
    // Retain only the original editor and pre-activation source, never the losing landing.
    expect(interruptedSessionTabs()).toMatchObject([{
      connectionId: moved === 'profile' ? null : 'previous',
      activating: 'legacy',
      params: { profile: 'personal' }
    }])
  })

  it.each([true, false])('only the tab owns its project during creation and after close (backend %s)', async backend => {
    const { result } = mountActions()
    const owner = { connectionId: 'previous', profile: 'other' }
    const pending = deferred<{ session_id: string; stored_session_id: string; info: object }>()
    vi.mocked(requestGatewayForAgent).mockReturnValueOnce(pending.promise)
    armPortalProjectNewChat(owner, 'project-a', [], null, { backend })
    const open = result.current.openNewSessionTile('center', { route: owner, claimPendingProject: true })
    const draft = $pendingSessionTiles.get()[0]
    try {
      const primary = await buildSendSessionCreate('', owner, owner.profile, false, 'primary')
      expect(primary.params).not.toHaveProperty('project_id')
      expect(primary.pendingProject.pending).toBeNull()
      expect(claimPendingPortalProjectSession(owner, 'unrelated')).toBe(false)
      closePendingSessionTile(draft.key)
      expect($pendingPortalProjectForNewChat.get()).toBeNull()
    } finally {
      pending.resolve({ session_id: 'project-runtime', stored_session_id: 'project-saved', info: {} })
      await open
    }
  })

  it('never resends a rejected create field through the gateway that replaced the draft owner', async () => {
    const { result, requestGateway } = mountActions()
    requestGateway.mockImplementationOnce(async () => {
      vi.mocked(activeGatewayConnectionId).mockReturnValue('replacement')
      throw new Error('invalid params for session.create: cwd_explicit: unknown field')
    })
    await act(() => result.current.openNewSessionTile('center', { cwd: '/folder', profile: 'personal', route: null }))
    const draft = $pendingSessionTiles.get()[0]
    expect(draft.$phase.get()).toBe('failed')
    await act(async () => draft.retry())
    expect(requestGateway).toHaveBeenCalledTimes(1)
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
  })

  it.each(
    [
      { name: 'primary window control', query: '/' },
      { name: 'peer inherited legacy route', query: '/?peer=1&profile=boot-profile&connectionId=' },
      { name: 'peer inherited local', query: '/?peer=1&profile=other&connectionId=local' },
      { name: 'peer inherited another remote', query: '/?peer=1&profile=other&connectionId=original-remote' }
    ].flatMap(source => ['draft', 'slash', 'tile'].map(action => ({ ...source, action })))
  )('preserves a later device selection for $action: $name', async ({ query, action }) => {
    // beforeEach establishes the state after selecting `previous`/`other`.
    // There is no saved app default; launch hints must not repin the draft.
    window.history.replaceState(null, '', query)
    const selected = { connectionId: 'previous', profile: 'other' }
    const { result } = mountActions()
    expect(resolveNewChatOwnerRoute()).toEqual(selected)

    if (action === 'tile') {
      await act(() => result.current.openNewSessionTile('right'))
    } else {
      if (action === 'slash') {
        const slash = mountSlashCommand(result.current.startFreshSessionDraft)

        await act(() => slash.result.current('/new'))
      } else {
        act(() => result.current.selectSidebarItem({ action: 'new-session' } as never))
      }

      await act(() => result.current.createBackendSessionForSend())
    }

    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      selected.connectionId,
      selected.profile,
      'session.create',
      expect.objectContaining({ profile: selected.profile }),
      ...FOREGROUND_CREATE_DIAL
    )
    expect(getSessionOwnerHint('created-stored')).toEqual(selected)
  })

  it.each(['draft', 'tile'])('keeps a legacy default on the profile-only creation path for a %s', async action => {
    const { result, requestGateway } = mountActions()
    await act(() => setDefaultProfile({ connectionId: null, profile: 'personal' }))

    if (action === 'draft') {
      act(() => result.current.selectSidebarItem({ action: 'new-session' } as never))
      expect(resolveNewChatOwnerRoute()).toBeNull()
      await act(() => result.current.createBackendSessionForSend())
    } else {
      await act(() => result.current.openNewSessionTile('right'))
    }

    expect(ensureGatewayProfile).toHaveBeenCalledWith('personal', { forceLegacyRoute: true })
    expect(ensureGatewayAgent).not.toHaveBeenCalledWith('local', 'personal')
    expect(ensureGatewayAgent).not.toHaveBeenCalledWith('previous', 'personal')
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
    expect(requestGateway).toHaveBeenCalledWith('session.create', expect.objectContaining({ profile: 'personal' }))
  })

  it('keeps a legacy profile peer separate from the app default and the active source', async () => {
    window.history.replaceState(null, '', '/?peer=1&profile=peer-agent&profileWindow=1')
    const { result, requestGateway } = mountActions()
    await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
    act(() => result.current.selectSidebarItem({ action: 'new-session' } as never))
    expect(resolveNewChatOwnerRoute()).toBeNull()
    await act(() => result.current.createBackendSessionForSend())
    expect(ensureGatewayProfile).toHaveBeenCalledWith('peer-agent', { forceLegacyRoute: true })
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
    expect(requestGateway).toHaveBeenCalledWith('session.create', expect.objectContaining({ profile: 'peer-agent' }))
  })

  it('keeps an explicit legacy-profile tile request ahead of both defaults', async () => {
    const { result, requestGateway } = mountActions()
    await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
    await act(() => result.current.openNewSessionTile('right', { profile: 'chosen', route: null }))
    expect(requestGateway).toHaveBeenCalledWith('session.create', expect.objectContaining({ profile: 'chosen' }))
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
  })

  it('keeps a connectionless local agent split target off a stale remote new-chat route', async () => {
    const { result, requestGateway } = mountActions()
    setConnection({ mode: 'local' } as never)
    $profiles.set([{ name: 'default' }, { name: 'omar' }] as never)
    $newChatRoute.set({ connectionId: 'mini', profile: 'omar' })
    $newChatConnectionId.set('mini')
    $newChatProfile.set('omar')

    await act(() =>
      result.current.openNewSessionTile('center', newSessionSplitTarget({ connectionId: null, profile: 'omar' }))
    )

    expect(ensureGatewayProfile).toHaveBeenCalledWith('omar', { forceLegacyRoute: true })
    expect(requestGateway).toHaveBeenCalledWith('session.create', expect.objectContaining({ profile: 'omar' }))
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
    expect($sessionTiles.get()).toContainEqual(
      expect.objectContaining({ ownerProfile: 'omar', storedSessionId: 'ambient-stored' })
    )
  })

  it('does not mistake the configured default folder for explicit project routing', async () => {
    applyConfiguredDefaultProjectDir('/configured-default')
    const { result } = mountActions()
    await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
    act(() => result.current.selectSidebarItem({ action: 'new-session' } as never))
    expect($newChatRoute.get()).toEqual({ connectionId: 'lab', profile: 'research' })
    applyConfiguredDefaultProjectDir('')
  })

  it.each(['/', '/?peer=1&profile=opener&connectionId=opener-host'])(
    'routes /new to the saved default in %s',
    async query => {
      window.history.replaceState(null, '', query)
      const { result } = mountActions()
      const slash = mountSlashCommand(result.current.startFreshSessionDraft)

      await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
      await act(() => slash.result.current('/new'))
      expect($newChatRoute.get()).toEqual({ connectionId: 'lab', profile: 'research' })
    }
  )

  it('prefers a profile peer window over the app default after switching away', async () => {
    window.history.replaceState(null, '', '/?peer=1&profile=peer-agent&connectionId=peer-host&profileWindow=1')
    const { result } = mountActions()
    await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
    act(() => result.current.selectSidebarItem({ action: 'new-session' } as never))
    await act(() => result.current.createBackendSessionForSend())
    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      'peer-host',
      'peer-agent',
      'session.create',
      expect.objectContaining({ profile: 'peer-agent' }),
      ...FOREGROUND_CREATE_DIAL
    )
  })

  it.each([
    { options: undefined, connectionId: 'lab', profile: 'research' },
    { options: { profile: 'chosen' }, connectionId: 'previous', profile: 'chosen' },
    {
      options: { route: { connectionId: 'chosen-host', profile: 'chosen' } },
      connectionId: 'chosen-host',
      profile: 'chosen'
    },
    { options: { cwd: '/clicked-project' }, connectionId: 'previous', profile: 'other' }
  ])(
    'routes tiles by explicit intent before the saved default: $profile',
    async ({ options, connectionId, profile }) => {
      const { result } = mountActions()
      await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
      await act(() => result.current.openNewSessionTile('right', options))
      expect(requestGatewayForAgent).toHaveBeenCalledWith(
        connectionId,
        profile,
        'session.create',
        expect.objectContaining({ profile }),
        ...FOREGROUND_CREATE_DIAL
      )
      expect(getSessionOwnerHint('created-stored')).toEqual({ connectionId, profile })
    }
  )

  // `/new <name>` keeps both halves: the chat's own agent and the pending title.
  it.each(['/new', '/new Quarterly planning'])("starts %s typed in a chat with that chat's agent ahead of the saved default", async command => {
    const { result } = mountActions()
    await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
    setSessionOwnerHint('open-chat', { connectionId: 'previous', profile: 'chosen' })
    const slash = mountSlashCommand(result.current.startFreshSessionDraft, 'open-chat')

    await act(() => slash.result.current(command))
    await act(() => result.current.createBackendSessionForSend())

    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      'previous',
      'chosen',
      'session.create',
      expect.objectContaining({ profile: 'chosen' }),
      ...FOREGROUND_CREATE_DIAL
    )
    const titled = vi.mocked(requestGatewayForAgent).mock.calls.filter(call => call[2] === 'session.title')
    expect(titled.map(call => [call[0], call[1], (call[3] as { title?: string }).title])).toEqual(
      command === '/new' ? [] : [['previous', 'chosen', 'Quarterly planning']]
    )
  })

  it("keeps /new from a profile-only chat on that profile's legacy door, not the active remote", async () => {
    const { result, requestGateway } = mountActions()
    await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
    setSessions([{ id: 'legacy-chat', profile: 'chosen' } as never])
    const slash = mountSlashCommand(result.current.startFreshSessionDraft, 'legacy-chat')

    await act(() => slash.result.current('/new'))
    expect(resolveNewChatOwnerRoute()).toBeNull()
    await act(() => result.current.createBackendSessionForSend())

    expect(ensureGatewayProfile).toHaveBeenCalledWith('chosen', { forceLegacyRoute: true })
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
    expect(requestGateway).toHaveBeenCalledWith('session.create', expect.objectContaining({ profile: 'chosen' }))
  })

  it.each([
    { connectionId: 'lab', profile: 'research' },
    { connectionId: 'local', profile: 'personal' }
  ])('uses the saved exact owner only for a new draft: $connectionId/$profile', async saved => {
    const { result, requestGateway } = mountActions()
    await act(() => setDefaultProfile(saved))
    expect($activeSessionId.get()).toBe('existing-runtime')
    expect($newChatProfile.get()).toBe('other')

    act(() => result.current.selectSidebarItem({ action: 'new-session' } as never))
    await act(() => result.current.createBackendSessionForSend('hello'))

    const expected = saved
    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      expected.connectionId,
      expected.profile,
      'session.create',
      expect.objectContaining({ profile: expected.profile }),
      ...FOREGROUND_CREATE_DIAL
    )
    expect(getSessionOwnerHint('created-stored')).toEqual(expected)
    expect($sessions.get().find(row => row.id === 'created-stored')).toMatchObject({
      connection_id: expected.connectionId,
      profile: expected.profile
    })
    expect(requestGateway).not.toHaveBeenCalled()
  })

  // HADESK-560: a saved default is the startup profile; once the user picks an
  // owner in this window, generic New session follows that pick.
  it.each(['draft', 'slash', 'tile'])('keeps an agent pick ahead of the saved default for a %s', async action => {
    const { result } = mountActions()
    await act(() => setDefaultProfile({ connectionId: 'lab', profile: 'research' }))
    await act(async () => newSessionInAgent({ connectionId: 'previous', profile: 'chosen' }))

    if (action === 'tile') {
      await act(() => result.current.openNewSessionTile('right'))
    } else {
      if (action === 'slash') {
        const slash = mountSlashCommand(result.current.startFreshSessionDraft)

        await act(() => slash.result.current('/new'))
      } else {
        act(() => result.current.selectSidebarItem({ action: 'new-session' } as never))
      }

      await act(() => result.current.createBackendSessionForSend())
    }

    expect(ensureGatewayAgent).not.toHaveBeenCalledWith('lab', 'research')
    expect(requestGatewayForAgent).toHaveBeenCalledWith(
      'previous',
      'chosen',
      'session.create',
      expect.objectContaining({ profile: 'chosen' }),
      ...FOREGROUND_CREATE_DIAL
    )
  })
})
