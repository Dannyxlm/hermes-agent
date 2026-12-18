import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { SessionInfo } from '@/hermes'
import { resetLiveSync } from '@/store/live-sync'
import { $sessions, setSessions } from '@/store/session'
import { $settledSessions, $settledSliceState, _resetSidebarSettledForTests } from '@/store/sidebar-settled'

const getSessionMock = vi.fn()

vi.mock('@/api/sessions', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  getSessionsBatch: vi.fn(async () => null)
}))

vi.mock('@/hermes', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()

  return {
    ...actual,
    getSession: (...args: unknown[]) => getSessionMock(...args)
  }
})

import { applySessionsChangeDelta } from './session-delta-patch'

function makeSession(overrides: Partial<SessionInfo> & { id: string }): SessionInfo {
  return {
    archived: false,
    ended_at: null,
    input_tokens: 0,
    is_active: true,
    last_active: 1000,
    message_count: 2,
    model: 'claude',
    output_tokens: 0,
    pinned: false,
    preview: 'Initial preview',
    profile: 'default',
    source: 'desktop',
    started_at: 1000,
    title: 'Initial title',
    tool_call_count: 0,
    ...overrides
  }
}

function applyLocalSessionChange(sessionId: string) {
  return applySessionsChangeDelta(
    [
      {
        connectionId: null,
        deletedIds: new Set(),
        fullRefresh: false,
        profile: 'default',
        sessionIds: new Set([sessionId]),
        treeChanged: false
      }
    ],
    'local'
  )
}

describe('applySessionsChangeDelta — settled cross-device sync', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    resetLiveSync()
    setSessions([])
    _resetSidebarSettledForTests()
  })

  it('evicts cross-device settled chats from active lists and reconciles $settledSessions', async () => {
    $settledSliceState.set({
      error: null,
      hasMore: false,
      loaded: true,
      loading: false,
      nextCursor: null,
      sessions: []
    })
    const keep = makeSession({ id: 's-active', last_active: 3000, title: 'Still active' })
    const done = makeSession({ id: 's-done', last_active: 2000, title: 'Settled elsewhere' })
    setSessions([keep, done])

    getSessionMock.mockResolvedValueOnce(
      makeSession({
        id: 's-done',
        last_active: 2000,
        settled: true,
        settled_at: 4000,
        title: 'Settled elsewhere'
      })
    )

    const settleResult = await applyLocalSessionChange('s-done')

    expect(settleResult).toEqual({
      fallbackToFullRefresh: false,
      needsProjectTreeRefresh: false,
      stalePortalProjects: [],
      touchedArchived: false,
      touchedSettled: true
    })
    expect($sessions.get().map(r => r.id)).toEqual(['s-active'])
    expect($settledSessions.get().map(r => r.id)).toEqual(['s-done'])

    getSessionMock.mockResolvedValueOnce(
      makeSession({
        id: 's-done',
        last_active: 5000,
        settled: false,
        settled_at: null,
        title: 'Reopened elsewhere'
      })
    )

    const unsettleResult = await applyLocalSessionChange('s-done')

    expect(unsettleResult.touchedSettled).toBe(true)
    expect($settledSessions.get()).toEqual([])
    expect($sessions.get().map(r => r.id)).toEqual(['s-done', 's-active'])
  })
})
