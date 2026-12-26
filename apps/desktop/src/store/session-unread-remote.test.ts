import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { setSessionOwnerResolver } from '@/api/client'
import { deferred } from '@/test/deferred'
import type { SessionInfo } from '@/types/hermes'

type Owner = null | string | { connectionId?: null | string; profile?: null | string }

const patch = vi.fn<(id: string, unread: boolean, profile?: Owner) => Promise<{ ok: boolean }>>(() =>
  Promise.resolve({ ok: true })
)

vi.mock('@/hermes', () => ({
  // The store only needs the REST mutation; keep the mock minimal.
  setApiRequestProfile: () => {},
  setSessionUnreadRemote: (id: string, unread: boolean, profile?: Owner) => patch(id, unread, profile)
}))

import { nextDeltaFenceTick } from '@/store/delta-refresh-watermarks'
import { $fleetRoster } from '@/store/fleet-roster'
import {
  $cronSessions,
  $messagingSessions,
  $sessions,
  _resetSessionOwnerHintsForTests,
  clearSelectedSessionUnread,
  setSelectedStoredSessionId,
  setSessionOwnerHint
} from '@/store/session'

import {
  $unreadWriteGuard,
  clearUnreadOnOpen,
  confirmUnreadWrites,
  markSessionUnread,
  sessionUnread,
  watchUnreadWriteGuard
} from './session-unread-remote'

const row = (id: string, extra: Partial<SessionInfo> = {}): SessionInfo =>
  ({ id, message_count: 1, source: 'cli', started_at: 0, title: id, ...extra }) as SessionInfo

let unwatch: () => void
beforeEach(() => {
  $sessions.set([])
  $unreadWriteGuard.set(new Map())
  patch.mockClear()
  unwatch = watchUnreadWriteGuard()
})

afterEach(() => {
  unwatch()
  setSelectedStoredSessionId(null)
  _resetSessionOwnerHintsForTests()
  $fleetRoster.set(null)
  setSessionOwnerResolver(null)
  $sessions.set([])
  $cronSessions.set([])
  $messagingSessions.set([])
  $unreadWriteGuard.set(new Map())
})

describe('markSessionUnread', () => {
  it('uses the serving profile for an explicitly clicked alias even before that chat was opened', async () => {
    const item = row('same', { connection_id: 'B', profile: 'alias' })
    $sessions.set([item])
    $fleetRoster.set({
      agents: [{
        connectionId: 'B', connectionKind: 'remote', connectionLabel: 'B',
        profile: 'alias', targetProfile: 'worker', handle: 'alias'
      }],
      sources: []
    })
    await markSessionUnread('same', true, item)
    expect(patch).toHaveBeenCalledWith('same', true, { connectionId: 'B', profile: 'worker' })
  })

  it('never redirects a legacy row to a foreign hint with the same id and profile', async () => {
    const legacy = row('same', { profile: 'work', unread: true })
    $sessions.set([legacy])
    const other = { connectionId: 'other', profile: 'work' }
    setSessionOwnerHint('same', other)
    setSessionOwnerResolver(() => other)
    setSelectedStoredSessionId('same')
    expect(patch).not.toHaveBeenCalled()
    await expect(markSessionUnread('same', false, legacy)).rejects.toThrow('owner changed')
    expect(patch).not.toHaveBeenCalled()
    expect(legacy.unread).toBe(true)
  })

  it('optimistically paints the row, then PATCHes with the owning profile', async () => {
    $sessions.set([row('a', { profile: 'work', unread: false })])

    await markSessionUnread('a', true)

    expect(patch).toHaveBeenCalledWith('a', true, 'work')
    expect($sessions.get().find(s => s.id === 'a')?.unread).toBe(true)
  })

  it('keeps the write guarded through unrelated slice updates until a new row confirms it', async () => {
    $sessions.set([row('a')])
    const stale = nextDeltaFenceTick()
    await markSessionUnread('a', true)
    $sessions.set($sessions.get().map(r => ({ ...r, pinned: true })))
    $messagingSessions.set([])
    $sessions.set([...$sessions.get(), row('b')])
    $sessions.set([row('a', { unread: false })])
    expect($unreadWriteGuard.get().get('a')?.value).toBe(true)
    confirmUnreadWrites([row('a', { unread: true })], stale)
    expect($unreadWriteGuard.get().has('a')).toBe(true)
    confirmUnreadWrites([row('a', { unread: true })], nextDeltaFenceTick())
    expect($unreadWriteGuard.get().has('a')).toBe(false)
  })

  it('restores the last saved state when two quick opposite changes both fail', async () => {
    $sessions.set([row('a', { unread: false })])
    patch.mockRejectedValueOnce(new Error('offline')).mockRejectedValueOnce(new Error('offline'))
    const first = markSessionUnread('a', true)
    const second = markSessionUnread('a', false)

    expect($sessions.get()[0].unread).toBe(false)
    expect((await Promise.allSettled([first, second])).map(r => r.status)).toEqual(['rejected', 'rejected'])
    expect($sessions.get()[0].unread).toBe(false)
  })

  it('no-ops for a runtime-only session with no persisted row', async () => {
    await markSessionUnread('ghost', true)

    expect(patch).not.toHaveBeenCalled()
  })

  it('rolls back the row and rethrows when the PATCH fails', async () => {
    $sessions.set([row('a', { unread: false })])
    patch.mockImplementationOnce(() => Promise.reject(new Error('offline')))

    await expect(markSessionUnread('a', true)).rejects.toThrow('offline')

    // The backend kept the old value, so the optimistic flip is undone and
    // the guard is released (nothing to fence a page about).
    expect($sessions.get().find(s => s.id === 'a')?.unread).toBe(false)
    expect($unreadWriteGuard.get().has('a')).toBe(false)
  })
})

