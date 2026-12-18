// @vitest-environment jsdom
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { setApiRequestConnection, setApiRequestProfile } from '@/api/client'
import type * as SessionsApi from '@/api/sessions'
import { createClientSessionState } from '@/lib/chat-runtime'
import type { SessionInfo } from '@/types/hermes'

import { $pinnedSessionIds } from './layout'
import { $notifications } from './notifications'
import { $selectedStoredSessionId, $sessions, setSessions } from './session'
import { isOptimisticallySettled } from './session-removal'
import { clearAllSessionStates, publishSessionState } from './session-states'

const listSettledSessionsMock = vi.fn()
const setSessionSettledMock = vi.fn()
const setSessionSettleAfterRunMock = vi.fn()
const requestGatewayForAgentMock = vi.fn()

vi.mock('@/api/sessions', async importOriginal => ({
  ...(await importOriginal<typeof SessionsApi>()),
  listSettledSessions: (...args: unknown[]) => listSettledSessionsMock(...args),
  setSessionSettleAfterRun: (...args: unknown[]) => setSessionSettleAfterRunMock(...args),
  setSessionSettled: (...args: unknown[]) => setSessionSettledMock(...args)
}))

vi.mock('./gateway', () => ({
  requestGatewayForAgent: (...args: unknown[]) => requestGatewayForAgentMock(...args)
}))

import {
  $projectSettledCounts,
  $projectSettledSlices,
  $settledCountsByOwner,
  $settledSessions,
  $settledSliceState,
  _resetSidebarSettledForTests,
  cancelSettleWhenDone,
  loadProjectSettledSessions,
  loadSettledSessions,
  ownerSettledKey,
  pickNextActiveSibling,
  projectSettledKey,
  recordProjectSettledCount,
  recordSettledCountsFromList,
  registerSettleAdvanceHandlers,
  settleReadProjectSessions,
  settleSession,
  undoLastSettle,
  unsettleSession
} from './sidebar-settled'

function makeSession(overrides: Partial<SessionInfo> & { id: string }): SessionInfo {
  return {
    archived: false,
    ended_at: null,
    input_tokens: 0,
    is_active: false,
    last_active: 1000,
    message_count: 3,
    model: 'claude',
    output_tokens: 0,
    pinned: false,
    preview: 'Preview',
    profile: 'default',
    source: 'desktop',
    started_at: 1000,
    title: overrides.id,
    tool_call_count: 0,
    unread: false,
    ...overrides
  }
}

