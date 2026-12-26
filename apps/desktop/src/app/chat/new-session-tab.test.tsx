import { act, cleanup, renderHook } from '@testing-library/react'
import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import { useSessionActions } from '@/app/session/hooks/use-session-actions'
import type { ClientSessionState } from '@/app/types'
import * as model from '@/components/pane-shell/tree/model'
import { paneChrome } from '@/components/pane-shell/tree/renderer/track-model'
import { closeFocusedTreeTab } from '@/components/pane-shell/tree/close-focused-tab'
import * as tree from '@/components/pane-shell/tree/store'
import { setWorkspaceScope } from '@/components/pane-shell/workspace-scope'
import { registry } from '@/contrib/registry'
import type { DesktopProfileRoute } from '@/global'
import { createClientSessionState } from '@/lib/chat-runtime'
import {
  clearSessionDraft,
  freshDraftScope,
  onComposerDraftSyncRequest,
  stashSessionDraft,
  takeSessionDraft
} from '@/store/composer'
import { draftStorageKey } from '@/store/composer-draft-owner'
import { draftRetry, readDraftRetry, writeDraftRetry } from '@/store/composer-draft-retry'
import { interruptedSendScopes, journalOutgoingSend } from '@/store/composer-outbox'
import { clearQueuedPrompts, enqueueQueuedPrompt, getQueuedPrompts } from '@/store/composer-queue'
import { $defaultProfileRoute, setDefaultProfile } from '@/store/default-profile'
import { activeGatewayConnectionId, requestGatewayForAgent } from '@/store/gateway'
import { $pendingPortalProjectForNewChat, armPortalProjectNewChat } from '@/store/portal-projects'
import {
  $activeGatewayProfile,
  $newChatConnectionId,
  $newChatProfile,
  $newChatRoute,
  ensureGatewayAgent,
  ensureGatewayProfile
} from '@/store/profile'
import { $projectScope, ALL_PROJECTS } from '@/store/project-scope'
import * as session from '@/store/session'
import * as states from '@/store/session-states'
import { makeSessionInfo } from '@/test/session-info'

import { $workspaceIsPage } from '../routes'

import { $pendingNewSessionTabs, newSessionTabKey, openNewSessionTab, openNewSessionTabFor } from './new-session-tab'
import { interruptedSessionTabs, type PendingTabRecovery, rememberPendingTab } from './pending-session-recovery'
import {
  $pendingSessionTiles,
  awaitPendingSessionTile,
  closePendingSessionTile,
  frontPendingSessionTile
} from './pending-session-tile'
import { SessionTilePane, watchSessionTiles } from './session-tile'

