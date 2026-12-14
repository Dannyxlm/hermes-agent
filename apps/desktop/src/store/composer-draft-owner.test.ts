// @vitest-environment jsdom
import { afterEach, expect, it, vi } from 'vitest'

import { getSessionMessages } from '@/api/sessions'
import { deferred } from '@/test/deferred'
import { pageStorage } from '@/test/page-storage'

import { noteListedSubmissions } from './admitted-submissions'
import { clearSessionDraft, stashSessionDraft, takeSessionDraft } from './composer'
import { draftAddress, draftStorageKey } from './composer-draft-owner'
import { draftRetry, readDraftRetry, writeDraftRetry } from './composer-draft-retry'
import {
  adoptInterruptedSend, dropInterruptedSends, hasOutgoingSend, interruptedSendScopes, journalOutgoingSend, migrateInterruptedTileSends,
  restoreInterruptedSend
} from './composer-outbox'
import { reconcilePendingSubmissions } from './pending-submissions'

vi.mock('@/api/sessions', async importOriginal => ({
  ...await importOriginal<object>(),
  getSessionMessages: vi.fn()
}))

const owner = { connectionId: 'rig', profile: 'work' }
const other = { connectionId: 'other', profile: 'work' }
const retry = draftRetry('held', 'first draft', [])
const first = draftStorageKey('stored', owner)
const second = draftStorageKey('stored', other)
const handlers = () => ({ current: () => true, offer: vi.fn(() => true), landed: vi.fn(), withdraw: vi.fn() })

afterEach(() => {
  vi.unstubAllGlobals()
  vi.mocked(getSessionMessages).mockReset()
  clearSessionDraft('stored')
  clearSessionDraft(first)
  clearSessionDraft(second)
  localStorage.clear()
})

it('keys only on the effective profile, registry id, stored id and normalized Webapp base', () => {
  const route = { ...owner, profile: 'alias', targetProfile: ' work ', connectionAuthorityKey: 'excluded', grant: 'excluded' }
  expect(draftStorageKey('stored', route)).toBe(first)
  expect(first).not.toContain('excluded')
  expect(first).not.toBe(second)
  expect(first).not.toBe(draftStorageKey('stored', { ...owner, profile: 'another' }))
  expect(draftAddress(first)).toEqual({ sessionId: 'stored', owner })
  expect(draftStorageKey('stored', { ...owner, connectionId: 'https://invalid.example' })).not.toContain('example')
  vi.stubGlobal('hermesDesktop', undefined)
  vi.stubGlobal('__HERMES_AUTH_REQUIRED__', true)
  vi.stubGlobal('__HERMES_BASE_PATH__', 'team/alpha///')
  vi.stubGlobal('__HERMES_DASHBOARD_PROFILE__', 'work')
  const hosted = draftStorageKey('stored', route)
  expect(hosted).not.toBe(first)
  expect(draftStorageKey('stored')).toBe(draftStorageKey('stored', 'work'))
  vi.stubGlobal('__HERMES_BASE_PATH__', '/team/alpha')
  expect(hosted).toBe(draftStorageKey('stored', owner))
  expect(draftAddress(hosted)).toEqual({ sessionId: 'stored', owner })
  vi.stubGlobal('__HERMES_BASE_PATH__', '/team/beta')
  expect(draftAddress(hosted)).toBeNull()
  expect(draftStorageKey('stored', owner)).not.toBe(hosted)
  expect(draftAddress('__draft_owner__:not-json')).toBeNull()
})

it('leaves old untagged data intact and never hands it to another connection', async () => {
  expect(draftStorageKey('stored', 'default')).toBe('stored')
  stashSessionDraft('stored', 'previous draft', [])
  writeDraftRetry('stored', retry)
  journalOutgoingSend('stored', retry).defer()
  const actions = handlers()
  await restoreInterruptedSend(first, actions)
  expect(actions.offer).not.toHaveBeenCalled()
  expect(getSessionMessages).not.toHaveBeenCalled()
  expect(takeSessionDraft(first).text).toBe('')
  expect(readDraftRetry(first)).toBeUndefined()
  expect(takeSessionDraft('stored').text).toBe('previous draft')
  expect(readDraftRetry('stored')).toEqual(retry)
  expect(interruptedSendScopes()).toEqual(['stored'])
})