describe('clearUnreadOnOpen', () => {
  it('no-ops for a session that is already read', async () => {
    $sessions.set([row('a', { unread: false })])

    await clearUnreadOnOpen('a')

    expect(patch).not.toHaveBeenCalled()
  })

  it('PATCHes read for an unread session, using its owning profile', async () => {
    $sessions.set([row('a', { profile: 'p2', unread: true })])

    await clearUnreadOnOpen('a')

    expect(patch).toHaveBeenCalledWith('a', false, 'p2')
    expect($sessions.get().find(s => s.id === 'a')?.unread).toBe(false)
  })

  it("routes the read to the gateway that listed the row, not the window's own", async () => {
    // A remote-only profile listed from another gateway: this window's backend
    // has no such profile and refuses the write.
    $sessions.set([row('a', { connection_id: 'machine-b', profile: 'agent-a', unread: true })])

    await clearUnreadOnOpen('a')

    expect(patch).toHaveBeenCalledWith('a', false, { connectionId: 'machine-b', profile: 'agent-a' })
  })

  it('swallows a failed PATCH (the next honest refresh heals the dot)', async () => {
    $sessions.set([row('a', { unread: true })])
    patch.mockImplementationOnce(() => Promise.reject(new Error('offline')))

    await expect(clearUnreadOnOpen('a')).resolves.toBeUndefined()
  })
})

