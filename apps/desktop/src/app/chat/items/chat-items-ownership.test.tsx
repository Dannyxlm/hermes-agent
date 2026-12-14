import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { $artifactRegistry, upsertArtifact } from '@/store/artifacts'
import { $primaryGatewayRoute } from '@/store/gateway-primary-route'
import { _resetItemIndexForTests, ensureChatIndexed } from '@/store/item-index'
import {
  $sessions,
  _resetSessionOwnerHintsForTests,
  getSessionOwnerHints,
  knownSessionOwner,
  setSessionOwnerHint,
  setSessions
} from '@/store/session'
import { $sessionTiles, type SessionTile } from '@/store/session-states'
import type { SessionInfo } from '@/types/hermes'

import { useChatOwner } from '../use-chat-owner'

import { useChatItems } from './use-chat-items'

const getSessionMessages = vi.hoisted(() => vi.fn())
vi.mock('@/hermes', async () => ({ ...(await vi.importActual('@/hermes')), getSessionMessages }))

const chat = (overrides: Partial<SessionInfo> = {}): SessionInfo =>
  ({ id: 'shared', profile: 'default', started_at: 1, last_active: 50, message_count: 1, ...overrides }) as SessionInfo

function tile(connectionId: string, targetProfile?: string) {
  $sessionTiles.set([
    { storedSessionId: 'shared', ownerRoute: { connectionId, profile: 'default', targetProfile } } as SessionTile
  ])
}

function panel() {
  return renderHook(() => useChatItems('shared', useChatOwner('shared')))
}

async function settle() {
  await act(async () => {
    await new Promise(resolve => setTimeout(resolve, 0))
  })
}

const primary = $primaryGatewayRoute.get()

beforeEach(() => {
  getSessionMessages.mockImplementation(async (id: string, owner: { connectionId?: string }) => ({
    session_id: id,
    messages: [{ role: 'assistant', timestamp: 10, content: 'MEDIA:/out/' + (owner.connectionId ?? 'ambient') + '.md' }]
  }))
})

afterEach(() => {
  cleanup()
  $sessionTiles.set([])
  $primaryGatewayRoute.set(primary)
  $artifactRegistry.set({})
  setSessions([])
  _resetSessionOwnerHintsForTests()
  _resetItemIndexForTests()
  window.localStorage.clear()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

it('defers automatic scans in a hidden window and catches up the newest row once', async () => {
  const visibility = vi.spyOn(window.document, 'visibilityState', 'get').mockReturnValue('hidden')

  setSessions([chat()])
  const view = panel()
  await settle()

  for (let tick = 1; tick <= 19; tick++) {
    act(() => setSessions([chat({ last_active: 50 + tick })]))
    await settle()
  }

  expect(getSessionMessages).not.toHaveBeenCalled()
  visibility.mockReturnValue('visible')
  await act(async () => {
    window.document.dispatchEvent(new Event('visibilitychange'))
  })
  await waitFor(() => expect(view.result.current.chat?.lastActive).toBe(69000))
  expect(getSessionMessages).toHaveBeenCalledTimes(1)
})

it('does not replay a stale request when an invisible pane unmounts, and keeps explicit reads available', async () => {
  const visibility = vi.spyOn(window.document, 'visibilityState', 'get').mockReturnValue('hidden')

  setSessions([chat()])
  const view = panel()
  await settle()
  view.unmount()
  await ensureChatIndexed(chat({ id: 'library' }))
  visibility.mockReturnValue('visible')
  await act(async () => {
    window.document.dispatchEvent(new Event('visibilitychange'))
  })
  await settle()
  expect(getSessionMessages.mock.calls.map(([id]) => id)).toEqual(['library'])
})

it('selects a matching host before looking up a cached item with an identical id and profile', async () => {
  const left = chat({ connection_id: 'left' })
  const right = chat({ connection_id: 'right' })

  await ensureChatIndexed(left, 'right')
  getSessionMessages.mockClear()
  setSessions([left, right])
  tile('right')
  const { result } = panel()
  await settle()
  expect(getSessionMessages.mock.calls.map(([, owner]) => owner)).toEqual([
    { connectionId: 'right', profile: 'default' }
  ])
  expect(result.current.chat?.connectionId).toBe('right')
  expect(result.current.files[0]?.value).toContain('right.md')
})

it('does not index a twin on a different connection while waiting for its own row', async () => {
  setSessions([chat({ connection_id: 'left' })])
  tile('right')
  const { result } = panel()
  await settle()
  expect(getSessionMessages).not.toHaveBeenCalled()
  expect(result.current.chat).toBeUndefined()
  act(() => setSessions([chat({ connection_id: 'right' })]))
  await waitFor(() => expect(result.current.chat?.connectionId).toBe('right'))
  expect(getSessionMessages).toHaveBeenCalledTimes(1)
})

it('uses the compressed tip and the target profile behind a desktop alias', async () => {
  setSessions([chat({ id: 'tip', _lineage_ids: ['shared'], connection_id: 'right', profile: 'actual' })])
  tile('right', 'actual')
  const { result } = panel()
  await settle()
  expect(getSessionMessages).toHaveBeenCalledWith(
    'tip',
    { connectionId: 'right', profile: 'actual' },
    expect.anything()
  )
  expect(result.current.chat?.sessionId).toBe('tip')
  expect(result.current.chat?.profile).toBe('actual')
})

it('does not borrow unqualified items on conflicting owner hints', async () => {
  setSessions([chat()])
  setSessionOwnerHint('shared', { connectionId: 'one', profile: 'default' })
  setSessionOwnerHint('shared', { connectionId: 'two', profile: 'default' })
  upsertArtifact('shared', { kind: 'html', language: 'html', title: 'Unscoped' }, '<html>test</html>')
  const { result } = panel()
  await settle()
  expect(getSessionMessages).not.toHaveBeenCalled()
  expect(result.current.total).toBe(0)
})

it('reevaluates a previous index match when a competing hint appears without a list refresh', async () => {
  setSessions([chat()])
  setSessionOwnerHint('shared', { connectionId: 'local', profile: 'default' })
  const { result } = renderHook(() => {
    const owner = useChatOwner('shared')

    return { owner, items: useChatItems('shared', owner) }
  })

  await waitFor(() => expect(result.current.items.chat?.sessionId).toBe('shared'))
  act(() => setSessionOwnerHint('shared', { connectionId: 'other', profile: 'default' }))
  expect(getSessionOwnerHints('shared')).toHaveLength(2)
  expect(knownSessionOwner($sessions.get(), 'shared')).toBeUndefined()
  expect($sessionTiles.get().find(tile => tile.storedSessionId === 'shared')?.ownerRoute).toBeUndefined()
  expect(result.current.owner).toMatchObject({ needsQualifiedItems: true, row: undefined })
  expect(result.current.items.chat).toBeUndefined()
  expect(getSessionMessages).toHaveBeenCalledTimes(1)
})
