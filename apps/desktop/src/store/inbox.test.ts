import { atom, type WritableAtom } from 'nanostores'
import { beforeEach, describe, expect, it, vi } from 'vitest'

const { dispatchNativeNotification, notify, requestGatewayForAgent } = vi.hoisted(() => ({
  dispatchNativeNotification: vi.fn(),
  notify: vi.fn(),
  requestGatewayForAgent: vi.fn()
}))

vi.mock('@/app/routes', () => ({ INBOX_ROUTE: '/inbox' }))
vi.mock('@/store/connections', () => ({ $activeConnectionId: atom<null | string>('local') }))
vi.mock('@/store/gateway', () => ({ requestGatewayForAgent }))
vi.mock('@/store/profile', () => ({ $activeGatewayProfile: atom('default') }))
vi.mock('@/store/session', () => ({ $gatewayState: atom('open'), $sessions: atom([]) }))
vi.mock('@/store/native-notifications', () => ({ dispatchNativeNotification }))
vi.mock('@/store/notifications', () => ({ notify }))

import { $activeConnectionId as activeConnectionId } from '@/store/connections'
import { notifySessionsChanged, resetLiveSync } from '@/store/live-sync'
import { $activeGatewayProfile } from '@/store/profile'
import { $gatewayState, $sessions } from '@/store/session'

import {
  $inboxAvailable,
  $inboxItems,
  $inboxLoaded,
  $inboxLoadError,
  $inboxSettleAvailable,
  $inboxUnreadCount,
  _resetInboxForTests,
  clearReadInboxItems,
  type InboxItem,
  markAllInboxRead,
  markInboxItemRead,
  markInboxItemsUnread,
  refreshInbox,
  settleInboxItem,
  unsettleInboxItems,
  watchInbox
} from './inbox'

// The real atom is read-only; the mock above is writable so tests can switch source.
const $activeConnectionId = activeConnectionId as WritableAtom<null | string>

const item = (id: string, over: Partial<InboxItem> = {}): InboxItem => ({
  delivered_at: 1_700_000_000,
  job_id: `job-${id}`,
  job_name: `Job ${id}`,
  preview: `result ${id}`,
  running: false,
  session_id: id,
  unread: true,
  ...over
})

function serveList(items: InboxItem[]) {
  requestGatewayForAgent.mockImplementationOnce(async () => ({
    items,
    unread_count: items.filter(entry => entry.unread).length
  }))
}

beforeEach(() => {
  $activeConnectionId.set('local')
  $activeGatewayProfile.set('default')
  $gatewayState.set('open')
  _resetInboxForTests()
  dispatchNativeNotification.mockReset()
  notify.mockReset()
  requestGatewayForAgent.mockReset()
})