describe('watchUnreadWriteGuard', () => {
  it('waits for a real owner-matched page after ack, including through activity copies and stale pages', async () => {
    const write = deferred<{ ok: boolean }>()
    patch.mockReturnValueOnce(write.promise)
    const original = row('shared', { connection_id: 'A', profile: 'work', unread: true })
    const twin = { ...original, connection_id: 'B' }
    $sessions.set([original, twin])
    const opening = clearUnreadOnOpen('shared', { connectionId: 'A', profile: 'work' })
    const optimistic = $sessions.get()[0]!
    expect(optimistic.unread).toBe(false)
    expect($sessions.get()[1]).toBe(twin)
    expect($unreadWriteGuard.get().size).toBe(1)
    $sessions.set([{ ...original, unread: false }, twin])
    expect($unreadWriteGuard.get().size).toBe(1)
    $sessions.set([original, twin])
    expect(sessionUnread(original)).toBe(false)
    expect(sessionUnread(twin)).toBe(true)
    write.resolve({ ok: true })
    await opening
    $sessions.set([{ ...optimistic, title: 'renamed' }, { ...twin, unread: false }])
    expect($unreadWriteGuard.get().size).toBe(1)
    $sessions.set([original, twin])
    expect(sessionUnread(original)).toBe(false)
    $sessions.set([{ ...original, unread: false }, twin])
    expect($unreadWriteGuard.get().size).toBe(0)
  })

  it('refuses an ambiguous id and marks only the clicked gateway, profile and slices once per selection', async () => {
    const a = row('shared', { connection_id: 'A', profile: 'desk', unread: true })
    const b = { ...a, connection_id: 'B' }
    const c = { ...b, profile: 'other' }
    const owner = { connectionId: 'B', profile: 'desk', targetProfile: 'worker' }
    $sessions.set([a, b, c])
    $messagingSessions.set([b])
    $cronSessions.set([a])
    const untouched = $cronSessions.get()
    setSelectedStoredSessionId('shared')
    await markSessionUnread('shared', false)
    expect(patch).not.toHaveBeenCalled()

    patch.mockResolvedValueOnce({ ok: false })
    clearSelectedSessionUnread('shared', owner)
    expect(patch).toHaveBeenCalledWith('shared', false, { connectionId: 'B', profile: 'worker' })
    expect($sessions.get().map(item => item.unread)).toEqual([true, false, true])
    expect($messagingSessions.get()[0]?.unread).toBe(false)
    expect($cronSessions.get()).toBe(untouched)
    await Promise.resolve()
    expect($sessions.get()[1]?.unread).toBe(true)
    expect($messagingSessions.get()[0]?.unread).toBe(true)
    expect($unreadWriteGuard.get().size).toBe(0)

    setSelectedStoredSessionId('shared')
    clearSelectedSessionUnread('shared', owner)
    expect(patch).toHaveBeenCalledOnce()
    clearSelectedSessionUnread('shared', { connectionId: 'A', profile: 'desk' })
    expect(patch).toHaveBeenLastCalledWith('shared', false, { connectionId: 'A', profile: 'desk' })
    setSelectedStoredSessionId(null)
    setSelectedStoredSessionId('shared', { deferRemoteRead: true })
    clearSelectedSessionUnread('shared', owner)
    expect(patch).toHaveBeenCalledTimes(3)
  })

  it('retains an explicit toggle and its guard when an older auto-read fails or a resume retries', async () => {
    const read = deferred<{ ok: boolean }>()
    patch.mockReturnValueOnce(read.promise)
    const owner = { connectionId: 'B', profile: 'desk', targetProfile: 'worker' }
    const a = row('same', { connection_id: 'A', profile: 'desk', unread: false })
    const b = { ...a, connection_id: 'B', unread: true }
    $sessions.set([a, b])
    setSessionOwnerHint('same', owner)
    setSelectedStoredSessionId('same', { deferRemoteRead: true })
    clearSelectedSessionUnread('same', owner)
    await markSessionUnread('same', true, b)
    expect(patch).toHaveBeenLastCalledWith('same', true, { connectionId: 'B', profile: 'worker' })
    read.reject(new Error('offline'))
    await Promise.resolve()
    $sessions.set([a, { ...b, unread: false }])
    expect(sessionUnread(a)).toBe(false)
    expect(sessionUnread($sessions.get()[1]!)).toBe(true)
    clearSelectedSessionUnread('same', owner)
    expect(patch).toHaveBeenCalledTimes(2)
  })

  it('drops a guard entry once a list page confirms the value we wrote', () => {
    const guard = new Map<string, { at: number; value: boolean }>()
    guard.set('a', { at: Date.now(), value: true })
    $unreadWriteGuard.set(guard)

    // The server caught up and echoes our value back.
    $sessions.set([row('a', { unread: true })])

    expect($unreadWriteGuard.get().has('a')).toBe(false)
  })
})

describe('confirmUnreadWrites', () => {
  it('keeps the guard while a page contradicts a write still in flight', () => {
    const guard = new Map<string, { at: number; value: boolean }>()
    guard.set('a', { at: Date.now(), value: true })
    $unreadWriteGuard.set(guard)

    // A list request issued before the PATCH still says read. Honouring it
    // would silently undo the mark the user just made.
    confirmUnreadWrites([row('a', { unread: false })], nextDeltaFenceTick())

    expect($unreadWriteGuard.get().has('a')).toBe(true)
  })
})