it('never probes, adopts or expires an outbox belonging to a different Webapp mount', async () => {
  vi.stubGlobal('hermesDesktop', undefined)
  vi.stubGlobal('__HERMES_AUTH_REQUIRED__', true)
  vi.stubGlobal('__HERMES_BASE_PATH__', '/one')
  const key = draftStorageKey('stored', owner)
  journalOutgoingSend(key, retry).defer()
  vi.stubGlobal('__HERMES_BASE_PATH__', '/two')
  const actions = handlers()
  await restoreInterruptedSend(key, actions)
  await restoreInterruptedSend(draftStorageKey('stored', owner), actions)
  expect(interruptedSendScopes()).toEqual([])
  expect(actions.offer).not.toHaveBeenCalled()
  expect(getSessionMessages).not.toHaveBeenCalled()
  vi.stubGlobal('__HERMES_BASE_PATH__', '/one')
  expect(interruptedSendScopes()).toEqual([key])
})

it('ignores a same-id admission on another owner and honors the exact owner listing without a transcript read', async () => {
  journalOutgoingSend(first, retry).defer()
  reconcilePendingSubmissions('stored', [{ input_id: retry.id }], undefined, undefined, other)
  reconcilePendingSubmissions('stored', [], undefined, undefined, owner)
  vi.mocked(getSessionMessages).mockResolvedValue({ session_id: 'stored', messages: [] })
  const actions = handlers()
  await restoreInterruptedSend(first, actions)
  expect(getSessionMessages).toHaveBeenCalledExactlyOnceWith('stored', owner, expect.any(Object), { passive: true })
  expect(actions.offer).toHaveBeenCalledExactlyOnceWith(retry)
  reconcilePendingSubmissions('stored', [{ input_id: retry.id }], undefined, undefined, other)
  expect(actions.withdraw).not.toHaveBeenCalled()
  reconcilePendingSubmissions('stored', [{ input_id: retry.id }], undefined, undefined, owner)
  expect(actions.withdraw).toHaveBeenCalledExactlyOnceWith(retry)
  journalOutgoingSend(first, retry).defer()
  await restoreInterruptedSend(first, actions)
  expect(actions.offer).toHaveBeenCalledOnce()
  expect(getSessionMessages).toHaveBeenCalledOnce()
  expect(hasOutgoingSend(first)).toBe(false)
})

it('does not continue paging or consume a journal when ownership changes during the transcript probe', async () => {
  journalOutgoingSend(first, retry).defer()
  noteListedSubmissions(first, [])
  const gate = deferred<Awaited<ReturnType<typeof getSessionMessages>>>()
  vi.mocked(getSessionMessages).mockReturnValue(gate.promise)
  let mounted = true
  const actions = { ...handlers(), current: () => mounted }
  const restoring = restoreInterruptedSend(first, actions)
  await Promise.resolve()
  expect(getSessionMessages).toHaveBeenCalledOnce()
  mounted = false
  gate.resolve({
    session_id: 'stored', messages: Array(200).fill({ role: 'user' }),
    pagination: { limit: 200, offset: 0, returned: 200 }
  })
  await restoring
  expect(getSessionMessages).toHaveBeenCalledOnce()
  expect(actions.offer).not.toHaveBeenCalled()
  expect(hasOutgoingSend(first)).toBe(true)
})

it.each(['live', 'restore', 'adopt'])('respects the tile owner lock and waits for handoff before recovery: %s', async mode => {
  const draft = '__new__:tile:source'
  const live = journalOutgoingSend(draft, retry)
  migrateInterruptedTileSends(draft, first)
  expect(hasOutgoingSend(first)).toBe(false)
  live.defer()
  const gate = deferred<void>()
  vi.stubGlobal('navigator', { locks: {
    request: async (_key: string, _options: unknown, callback: (lock: object | null) => unknown) => {
      await gate.promise
      return callback(mode === 'live' ? null : {})
    }
  } })
  const actions = { ...handlers(), adopt: vi.fn(() => true) }
  noteListedSubmissions(first, [])
  vi.mocked(getSessionMessages).mockResolvedValue({ session_id: 'stored', messages: [] })
  migrateInterruptedTileSends(draft, first)
  const restoring = mode === 'adopt'
    ? adoptInterruptedSend(first, retry.text, 0, actions)
    : restoreInterruptedSend(first, actions)
  expect(getSessionMessages).not.toHaveBeenCalled()
  gate.resolve()
  await restoring
  expect(actions.offer).toHaveBeenCalledTimes(mode === 'restore' ? 1 : 0)
  expect(actions.adopt).toHaveBeenCalledTimes(mode === 'adopt' ? 1 : 0)
  expect(hasOutgoingSend(draft)).toBe(mode === 'live')
})