describe('sidebar-settled store (U7)', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    _resetSidebarSettledForTests()
    setApiRequestConnection(null)
    setApiRequestProfile('default')
    $sessions.set([])
    $pinnedSessionIds.set([])
    $selectedStoredSessionId.set(null)
    clearAllSessionStates()
    $notifications.set([])
  })

  it('tracks piggybacked owner and per-project settled counts with zero extra fetches', () => {
    recordSettledCountsFromList({
      connectionId: 'local',
      settledCountsByProfile: { default: 4, work: 7 }
    })
    recordProjectSettledCount({ connectionId: 'local', profile: 'default' }, 'proj-a', 3)

    expect($settledCountsByOwner.get()[ownerSettledKey('local', 'default')]).toBe(4)
    expect($settledCountsByOwner.get()[ownerSettledKey('local', 'work')]).toBe(7)
    expect($projectSettledCounts.get()[projectSettledKey('local', 'default', 'proj-a')]).toBe(3)
    expect(listSettledSessionsMock).not.toHaveBeenCalled()
    expect(requestGatewayForAgentMock).not.toHaveBeenCalled()
  })

  it('lazily pages global settled sessions with keyset cursor and filters non-settled rows from older backends', async () => {
    listSettledSessionsMock
      .mockResolvedValueOnce({
        next_cursor: '2000:s-2',
        sessions: [
          makeSession({ id: 's-1', settled: true, settled_at: 3000 }),
          makeSession({ id: 's-active-leak', settled: false, settled_at: null }),
          makeSession({ id: 's-2', settled: true, settled_at: 2000 })
        ],
        total: 3
      })
      .mockResolvedValueOnce({
        next_cursor: null,
        sessions: [makeSession({ id: 's-3', settled: true, settled_at: 1000 })],
        total: 3
      })

    await loadSettledSessions({ reset: true })

    expect($settledSessions.get().map(r => r.id)).toEqual(['s-1', 's-2'])
    expect($settledSliceState.get().hasMore).toBe(true)
    expect($settledSliceState.get().nextCursor).toBe('2000:s-2')

    await loadSettledSessions()

    expect(listSettledSessionsMock).toHaveBeenNthCalledWith(2, {
      cursor: '2000:s-2',
      limit: 25,
      profile: 'all'
    })
    expect($settledSessions.get().map(r => r.id)).toEqual(['s-1', 's-2', 's-3'])
    expect($settledSliceState.get().hasMore).toBe(false)
  })

  it('lazily pages per-project settled sessions via projects.project_sessions', async () => {
    requestGatewayForAgentMock.mockResolvedValueOnce({
      has_more: true,
      next_cursor: '500:p-1',
      project: {
        id: 'proj-1',
        label: 'Proj',
        lastActive: 500,
        path: '/repo/proj',
        previewSessions: [
          makeSession({ id: 'p-1', settled: true, settled_at: 500 }),
          makeSession({ id: 'p-active-ignored', settled: false })
        ],
        repos: [],
        sessionCount: 0,
        settledCount: 5
      }
    })

    await loadProjectSettledSessions({ connectionId: 'local', profile: 'default' }, 'proj-1')

    expect(requestGatewayForAgentMock).toHaveBeenCalledWith(
      'local',
      'default',
      'projects.project_sessions',
      expect.objectContaining({
        limit: 25,
        profile: 'default',
        project_id: 'proj-1',
        settled: 'only'
      }),
      expect.any(Number)
    )

    const key = projectSettledKey('local', 'default', 'proj-1')
    expect($projectSettledSlices.get()[key]?.sessions.map(r => r.id)).toEqual(['p-1'])
    expect($projectSettledSlices.get()[key]?.hasMore).toBe(true)
    expect($projectSettledCounts.get()[key]).toBe(5)
  })

  it('picks next active sibling, falls back to previous sibling, or null when last', () => {
    const a = makeSession({ id: 'a' })
    const b = makeSession({ id: 'b' })
    const c = makeSession({ id: 'c' })

    expect(pickNextActiveSibling(a, [a, b, c])?.id).toBe('b')
    expect(pickNextActiveSibling(c, [a, b, c])?.id).toBe('b')
    expect(pickNextActiveSibling(a, [a])).toBeNull()
  })

  it('settles idle open chat, advances to next sibling, unpins, and restores full state on Undo / Mod+Z', async () => {
    const first = makeSession({ id: 's-1', pinned: true, unread: true })
    const second = makeSession({ id: 's-2', pinned: false, unread: false })
    setSessions([first, second])
    $pinnedSessionIds.set(['s-1'])
    $selectedStoredSessionId.set('s-1')

    const openSession = vi.fn()
    const startFreshDraft = vi.fn()
    const dispose = registerSettleAdvanceHandlers({ openSession, startFreshDraft })

    setSessionSettledMock
      .mockResolvedValueOnce({
        ok: true,
        previous_last_read_at: null,
        previous_pinned: true,
        settled: true,
        settled_at: 9999
      })
      .mockResolvedValueOnce({ ok: true, settled: false })

    try {
      const result = await settleSession(first, { advanceIfOpen: true })

      expect(result.ok).toBe(true)
      expect($sessions.get().map(r => r.id)).toEqual(['s-2'])
      expect($pinnedSessionIds.get()).toEqual([])
      expect(openSession).toHaveBeenCalledWith('s-2', second)
      expect(startFreshDraft).not.toHaveBeenCalled()
      expect(isOptimisticallySettled(first)).toBe(true)

      // Mod+Z invokes the last settle Undo, restoring pin, unread, active list, and selection
      const undone = await undoLastSettle()
      expect(undone).toBe(true)
      expect(isOptimisticallySettled(first)).toBe(false)
      expect(setSessionSettledMock).toHaveBeenLastCalledWith('s-1', false, expect.anything(), {
        restorePinned: true,
        restoreUnread: true
      })
      expect($sessions.get().some(r => r.id === 's-1')).toBe(true)
      expect($pinnedSessionIds.get()).toContain('s-1')
      expect(openSession).toHaveBeenLastCalledWith('s-1', expect.objectContaining({ id: 's-1', settled: false }))
    } finally {
      dispose()
    }
  })

  it('starts a fresh draft when settling the last open chat', async () => {
    const only = makeSession({ id: 'only-1' })
    setSessions([only])
    $selectedStoredSessionId.set('only-1')

    const openSession = vi.fn()
    const startFreshDraft = vi.fn()
    const dispose = registerSettleAdvanceHandlers({ openSession, startFreshDraft })
    setSessionSettledMock.mockResolvedValueOnce({ ok: true, settled: true, settled_at: 555 })

    try {
      const result = await settleSession(only, { advanceIfOpen: true })

      expect(result.ok).toBe(true)
      expect(openSession).not.toHaveBeenCalled()
      expect(startFreshDraft).toHaveBeenCalledTimes(1)
    } finally {
      dispose()
    }
  })

  it('blocks settling while a pending human ask is open', async () => {
    const asking = makeSession({ id: 'ask-1' })
    setSessions([asking])
    publishSessionState('rt-ask', { ...createClientSessionState('ask-1'), needsInput: true })

    const result = await settleSession(asking)

    expect(result).toEqual({ ok: false, reason: 'pending_human_input' })
    expect(setSessionSettledMock).not.toHaveBeenCalled()
    expect($sessions.get().map(r => r.id)).toEqual(['ask-1'])
  })

  it('arms settle-when-done for running chats and cancels cleanly', async () => {
    const running = makeSession({ id: 'run-1', is_active: true })
    setSessions([running])
    publishSessionState('rt-run', { ...createClientSessionState('run-1'), busy: true })
    setSessionSettledMock.mockResolvedValueOnce({ ok: true, settle_after_run: true, settled: false })
    setSessionSettleAfterRunMock.mockResolvedValueOnce({ ok: true, settle_after_run: false, settled: false })

    const armed = await settleSession(running)
    expect(armed).toEqual({ armed: true, ok: true })
    expect(setSessionSettledMock).toHaveBeenCalledWith('run-1', true, expect.anything(), {
      cascadeChildren: undefined,
      whenDone: true
    })
    expect($sessions.get()[0]?.settle_after_run).toBe(true)

    const canceled = await cancelSettleWhenDone($sessions.get()[0])
    expect(canceled).toBe(true)
    expect(setSessionSettleAfterRunMock).toHaveBeenLastCalledWith('run-1', false, expect.anything())
    expect($sessions.get()[0]?.settle_after_run).toBe(false)
  })

  it('cascades cross-profile pending children and rolls back on failure', async () => {
    const parent = makeSession({ id: 'parent-1', profile: 'default' })
    setSessions([parent])
    setSessionSettledMock
      .mockResolvedValueOnce({
        cascaded_targets: ['child-same'],
        ok: true,
        pending_cross_profile_children: [{ profile: 'coder', session_id: 'child-x' }],
        settled: true,
        settled_at: 777
      })
      .mockResolvedValueOnce({ ok: true, settled: true, settled_at: 778 })

    const settled = await settleSession(parent, { cascadeChildren: true })

    expect(settled.ok).toBe(true)
    expect(settled.cascadedTargets).toEqual(['child-same'])
    expect(settled.crossProfileTargets).toEqual([{ profile: 'coder', session_id: 'child-x' }])
    expect(setSessionSettledMock).toHaveBeenCalledTimes(2)
    expect(setSessionSettledMock).toHaveBeenNthCalledWith(2, 'child-x', true, { profile: 'coder' })

    // Error rollback restores active row and clears optimistic settled fence
    const flaky = makeSession({ id: 'flaky-1' })
    setSessions([flaky])
    setSessionSettledMock.mockRejectedValueOnce(new Error('network down'))

    const failed = await settleSession(flaky)
    expect(failed).toEqual({ ok: false, reason: 'error' })
    expect($sessions.get().map(r => r.id)).toEqual(['flaky-1'])
    expect(isOptimisticallySettled(flaky)).toBe(false)
  })

  it('settles only read, idle, unpinned project chats in settleReadProjectSessions and supports unsettleSession', async () => {
    const eligible = makeSession({ id: 'ok-1', pinned: false, unread: false })
    const unread = makeSession({ id: 'unread-1', pinned: false, unread: true })
    const pinned = makeSession({ id: 'pin-1', pinned: true, unread: false })
    const running = makeSession({ id: 'run-1', pinned: false, unread: false })
    setSessions([eligible, unread, pinned, running])
    $pinnedSessionIds.set(['pin-1'])
    publishSessionState('rt-run-batch', { ...createClientSessionState('run-1'), busy: true })
    setSessionSettledMock.mockResolvedValue({ ok: true, settled: true, settled_at: 1234 })

    const batch = await settleReadProjectSessions(
      { connectionId: null, profile: 'default' },
      'proj-1',
      [eligible, unread, pinned, running],
      new Set(['pin-1'])
    )

    expect(batch).toEqual({ settledCount: 1, skippedCount: 3 })
    expect(setSessionSettledMock).toHaveBeenCalledTimes(1)
    expect(setSessionSettledMock).toHaveBeenCalledWith('ok-1', true, expect.anything())

    setSessionSettledMock.mockResolvedValueOnce({ ok: true, settled: false })
    const restored = await unsettleSession({ ...eligible, settled: true, settled_at: 1234 }, { projectId: 'proj-1' })
    expect(restored).toBe(true)
    expect($sessions.get().some(r => r.id === 'ok-1')).toBe(true)
  })
})