vi.mock('@/store/profile', async original => ({
  ...(await original<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn(async () => undefined),
  ensureGatewayProfile: vi.fn(async () => undefined)
}))
vi.mock('@/store/gateway', async original => ({
  ...(await original<Record<string, unknown>>()),
  activeGatewayConnectionId: vi.fn(() => 'old-host'),
  requestGatewayForAgent: vi.fn(),
  retainGatewayForAgent: vi.fn(async () => () => undefined)
}))

beforeAll(() => {
  const disposeWorkspace = registry.register({
    area: 'panes',
    data: { placement: 'main', uncloseable: true },
    id: 'workspace',
    render: () => null,
    title: 'Chat'
  })

  tree.watchContributedPanes()
  watchSessionTiles()

  return disposeWorkspace
})

const OLD = { connectionId: 'old-host', profile: 'old-profile' }
const NEW = { connectionId: 'new-host', profile: 'new-profile' }

/** The tab-strip "+" (`openNewSessionTab`) over the real hook. */
function mountPlus(requestGateway = vi.fn(async () => ({}) as never)) {
  const openNewSessionTile = mountPlusActions(requestGateway)

  return Object.assign(() => openNewSessionTab(openNewSessionTile), {
    openTile: openNewSessionTile
  })
}

/** An agent card's "+" while main holds a chat (`onNewSessionSplit('center', target)`). */
function mountAgentPlus(target: { profile: string; route: typeof OLD }, requestGateway = vi.fn(async () => ({}) as never)) {
  const openNewSessionTile = mountPlusActions(requestGateway)

  return () => openNewSessionTabFor(openNewSessionTile, target)
}

/** The real hook, with the window's runtime cache backed by the real store. */
function mountPlusActions(requestGateway = vi.fn(async () => ({}) as never)) {
  const ref = <T,>(current: T) => ({ current })

  const { result } = renderHook(() =>
    useSessionActions({
      activeSessionId: 'existing-runtime',
      activeSessionIdRef: ref<string | null>('existing-runtime'),
      busyRef: ref(false),
      creatingSessionRef: ref(false),
      ensureSessionState: () => createClientSessionState(),
      getRouteToken: () => 'route',
      getRoutedStoredSessionId: () => null,
      navigate: vi.fn(),
      requestGateway,
      resetViewSync: vi.fn(),
      routedSessionId: null,
      runtimeIdByStoredSessionIdRef: ref(new Map()),
      selectedStoredSessionId: null,
      selectedStoredSessionIdRef: ref<string | null>(null),
      sessionStateByRuntimeIdRef: ref(new Map()),
      syncSessionStateToView: vi.fn(),
      updateSessionState: (id: string, updater: (state: ClientSessionState) => ClientSessionState) => {
        const next = updater(states.$sessionStates.get()[id] ?? createClientSessionState())
        states.$sessionStates.set({ ...states.$sessionStates.get(), [id]: next })

        return next
      }
    })
  )

  return result.current.openNewSessionTile
}

/** Each session.create answers only when the test releases it. */
function holdCreates(info: { cwd?: string } = {}) {
  const releases: (() => void)[] = []
  let n = 0

  vi.mocked(requestGatewayForAgent).mockImplementation((_connectionId, _profile, method) => {
    if (method !== 'session.create') {
      return Promise.resolve({})
    }

    const id = ++n

    return new Promise(resolve => {
      releases.push(() => resolve({ session_id: `rt-${id}`, stored_session_id: `draft-${id}`, info }))
    })
  })

  return releases
}

const creates = () => vi.mocked(requestGatewayForAgent).mock.calls.filter(call => call[2] === 'session.create')
const flush = () => act(async () => new Promise(resolve => setTimeout(resolve, 0)))

function reset() {
  $pendingSessionTiles.get().forEach(tile => closePendingSessionTile(tile.key))
  states.$sessionTiles.get().forEach(tile => states.discardSessionTile(tile.storedSessionId))
  states.$sessionStates.set({})
  tree.$layoutTree.set(null)
  tree.$activeTreeGroup.set(null)
  session._resetSessionOwnerHintsForTests()
  session.$selectedStoredSessionId.set(null)
  session.setActiveSessionId(null)
  session.setMessages([])
  session.setSessions([])
  session.setConnection(null)
  session.applyConfiguredDefaultProjectDir(null)
  session.setCurrentCwdTransient('')
  session.setCurrentCwdExplicit(false)
  session.setWorkspaceCwdOwner(null)
  clearSessionDraft(freshDraftScope())
  $workspaceIsPage.set(false)
  setWorkspaceScope('sessions')
  $defaultProfileRoute.set(null)
  $newChatRoute.set(null)
  $newChatProfile.set(null)
  $newChatConnectionId.set(null)
  for (const id of ['draft-1', 'draft-2']) {
    clearSessionDraft(id)
    clearSessionDraft(draftStorageKey(id, OLD))
    clearSessionDraft(draftStorageKey(id, NEW))
  }
  $pendingPortalProjectForNewChat.set(null)
  window.localStorage.clear()
  window.sessionStorage.clear()
}

beforeEach(async () => {
  reset()
  tree.declareDefaultTree(model.group(['workspace'], { active: 'workspace', id: 'main' }))
  $activeGatewayProfile.set('old-profile')
  $projectScope.set(ALL_PROJECTS)
  window.hermesDesktop = { profile: { setDefault: async (route: DesktopProfileRoute) => route } } as never
  vi.mocked(activeGatewayConnectionId).mockReturnValue('old-host')
  vi.mocked(requestGatewayForAgent).mockReset()
  await setDefaultProfile(OLD)
  // Main shows a loaded conversation, so the "+" has no blank main to front.
  session.$selectedStoredSessionId.set('loaded-chat')
  session.setActiveSessionId('existing-runtime')
})

afterEach(() => {
  cleanup()
  reset()
  vi.clearAllMocks()
})

describe('the registered New session "+" action (#145594)', () => {
  it('isolates unfinished creates across two Webapp paths in the same browser tab', () => {
    const host = window as Window & { __HERMES_BASE_PATH__?: string }
    const owner = host.__HERMES_BASE_PATH__
    const key = '__new__:tile:pending'
    const draft: PendingTabRecovery = {
      key, cwd: '', connectionId: null, profile: 'default', generic: true, listed: true, dir: 'center',
      scope: { workspaceMode: 'sessions' }, params: { profile: 'default', request_id: 'first' }
    }

    try {
      host.__HERMES_BASE_PATH__ = '/alpha/'
      rememberPendingTab(key, draft)
      host.__HERMES_BASE_PATH__ = '/beta'
      expect(interruptedSessionTabs()).toEqual([])
      rememberPendingTab(key)
      host.__HERMES_BASE_PATH__ = 'alpha'
      expect(interruptedSessionTabs()).toEqual([draft])
    } finally {
      host.__HERMES_BASE_PATH__ = '/alpha'
      rememberPendingTab(key)
      if (owner === undefined) {delete host.__HERMES_BASE_PATH__}
      else {host.__HERMES_BASE_PATH__ = owner}
    }
  })

  it('fronts a blank main instead of creating a session', async () => {
    session.$selectedStoredSessionId.set(null)
    session.setActiveSessionId(null)
    const plus = mountPlus()

    plus()
    plus()
    plus()
    await flush()

    expect(creates()).toHaveLength(0)
  })

  it('opens a focused local pane synchronously, and respects a tab switch before the gateway answers', async () => {
    const releases = holdCreates()
    const plus = mountPlus()

    plus()
    const group = model.findGroupOfPane(tree.$layoutTree.get()!, 'workspace')!
    expect(group.active).toMatch(/^session-draft:/)
    expect(states.$focusedRuntimeId.get()).toBeNull()
    expect(states.$focusedWorkspaceCwd.get()).toBe('')
    expect(creates()).toHaveLength(0)
    expect(states.$sessionTiles.get()).toEqual([])
    tree.revealTreePane('workspace')
    expect(states.$focusedRuntimeId.get()).toBe('existing-runtime')
    await flush()
    await act(async () => releases[0]())
    await flush()

    expect(model.findGroupOfPane(tree.$layoutTree.get()!, 'workspace')).toMatchObject({
      active: 'workspace',
      panes: ['workspace', 'session-tile:draft-1']
    })
  })

  it('binds the stored tile to the same editor type and key as the pending tab', async () => {
    const releases = holdCreates()
    const plus = mountPlus()
    const body = (id: string) => paneChrome(registry.getArea('panes').find(p => p.id === id)).stableBody

    plus()
    const draft = $pendingSessionTiles.get()[0]
    expect(body(draft.pane)).toMatchObject({
      key: draft.pane,
      node: { type: SessionTilePane, props: { draftKey: draft.key, storedSessionId: '' } }
    })

    await flush()
    await act(async () => releases[0]())
    await flush()

    expect(body('session-tile:draft-1')).toMatchObject({
      key: draft.pane,
      node: { type: SessionTilePane, props: { storedSessionId: 'draft-1' } }
    })
  })

  it('keeps an already stored editor stable when the sidebar updates its title', () => {
    const pane = () => registry.getArea('panes').find(p => p.id === 'session-tile:restored')
    const row = makeSessionInfo({ id: 'restored', profile: OLD.profile, title: 'Initial title' })

    session.setSessions([row])
    states.openSessionTile(row.id, 'center', 'workspace')
    expect(pane()?.title).toBe('Initial title')
    expect(paneChrome(pane()).stableBody?.key).toBe('session-tile:restored')

    session.setSessions([{ ...row, title: 'Renamed' }])
    expect(pane()?.title).toBe('Renamed')
    expect(paneChrome(pane()).stableBody).toMatchObject({
      key: 'session-tile:restored',
      node: { type: SessionTilePane, props: { storedSessionId: row.id } }
    })
  })

  it('can open a second owner before the first create returns, preserving click order and focus', async () => {
    const releases = holdCreates()
    const plus = mountPlus()

    plus()
    await flush()
    await act(() => setDefaultProfile(NEW))
    plus()
    await flush()
    expect(creates().map(call => call.slice(0, 2))).toEqual([
      [OLD.connectionId, OLD.profile],
      [NEW.connectionId, NEW.profile]
    ])
    await act(async () => releases[1]())
    await act(async () => releases[0]())
    await flush()
    expect(model.findGroupOfPane(tree.$layoutTree.get()!, 'workspace')).toMatchObject({
      active: 'session-tile:draft-2',
      panes: ['workspace', 'session-tile:draft-1', 'session-tile:draft-2']
    })
  })

  it('coalesces only an untouched pending tab of the exact selected bot, including its backend alias', async () => {
    const releases = holdCreates()
    const plus = mountPlus()
    const selectBot = (targetProfile: string) =>
      setWorkspaceScope('bots', 'same-host-bot', { kind: 'route', route: { ...OLD, targetProfile } })

    act(() => {
      selectBot('one')
    })
    plus()
    plus()
    act(() => {
      selectBot('two')
    })
    plus()
    plus()
    await flush()

    expect(creates().map(call => call[3]?.profile)).toEqual(['one', 'two'])
    await act(async () => releases.forEach(release => release()))
    expect(states.$sessionTiles.get().map(tile => tile.ownerRoute?.targetProfile)).toEqual(['one', 'two'])
  })

  it('makes a second draft for new text or attachments, transferring each to its own exact window slot', async () => {
    const releases = holdCreates()
    const plus = mountPlus()
    const attached = { id: 'url:a', kind: 'url' as const, label: 'source A' }

    plus()
    const first = $pendingSessionTiles.get()[0]
    const stop = onComposerDraftSyncRequest(({ mode, target }) => {
      if (mode === 'flush' && target === `tile:${first.key}`) {
        stashSessionDraft(first.key, '', [attached])
      }
    })

    try {
      plus()
      const second = $pendingSessionTiles.get()[1]
      stashSessionDraft(second.key, 'text for B', [])
      await flush()
      expect(creates()).toHaveLength(2)
      expect(creates()[0][3]?.request_id).not.toEqual(creates()[1][3]?.request_id)
      await act(async () => releases[1]())
      await act(async () => releases[0]())
      await flush()

      const persisted = window.localStorage.getItem('hermes.desktop.sessionTiles.v2')!
      expect(persisted).not.toContain('session-draft:')
      expect(persisted).not.toContain('__new__:tile:')
      expect(persisted.indexOf('draft-1')).toBeGreaterThan(-1)
      expect(persisted.indexOf('draft-2')).toBeGreaterThan(persisted.indexOf('draft-1'))
      expect(takeSessionDraft(draftStorageKey('draft-1', OLD))).toEqual({ text: '', attachments: [attached] })
      expect(takeSessionDraft(draftStorageKey('draft-2', OLD))).toEqual({ text: 'text for B', attachments: [] })
      expect(takeSessionDraft(first.key).attachments).toEqual([])
      expect(takeSessionDraft(second.key).text).toBe('')
      expect(takeSessionDraft(null).text).toBe('')
      expect(ensureGatewayAgent).not.toHaveBeenCalled()
      expect(model.findGroupOfPane(tree.$layoutTree.get()!, 'workspace')?.panes).toEqual([
        'workspace',
        'session-tile:draft-1',
        'session-tile:draft-2'
      ])
    } finally {
      stop()
    }
  })

  it('refuses a duplicate create result before overwriting the earlier tile or moving its attachments', async () => {
    vi.mocked(requestGatewayForAgent).mockResolvedValue({ session_id: 'rt-1', stored_session_id: 'draft-1', info: {} })
    const plus = mountPlus()
    plus()
    await flush()
    await act(() => setDefaultProfile(NEW))
    plus()
    const second = $pendingSessionTiles.get()[0]
    stashSessionDraft(second.key, 'only for second owner', [])
    await flush()
    expect(second.$phase.get()).toBe('failed')
    expect(takeSessionDraft(second.key).text).toBe('only for second owner')
    expect(takeSessionDraft(draftStorageKey('draft-1', OLD)).text).toBe('')
    expect(states.$sessionTiles.get()).toMatchObject([{ storedSessionId: 'draft-1', ownerRoute: OLD }])
    expect(session.getSessionOwnerHint('draft-1')).toMatchObject(OLD)
    expect(requestGatewayForAgent).not.toHaveBeenCalledWith(
      expect.anything(),
      expect.anything(),
      'session.close',
      expect.anything()
    )
  })

  it.each(['text', 'attachment', 'retry', 'queue', 'outbox', 'sending', 'scoped'])(
    'keeps an interrupted tab recoverable beside an existing same-id %s', async conflict => {
      const id = 'draft-1'
      const destination = draftStorageKey(id, NEW)
      const stash = conflict === 'scoped' ? destination : id
      const retry = draftRetry('previous-send', 'older', [])
      const entry = ['outbox', 'sending'].includes(conflict) ? journalOutgoingSend(id, retry) : undefined
      if (conflict === 'outbox') {entry?.defer()}
      if (conflict === 'text' || conflict === 'scoped') {stashSessionDraft(stash, 'older', [])}
      if (conflict === 'attachment') {stashSessionDraft(id, '', [{ id: 'other', kind: 'file', label: 'older' }])}
      if (conflict === 'retry') {writeDraftRetry(id, retry)}
      if (conflict === 'queue') {enqueueQueuedPrompt(id, { text: 'older', attachments: [] })}
      const before = takeSessionDraft(stash)
      // A third, known owner remains independent even after the collision clears.
      stashSessionDraft(draftStorageKey(id, OLD), 'different owner', [])
      const releases = holdCreates()
      const plus = mountPlus()
      const opening = plus.openTile('center', { route: NEW, listed: false })
      const draft = $pendingSessionTiles.get()[0]
      stashSessionDraft(draft.key, 'new text', [])
      const waiting = awaitPendingSessionTile(draft, 'new text')
      expect(draft.$phase.get()).toEqual({ preview: 'new text' })
      expect(awaitPendingSessionTile(draft, 'duplicate')).toBeNull()
      expect(draft.$phase.get()).toEqual({ preview: 'new text' })
      await flush()
      try {
        await act(async () => {
          releases[0]()
          await opening
        })
        await expect(waiting).resolves.toBeNull()
        expect(draft.$phase.get()).toBe('failed')
        expect(takeSessionDraft(draft.key).text).toBe('new text')
        expect(takeSessionDraft(stash)).toEqual(before)
        if (conflict === 'retry') {expect(readDraftRetry(id)).toEqual(retry)}
        if (conflict === 'queue') {expect(getQueuedPrompts(id)[0]?.text).toBe('older')}
        if (conflict === 'outbox') {expect(interruptedSendScopes()).toContain(id)}
        expect(states.$sessionTiles.get()).toEqual([])
        expect(session.getSessionOwnerHint(id)).toBeUndefined()
        expect(interruptedSessionTabs()).toMatchObject([{ key: draft.key, params: creates()[0][3] }])
      } finally {
        entry?.retire()
        clearSessionDraft(stash)
        clearQueuedPrompts(id)
        writeDraftRetry(id, undefined)
      }

      cleanup()
      $pendingSessionTiles.set([])
      mountPlus()
      const recovered = $pendingSessionTiles.get()[0]
      expect(recovered.$phase.get()).toBe('interrupted')
      expect(takeSessionDraft(recovered.key).text).toBe('new text')
      expect(creates()).toHaveLength(1)
      vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({ session_id: 'rt-1', stored_session_id: id, info: {} })
      recovered.retry()
      await flush()
      expect(creates()[1]).toEqual(creates()[0])
      expect(takeSessionDraft(destination).text).toBe('new text')
      expect(takeSessionDraft(draftStorageKey(id, OLD)).text).toBe('different owner')
      expect(interruptedSessionTabs()).toEqual([])
    }
  )

  it('restores only the editor after interrupted create and retries the original owner, project and exact request', async () => {
    const releases = holdCreates()
    const plus = mountPlus()
    armPortalProjectNewChat(OLD, 'existing-project', [], null, { backend: true })
    void plus.openTile('center', {
      cwd: '/project',
      route: OLD,
      claimPendingProject: true,
      listed: false
    })
    const { key } = $pendingSessionTiles.get()[0]
    journalOutgoingSend(key, draftRetry('interrupted', 'first send', [])).defer()
    stashSessionDraft(key, 'text held during reload', [])
    await flush()
    expect(interruptedSessionTabs()).toMatchObject([{ key, projectId: 'existing-project', params: creates()[0][3] }])
    expect(JSON.stringify(interruptedSessionTabs())).not.toContain('text held during reload')

    // Drop this document's runtime state, retaining its window storage just as a reload does.
    cleanup()
    $pendingSessionTiles.set([])
    await setDefaultProfile(NEW)
    armPortalProjectNewChat(NEW, 'different-project', [], null)
    mountPlus()
    await flush()

    const restored = $pendingSessionTiles.get()[0]
    expect(restored.key).toBe(key)
    expect(takeSessionDraft(restored.key).text).toBe('text held during reload')
    expect(restored.$phase.get()).toBe('interrupted')
    expect(creates()).toHaveLength(1)
    restored.retry()
    await flush()
    expect(creates()).toHaveLength(2)
    expect(creates()[1]).toEqual(creates()[0])
    await act(async () => releases[1]())
    await flush()
    const destination = draftStorageKey('draft-2', OLD)
    expect(takeSessionDraft(destination).text).toBe('text held during reload')
    expect(interruptedSendScopes()).toContain(destination)
    expect(interruptedSendScopes()).not.toContain(key)
    expect(interruptedSessionTabs()).toEqual([])
    expect($pendingPortalProjectForNewChat.get()?.projectId).toBe('different-project')
    expect(vi.mocked(requestGatewayForAgent).mock.calls.map(call => call[2])).not.toContain('prompt.submit')
  })

  it.each([false, true])('keeps cwd_explicit=%s when restoring the focused center tab', async explicit => {
    const cwd = '/initial-folder'
    const releases = holdCreates({ cwd })
    session.applyConfiguredDefaultProjectDir(cwd)
    const plus = mountPlus()
    act(() => {
      void plus.openTile('center', { route: OLD, cwd: explicit ? cwd : undefined, listed: false })
    })
    await flush()
    expect(creates()[0][3]).toMatchObject({ cwd, cwd_explicit: explicit })

    cleanup()
    $pendingSessionTiles.set([])
    session.applyConfiguredDefaultProjectDir('/other-folder')
    session.setCurrentCwdTransient('/other-folder')
    session.setCurrentCwdExplicit(!explicit)
    mountPlus()
    await flush()

    const restored = $pendingSessionTiles.get()[0]
    act(() => {
      frontPendingSessionTile(restored)
      restored.retry()
    })
    await flush()
    expect(creates()[1]).toEqual(creates()[0])
    await act(async () => releases[1]())
    await flush()

    expect(session.$workspaceCwdOwner.get()).toBe('draft-2')
    expect(session.$currentCwd.get()).toBe(cwd)
    expect(session.$currentCwdExplicit.get()).toBe(explicit)
  })

  it('keeps the clicked project through an early activation failure even after a new project is armed', async () => {
    const ambient = vi.fn(async () => ({ session_id: 'rt-1', stored_session_id: 'draft-1', info: {} }) as never)
    vi.mocked(ensureGatewayProfile).mockRejectedValueOnce(new Error('activation failed'))
    vi.mocked(requestGatewayForAgent).mockResolvedValue({ projects: [] })
    const plus = mountPlus(ambient)

    armPortalProjectNewChat(OLD, 'first-project', [], null, { backend: true })
    await act(() => plus.openTile('center', { claimPendingProject: true, route: null }))
    const draft = $pendingSessionTiles.get()[0]
    expect(draft.$phase.get()).toBe('failed')
    expect(ambient).not.toHaveBeenCalled()
    armPortalProjectNewChat(OLD, 'different-project', [], null, { backend: true })

    await act(async () => draft.retry())
    await flush()
    expect(ambient).toHaveBeenCalledWith('session.create', expect.objectContaining({ project_id: 'first-project' }))
    expect($pendingPortalProjectForNewChat.get()?.projectId).toBe('different-project')
  })

  it.each(['host', 'profile'])('does not let an idle legacy retry swallow + after changing the active %s', async change => {
    await setDefaultProfile({ connectionId: null, profile: OLD.profile })
    if (change === 'profile') {
      vi.mocked(activeGatewayConnectionId).mockReturnValue(null)
    }

    const ambient = vi.fn(async (_method?: string, _params?: Record<string, unknown>) =>
      ({ session_id: 'new-rt', stored_session_id: 'new-draft', info: {} }) as never
    )
    ambient.mockRejectedValueOnce(new Error('gateway down'))
    const plus = mountPlus(ambient)

    await act(async () => plus())
    await flush()
    expect(ambient).toHaveBeenCalledTimes(1)
    const first = $pendingSessionTiles.get()[0]
    expect(first.$phase.get()).toBe('failed')

    if (change === 'host') {
      vi.mocked(activeGatewayConnectionId).mockReturnValue('replacement-host')
    } else {
      $activeGatewayProfile.set(NEW.profile)
      vi.mocked(ensureGatewayProfile).mockImplementationOnce(async () => {
        $activeGatewayProfile.set(OLD.profile)
      })
    }

    await act(async () => plus())
    await flush()
    expect(ambient).toHaveBeenCalledTimes(2)
    expect(ambient.mock.calls[1][1]?.request_id).not.toBe(ambient.mock.calls[0][1]?.request_id)
    expect(first.$phase.get()).toBe('failed')
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['new-draft'])
  })

  it.each(['same', 'changed'])('reuses an unlisted blank only on the correct ambient profile (%s)', async variant => {
    $defaultProfileRoute.set(null)
    vi.mocked(activeGatewayConnectionId).mockReturnValue(null)
    session.setConnection({ mode: 'remote', sharedPrimary: true, profile: OLD.profile } as never)
    let count = 0
    const ambient = vi.fn(async () => {
      const number = ++count

      return { session_id: `ambient-rt-${variant}-${number}`, stored_session_id: `blank-${variant}-${number}`, info: {} } as never
    })
    const plus = mountPlus(ambient)
    await act(async () => plus())
    await flush()

    expect(ambient).toHaveBeenCalledTimes(1)
    const first = states.$sessionTiles.get()[0]
    expect(states.knownOwnerForSession(first.storedSessionId)).toBe(OLD.profile)
    expect(first.ownerProfile).toBeUndefined()
    if (variant === 'changed') {
      await setDefaultProfile({ connectionId: null, profile: 'default' })
      vi.mocked(ensureGatewayProfile).mockImplementationOnce(async () => {
        $activeGatewayProfile.set('default')
      })
    }

    try {
      await act(async () => plus())
      await flush()
      expect(ambient).toHaveBeenCalledTimes(variant === 'changed' ? 2 : 1)
    } finally {
      // Leave the original tab bucket visible for the shared fixture cleanup.
      states.$sessionTiles.get().forEach(tile => states.discardSessionTile(tile.storedSessionId))
      $activeGatewayProfile.set(OLD.profile)
    }
  })

  it('never binds, closes or retries an ambient draft through a replacement gateway', async () => {
    let resolve!: (value: unknown) => void
    const ambient = vi.fn(
      async () =>
        (await new Promise<unknown>(done => {
          resolve = done
        })) as never
    )
    const plus = mountPlus(ambient)
    const opening = plus.openTile('center', { listed: false, route: null })
    const draft = $pendingSessionTiles.get()[0]
    await flush()

    expect(ambient).toHaveBeenCalledTimes(1)
    vi.mocked(activeGatewayConnectionId).mockReturnValue('replacement-host')
    await act(async () => {
      resolve({ session_id: 'original-runtime', stored_session_id: 'original-id', info: {} })
      await opening
    })

    expect(draft.$phase.get()).toBe('failed')
    await expect(awaitPendingSessionTile(draft)).resolves.toBeNull()
    expect(draft.$phase.get()).toBe('failed')
    expect(states.$sessionTiles.get()).toEqual([])
    expect(ambient).toHaveBeenCalledTimes(1)
    expect(requestGatewayForAgent).not.toHaveBeenCalled()
  })

  it('closes a pending tab before dial with no RPC and no late resurrection', async () => {
    holdCreates()
    const plus = mountPlus()
    plus()
    expect(closeFocusedTreeTab()).toBe(true)
    await flush()
    expect(creates()).toHaveLength(0)
    expect($pendingSessionTiles.get()).toEqual([])
    expect(states.$sessionTiles.get()).toEqual([])
  })

  it('releases a closed pending runtime on its captured owner while a new tab remains open', async () => {
    const releases = holdCreates()
    const plus = mountPlus()
    plus()
    await flush()
    expect(closeFocusedTreeTab()).toBe(true)
    await act(() => setDefaultProfile(NEW))
    plus()
    await flush()
    await act(async () => releases[0]())
    await act(async () => releases[1]())
    expect(requestGatewayForAgent).toHaveBeenCalledWith(OLD.connectionId, OLD.profile, 'session.close', {
      session_id: 'rt-1'
    })
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['draft-2'])
    expect(session.getSessionOwnerHint('draft-1')).toBeUndefined()
  })

  it('reserves the requested project split without changing the active project on late success', async () => {
    const releases = holdCreates()
    const plus = mountPlus()
    session.setCurrentCwdExplicit(false)
    const opening = plus.openTile('right', { anchor: 'workspace', cwd: '/repo/work', route: OLD })
    const draft = $pendingSessionTiles.get()[0]
    const group = model.findGroupOfPane(tree.$layoutTree.get()!, draft.pane)!
    expect(group.id).not.toBe('main')
    expect(draft.cwd).toBe('/repo/work')
    expect(session.$currentCwdExplicit.get()).toBe(false)
    tree.noteActiveTreeGroup('main')
    await flush()
    expect(creates()[0][3]).toMatchObject({ cwd: '/repo/work', cwd_explicit: true })
    await act(async () => {
      releases[0]()
      await opening
    })
    expect(model.findGroupOfPane(tree.$layoutTree.get()!, 'session-tile:draft-1')?.id).toBe(group.id)
    expect(tree.$activeTreeGroup.get()).toBe('main')
    expect(states.$sessionTiles.get()[0]).toMatchObject({ anchor: 'workspace', dir: 'right', ownerRoute: OLD })
    expect(session.$sessions.get().some(row => row.id === 'draft-1')).toBe(true)
  })

  it.each(['pending', 'bound'])('keeps a %s tab reachable but separate while middleware holds its first send', async phase => {
    const releases = holdCreates()
    const plus = mountPlus()
    act(() => { plus() })
    await flush()
    const first = $pendingSessionTiles.get()[0]
    const send = journalOutgoingSend(first.key, draftRetry('held', 'first chat', []))
    const stop = first.$binding.listen(binding => {
      if (binding) { send.move(draftStorageKey(binding.storedSessionId, OLD)) }
    })

    try {
      if (phase === 'bound') {
        await act(async () => releases[0]())
      }
      act(() => { plus() })
      await flush()
      expect(creates()).toHaveLength(2)
      const pane = phase === 'pending' ? first.pane : 'session-tile:draft-1'
      const active = () => model.findGroupOfPane(tree.$layoutTree.get()!, 'workspace')?.active
      expect(active()).not.toBe(pane)
      act(() => {
        if (phase === 'pending') {
          frontPendingSessionTile(first)
        } else {
          states.focusOpenSession('draft-1')
        }
      })
      expect(active()).toBe(pane)
    } finally {
      await act(async () => releases.forEach(release => release()))
      stop()
      send.retire()
    }
  })

  it('keeps a still-pending create single-flight: repeated clicks land on that one draft', async () => {
    const releases = holdCreates()
    const plus = mountPlus()

    plus()
    await flush()
    plus()
    plus()
    await flush()
    await act(async () => releases.forEach(release => release()))
    await flush()

    expect(creates()).toHaveLength(1)
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['draft-1'])

    // Settled: the draft is now a real blank tab, and "+" keeps fronting it.
    plus()
    await flush()
    expect(creates()).toHaveLength(1)
  })

  it('a failed create does not latch the "+" shut', async () => {
    vi.mocked(requestGatewayForAgent).mockRejectedValueOnce(new Error('gateway down'))
    const plus = mountPlus()

    plus()
    await flush()
    vi.mocked(requestGatewayForAgent).mockResolvedValue({ session_id: 'rt', stored_session_id: 'draft', info: {} })
    plus()
    await flush()

    expect(creates()).toHaveLength(2)
    expect(creates()[1][3]?.request_id).toBe(creates()[0][3]?.request_id)
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['draft'])
  })

  it('opens under a newly selected default instead of reusing a blank draft of the old owner', async () => {
    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      session_id: 'rt-old',
      stored_session_id: 'old-draft',
      info: {}
    })
    const plus = mountPlus()

    plus()
    await flush()
    expect(creates()[0].slice(0, 2)).toEqual([OLD.connectionId, OLD.profile])

    await act(() => setDefaultProfile(NEW))
    vi.mocked(requestGatewayForAgent).mockResolvedValueOnce({
      session_id: 'rt-new',
      stored_session_id: 'new-draft',
      info: {}
    })
    plus()
    await flush()

    expect(creates()).toHaveLength(2)
    expect(creates()[1].slice(0, 2)).toEqual([NEW.connectionId, NEW.profile])
    // The old owner's draft is left intact, not re-homed.
    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['old-draft', 'new-draft'])

    // Same owner as the default again: the blank draft is fronted, not duplicated.
    plus()
    await flush()
    expect(creates()).toHaveLength(2)
  })
})