function restrictJournal(mode: 'single' | 'full' | 'blocked' | 'read-only') {
  const source = localStorage.key(0)
  const storage = pageStorage()
  const set = storage.setItem
  return vi.spyOn(storage, 'setItem').mockImplementation(function (this: Storage, key, value) {
    if (mode === 'blocked') {
      throw new DOMException('blocked', 'SecurityError')
    }
    if (mode === 'read-only' || (key !== source && (mode === 'full' || this.getItem(source!) !== null))) {
      throw new DOMException('full', 'QuotaExceededError')
    }
    set.call(this, key, value)
  })
}

it('retains the source journal when the destination cannot be written', () => {
  const draft = '__new__:tile:source'
  journalOutgoingSend(draft, retry).defer()
  const blocked = restrictJournal('full')
  try {
    migrateInterruptedTileSends(draft, first)
    expect(interruptedSendScopes()).toEqual([draft])
  } finally {
    blocked.mockRestore()
  }
})

it.each(['single', 'full', 'blocked', 'read-only'] as const)('keeps the live identity with %s storage', async mode => {
  const draft = '__new__:tile:source'
  const live = journalOutgoingSend(draft, retry)
  const restricted = restrictJournal(mode)
  try {
    live.move(first)
    expect(hasOutgoingSend(first)).toBe(true)
    expect(interruptedSendScopes()).toEqual([])
    expect(localStorage.length).toBe(1)
    const entry = JSON.parse(localStorage.getItem(localStorage.key(0)!)!)
    expect(entry.scope).toBe(mode === 'single' ? first : draft)
    expect(entry.retry).toEqual(retry)
  } finally {
    restricted.mockRestore()
  }
  live.defer()
  expect(interruptedSendScopes()).toEqual([first])
  const actions = handlers()
  noteListedSubmissions(first, [])
  vi.mocked(getSessionMessages).mockResolvedValue({ session_id: 'stored', messages: [] })
  await restoreInterruptedSend(first, actions)
  expect(actions.offer).toHaveBeenCalledWith(retry)
})

it('retires a live send despite a failed move and never recreates it after a late defer', () => {
  const draft = '__new__:tile:source'
  const live = journalOutgoingSend(draft, retry)
  const restricted = restrictJournal('full')
  try {
    live.move(first)
    live.retire()
  } finally {
    restricted.mockRestore()
  }
  live.defer()
  expect(hasOutgoingSend(draft, first)).toBe(false)
})

it.each(['before', 'after'] as const)('recovers a refused send when storage is blocked and create succeeds %s refusal', async when => {
  const tile = '__new__:tile:no-storage'
  const unavailable = restrictJournal('blocked')
  const actions = handlers()
  noteListedSubmissions(first, [])
  vi.mocked(getSessionMessages).mockResolvedValue({ session_id: 'stored', messages: [] })
  try {
    const pending = journalOutgoingSend(tile, retry)
    if (when === 'before') { pending.move(first) }
    pending.defer()
    if (when === 'after') { migrateInterruptedTileSends(tile, first) }
    expect(hasOutgoingSend(tile)).toBe(false)
    expect(interruptedSendScopes()).toEqual([first])
    await restoreInterruptedSend(second, actions)
    expect(actions.offer).not.toHaveBeenCalled()
    await restoreInterruptedSend(first, actions)
    await restoreInterruptedSend(first, actions)
    expect(actions.offer).toHaveBeenCalledExactlyOnceWith(retry)
    expect(interruptedSendScopes()).toEqual([])
  } finally {
    unavailable.mockRestore()
    dropInterruptedSends(first)
    dropInterruptedSends(tile)
  }
})

it.each(['owner', 'other window', 'discard'])('releases a deferred attachment without offering it after %s took it', async reason => {
  const file = { kind: 'image' as const, id: 'chip', label: 'private', previewUrl: 'blob:deferred' }
  const entry = draftRetry('chip-intent', '', [file])
  const revokeObjectURL = vi.fn()
  vi.stubGlobal('URL', { ...URL, revokeObjectURL })
  const tile = '__new__:tile:deferred'
  journalOutgoingSend(tile, entry).defer([file])
  migrateInterruptedTileSends(tile, first)
  expect(hasOutgoingSend(first)).toBe(true)
  expect(revokeObjectURL).not.toHaveBeenCalled()
  if (reason === 'other window') { localStorage.clear() }
  if (reason === 'discard') { dropInterruptedSends(first) }
  if (reason === 'owner') { noteListedSubmissions(first, [entry.id]) }
  const actions = handlers()
  await restoreInterruptedSend(first, actions)
  expect(hasOutgoingSend(first)).toBe(false)
  expect(actions.offer).not.toHaveBeenCalled()
  expect(revokeObjectURL).toHaveBeenCalledExactlyOnceWith(file.previewUrl)
})