describe('inbox store', () => {
  it('skips unrelated edits but catches a continued run, compression and a trailing deletion', async () => {
    vi.useFakeTimers()
    resetLiveSync()
    $sessions.set([{ id: 'ordinary', source: 'desktop' }, { id: 'continued', source: 'desktop' }] as never)
    serveList([item('continued')])
    const stop = watchInbox()
    try {
      await vi.advanceTimersByTimeAsync(0)
      const change = (seq: number, id: string) =>
        notifySessionsChanged({ changes: [{ profile: 'default', seq, session_ids: [id] }] })
      change(1, 'ordinary')
      await vi.advanceTimersByTimeAsync(1600)
      expect(requestGatewayForAgent).toHaveBeenCalledTimes(1)
      serveList([item('continued', { unread: false })])
      change(2, 'continued')
      await vi.advanceTimersByTimeAsync(1500)
      expect($inboxUnreadCount.get()).toBe(0)
      serveList([item('new-tip')])
      change(3, 'new-tip')
      change(4, 'new-tip')
      await vi.advanceTimersByTimeAsync(1500)
      expect(notify).toHaveBeenCalledOnce()
      serveList([])
      notifySessionsChanged({ changes: [{ deleted_ids: ['new-tip'], profile: 'default', seq: 5 }] })
      await vi.advanceTimersByTimeAsync(1500)
      expect($inboxItems.get()).toEqual([])
      expect(requestGatewayForAgent).toHaveBeenCalledTimes(4)
      expect(notify).toHaveBeenCalledOnce()
    } finally {
      stop()
      $sessions.set([])
      vi.useRealTimers()
    }
  })

  it('notifies only for unread runs that finish after the first list (the baseline)', async () => {
    // Launch: two unread results already waiting, one run still going.
    serveList([item('a'), item('b'), item('c', { running: true })])
    await refreshInbox()

    expect($inboxAvailable.get()).toBe(true)
    expect($inboxUnreadCount.get()).toBe(3)
    expect(notify).not.toHaveBeenCalled()
    expect(dispatchNativeNotification).not.toHaveBeenCalled()

    // c finishes and d lands; a and b are still listed and must not re-announce.
    serveList([item('d'), item('c'), item('a'), item('b')])
    await refreshInbox()

    expect(notify).toHaveBeenCalledTimes(1)
    expect(notify.mock.calls[0][0].message).toContain('Open the Inbox')
    expect(dispatchNativeNotification).toHaveBeenCalledTimes(1)
    expect(dispatchNativeNotification.mock.calls[0][0]).toMatchObject({ activate: '/inbox', global: true, kind: 'inbox' })

    // The same list again is not news.
    serveList([item('d'), item('c'), item('a'), item('b')])
    await refreshInbox()

    expect(notify).toHaveBeenCalledTimes(1)
  })

  it('rolls an optimistic read back when inbox.read fails, and keeps it through a stale page', async () => {
    serveList([item('a'), item('b')])
    await refreshInbox()

    requestGatewayForAgent.mockRejectedValueOnce(new Error('boom'))
    await expect(markInboxItemRead('a')).rejects.toThrow('boom')

    expect($inboxItems.get().find(entry => entry.session_id === 'a')?.unread).toBe(true)
    expect($inboxUnreadCount.get()).toBe(2)

    // A successful read whose ack races an older list page that still says unread.
    let ack!: () => void
    requestGatewayForAgent.mockImplementationOnce(() => new Promise(resolve => (ack = () => resolve({}))))
    const write = markInboxItemRead('a')

    expect($inboxUnreadCount.get()).toBe(1)

    serveList([item('a'), item('b')])
    await refreshInbox()

    expect($inboxItems.get().find(entry => entry.session_id === 'a')?.unread).toBe(false)
    expect($inboxUnreadCount.get()).toBe(1)
    ack()
    await write
    expect(requestGatewayForAgent).toHaveBeenCalledWith('local', 'default', 'inbox.read', {
      read: true,
      session_id: 'a'
    })
  })

  it('hides the inbox on a backend without inbox.list, with no error toast', async () => {
    serveList([item('a')])
    await refreshInbox()
    expect($inboxAvailable.get()).toBe(true)

    requestGatewayForAgent.mockRejectedValueOnce(Object.assign(new Error('unknown method'), { code: -32601 }))
    await refreshInbox()

    expect($inboxAvailable.get()).toBe(false)
    expect($inboxItems.get()).toEqual([])
    expect($inboxUnreadCount.get()).toBe(0)
    expect(notify).not.toHaveBeenCalled()
  })

  it('coalesces refreshes requested while one is in flight into a single follow-up', async () => {
    let release!: () => void
    requestGatewayForAgent.mockImplementationOnce(
      () => new Promise(resolve => (release = () => resolve({ items: [], unread_count: 0 })))
    )
    serveList([item('a')])

    const first = refreshInbox()
    void refreshInbox()
    void refreshInbox()
    release()
    await first

    expect(requestGatewayForAgent).toHaveBeenCalledTimes(2)
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['a'])
  })

  it('routes inbox.list and inbox.read through the active connection, not the profile name alone', async () => {
    $activeConnectionId.set('homelab')
    $activeGatewayProfile.set('marina')
    serveList([item('a')])
    await refreshInbox()
    requestGatewayForAgent.mockResolvedValueOnce({})
    await markInboxItemRead('a')

    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(1, 'homelab', 'marina', 'inbox.list', { limit: 200 })
    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(2, 'homelab', 'marina', 'inbox.read', {
      read: true,
      session_id: 'a'
    })
  })

  it('drops the old scope at once on a switch, and its late reply neither paints nor announces', async () => {
    const stop = watchInbox()
    serveList([item('a')])
    await refreshInbox()
    expect($inboxItems.get()).toHaveLength(1)

    let releaseA!: () => void
    requestGatewayForAgent.mockImplementationOnce(
      () => new Promise(resolve => (releaseA = () => resolve({ items: [item('late'), item('a')], unread_count: 2 })))
    )
    const pending = refreshInbox()

    $activeGatewayProfile.set('work')

    expect($inboxItems.get()).toEqual([])
    expect($inboxUnreadCount.get()).toBe(0)

    serveList([item('b')])
    releaseA()
    await pending

    expect(notify).not.toHaveBeenCalled()
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['b'])
    stop()
  })

  it('asks for the whole server window so every counted unread run is listed', async () => {
    serveList([item('a')])
    await refreshInbox()

    expect(requestGatewayForAgent).toHaveBeenCalledWith('local', 'default', 'inbox.list', { limit: 200 })
  })

  it('flags a failed first load (not a missing method) and clears it once a list lands', async () => {
    requestGatewayForAgent.mockRejectedValueOnce(new Error('socket hang up'))
    await refreshInbox()

    expect($inboxLoaded.get()).toBe(false)
    expect($inboxLoadError.get()).toBe(true)

    serveList([item('a')])
    await refreshInbox()

    expect($inboxLoaded.get()).toBe(true)
    expect($inboxLoadError.get()).toBe(false)

    // A failure after a landed list keeps the list and raises no error state.
    requestGatewayForAgent.mockRejectedValueOnce(new Error('socket hang up'))
    await refreshInbox()
    expect($inboxLoadError.get()).toBe(false)
    expect($inboxItems.get()).toHaveLength(1)
  })

  it('settles a single finished item optimistically, fences stale polls, and restores unread on Undo', async () => {
    serveList([item('a', { delivered_at: 200, unread: true }), item('b', { delivered_at: 100, unread: false })])
    await refreshInbox()

    let resolveSettle!: (value: unknown) => void
    requestGatewayForAgent.mockImplementationOnce(
      () => new Promise(resolve => (resolveSettle = resolve))
    )

    const settlePromise = settleInboxItem('a')
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['b'])
    expect($inboxUnreadCount.get()).toBe(0)

    // Stale poll landing while inbox.settle is in flight must not repaint 'a'.
    serveList([item('a', { delivered_at: 200, unread: true }), item('b', { delivered_at: 100, unread: false })])
    await refreshInbox()
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['b'])
    expect($inboxUnreadCount.get()).toBe(0)

    resolveSettle({ previous_unread_ids: ['a'], settled_ids: ['a'], unread_count: 0 })
    const result = await settlePromise
    expect(result.settledIds).toEqual(['a'])
    expect(result.previousUnreadIds).toEqual(['a'])
    expect(result.unsupported).toBe(false)

    // Undo restores 'a' as unread without triggering a spurious new-result notification.
    requestGatewayForAgent.mockResolvedValueOnce({ unread_count: 1, unsettled_ids: ['a'] })
    await unsettleInboxItems(result.settledIds, result.previousUnreadIds, result.settledItems)
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['a', 'b'])
    expect($inboxItems.get()[0]?.unread).toBe(true)
    expect($inboxUnreadCount.get()).toBe(1)
    expect(notify).not.toHaveBeenCalled()

    // Confirming list after unsettle also does not re-announce 'a'.
    serveList([item('a', { delivered_at: 200, unread: true }), item('b', { delivered_at: 100, unread: false })])
    await refreshInbox()
    expect(notify).not.toHaveBeenCalled()
  })

  it('rolls back single-row settle on error and ignores running items', async () => {
    serveList([
      item('running-1', { running: true, unread: false }),
      item('done-1', { running: false, unread: true })
    ])
    await refreshInbox()

    const runningResult = await settleInboxItem('running-1')
    expect(runningResult.settledIds).toEqual([])
    expect(requestGatewayForAgent).toHaveBeenCalledTimes(1)

    requestGatewayForAgent.mockRejectedValueOnce(new Error('db locked'))
    await expect(settleInboxItem('done-1')).rejects.toThrow('db locked')
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['running-1', 'done-1'])
    expect($inboxUnreadCount.get()).toBe(1)
  })

  it('marks all read atomically (with -32601 fallback to inbox.read) and supports unread Undo', async () => {
    serveList([item('a', { unread: true }), item('b', { unread: true }), item('c', { unread: false })])
    await refreshInbox()

    requestGatewayForAgent.mockResolvedValueOnce({ unread_count: 0, updated_ids: ['a', 'b'] })
    const res = await markAllInboxRead()
    expect(res.updatedIds).toEqual(['a', 'b'])
    expect($inboxUnreadCount.get()).toBe(0)
    expect($inboxItems.get().every(entry => !entry.unread)).toBe(true)

    // Undo marks both unread via inbox.read(read: false).
    requestGatewayForAgent.mockResolvedValue({ unread: true })
    await markInboxItemsUnread(['a', 'b'])
    expect($inboxUnreadCount.get()).toBe(2)

    // Older backend answering -32601 on inbox.read_all falls back to inbox.read per unread item.
    requestGatewayForAgent.mockRejectedValueOnce(Object.assign(new Error('Method not found'), { code: -32601 }))
    requestGatewayForAgent.mockResolvedValue({ unread: false })
    const fallbackRes = await markAllInboxRead()
    expect(fallbackRes.updatedIds).toEqual(['a', 'b'])
    expect($inboxUnreadCount.get()).toBe(0)
  })

  it('clears read finished items while preserving running and backend-skipped mid-turn chats', async () => {
    serveList([
      item('read-1', { delivered_at: 500, running: false, unread: false }),
      item('read-midturn', { delivered_at: 400, running: false, unread: false }),
      item('unread-1', { delivered_at: 300, running: false, unread: true }),
      item('running-1', { delivered_at: 200, running: true, unread: false })
    ])
    await refreshInbox()

    // Backend settles only read-1 and skips read-midturn because it is mid-turn.
    requestGatewayForAgent.mockResolvedValueOnce({
      previous_unread_ids: [],
      settled_ids: ['read-1'],
      unread_count: 1
    })

    const result = await clearReadInboxItems()
    expect(result.settledIds).toEqual(['read-1'])
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['read-midturn', 'unread-1', 'running-1'])
    expect($inboxUnreadCount.get()).toBe(1)
  })

  it('hides settle controls cleanly on -32601 without breaking inbox.list or inbox.read', async () => {
    serveList([item('a', { unread: false }), item('b', { unread: true })])
    await refreshInbox()
    expect($inboxSettleAvailable.get()).toBe(true)

    requestGatewayForAgent.mockRejectedValueOnce(Object.assign(new Error('Method not found'), { code: -32601 }))
    const res = await settleInboxItem('a')
    expect(res.unsupported).toBe(true)
    expect($inboxSettleAvailable.get()).toBe(false)
    expect($inboxItems.get().map(entry => entry.session_id)).toEqual(['a', 'b'])

    // inbox.read still works cleanly.
    requestGatewayForAgent.mockResolvedValueOnce({ session_id: 'b', unread: false })
    await markInboxItemRead('b', true)
    expect($inboxUnreadCount.get()).toBe(0)
  })
})