describe('an agent card "+" that stacks a tab', () => {
  it('opens one tab for clicks made while session.create is pending, and shows it working', async () => {
    const releases = holdCreates()
    const target = { profile: NEW.profile, route: NEW }
    const plus = mountAgentPlus(target)

    plus()
    await flush()
    plus()
    await flush()

    expect(creates()).toHaveLength(1)
    expect($pendingNewSessionTabs.get().has(newSessionTabKey(target))).toBe(true)

    await act(async () => releases.forEach(release => release()))
    await flush()

    expect(states.$sessionTiles.get().map(tile => tile.storedSessionId)).toEqual(['draft-1'])
    expect($pendingNewSessionTabs.get().size).toBe(0)
  })

  it('does not hold back a different agent, and a failed create does not latch the "+" shut', async () => {
    vi.mocked(requestGatewayForAgent).mockRejectedValueOnce(new Error('gateway down'))
    const plus = mountAgentPlus({ profile: NEW.profile, route: NEW })

    plus()
    await flush()
    vi.mocked(requestGatewayForAgent).mockImplementation(async (_c, profile) => ({
      session_id: `rt-${profile}`,
      stored_session_id: `draft-${profile}`,
      info: {}
    }))
    plus()
    mountAgentPlus({ profile: OLD.profile, route: OLD })()
    await flush()

    expect(creates().map(call => call[1])).toEqual([NEW.profile, NEW.profile, OLD.profile])
  })

  it('never latches a project "+": each click carries its own armed project claim', async () => {
    holdCreates()
    const openNewSessionTile = mountPlusActions()
    const project = { claimPendingProject: true, profile: NEW.profile, route: NEW }

    openNewSessionTabFor(openNewSessionTile, project)
    await flush()
    openNewSessionTabFor(openNewSessionTile, project)
    await flush()

    expect(creates()).toHaveLength(2)
    expect($pendingNewSessionTabs.get().size).toBe(0)
  })
})
