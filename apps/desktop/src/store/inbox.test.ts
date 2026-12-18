import { atom, type WritableAtom } from 'nanostores'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { isUnsupportedRpcParamError } from '@/lib/gateway-rpc'

const {
  dispatchNativeNotification,
  notify,
  requestGatewayForAgent,
  syncSidebarOnInboxSettled,
  syncSidebarOnInboxUnsettled
} = vi.hoisted(() => ({
  dispatchNativeNotification: vi.fn(),
  notify: vi.fn(),
  requestGatewayForAgent: vi.fn(),
  syncSidebarOnInboxSettled: vi.fn((_owner: unknown, items: Array<{ session_id: string }>) =>
    items.map(entry => ({
      previousPinnedList: [],
      projectId: null,
      row: null,
      rowIds: [entry.session_id],
      sessionId: entry.session_id,
      wasPinned: false
    }))
  ),
  syncSidebarOnInboxUnsettled: vi.fn()
}))

vi.mock('@/app/routes', () => ({ INBOX_ROUTE: '/inbox' }))
vi.mock('@/store/connections', () => ({ $activeConnectionId: atom<null | string>('local') }))
vi.mock('@/store/gateway', () => ({ requestGatewayForAgent }))
vi.mock('@/store/profile', () => ({ $activeGatewayProfile: atom('default') }))
vi.mock('@/store/session', () => ({ $gatewayState: atom('open'), $sessions: atom([]) }))
vi.mock('@/store/sidebar-settled', () => ({ syncSidebarOnInboxSettled, syncSidebarOnInboxUnsettled }))
vi.mock('@/store/native-notifications', () => ({ dispatchNativeNotification }))
vi.mock('@/store/notifications', () => ({ notify }))

import { $activeConnectionId as activeConnectionId } from '@/store/connections'
import { notifySessionsChanged, resetLiveSync } from '@/store/live-sync'
import { $activeGatewayProfile } from '@/store/profile'
import { $gatewayState, $sessions } from '@/store/session'

import {
  $inboxAvailable,
  $inboxCounts,
  $inboxItems,
  $inboxLoaded,
  $inboxLoadError,
  $inboxSettleAvailable,
  $inboxTab,
  $inboxUnifiedAvailable,
  $inboxUnreadCount,
  _resetInboxForTests,
  clearReadInboxItems,
  type InboxItem,
  markAllInboxRead,
  markInboxItemRead,
  markInboxItemsUnread,
  refreshInbox,
  setInboxTab,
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
  syncSidebarOnInboxSettled.mockClear()
  syncSidebarOnInboxUnsettled.mockClear()
})

describe('inbox store', () => {
  it('skips unrelated edits in legacy scheduled mode but catches continued runs, compression and deletions', async () => {
    vi.useFakeTimers()
    resetLiveSync()
    $sessions.set([{ id: 'ordinary', source: 'desktop' }, { id: 'continued', source: 'desktop' }] as never)
    // Simulate legacy server answering 4001 on `scope` so scheduled-only mode latches.
    requestGatewayForAgent.mockRejectedValueOnce(
      Object.assign(new Error('invalid_params'), { code: 4001, data: { reason: 'invalid_params' } })
    )
    serveList([item('continued')])
    const stop = watchInbox()
    try {
      await vi.advanceTimersByTimeAsync(0)
      expect($inboxUnifiedAvailable.get()).toBe(false)
      const callsAfterBoot = requestGatewayForAgent.mock.calls.length
      const change = (seq: number, id: string) =>
        notifySessionsChanged({ changes: [{ profile: 'default', seq, session_ids: [id] }] })
      change(1, 'ordinary')
      await vi.advanceTimersByTimeAsync(1600)
      expect(requestGatewayForAgent).toHaveBeenCalledTimes(callsAfterBoot)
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
      expect(requestGatewayForAgent).toHaveBeenCalledTimes(callsAfterBoot + 3)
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

    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(1, 'homelab', 'marina', 'inbox.list', {
      limit: 200,
      scope: 'all'
    })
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

  it('asks for the whole server window with scope=all so every counted unread item is listed', async () => {
    serveList([item('a')])
    await refreshInbox()

    expect(requestGatewayForAgent).toHaveBeenCalledWith('local', 'default', 'inbox.list', {
      limit: 200,
      scope: 'all'
    })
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

  it('falls back cleanly to scheduled-only on 4000 / 4001 invalid_params and latches per connection', async () => {
    // 4001 invalid_params on `local` connection latches fallback and retries without `scope`.
    requestGatewayForAgent.mockRejectedValueOnce(
      Object.assign(new Error('invalid_params'), { code: 4001, data: { fields: ['scope'], reason: 'invalid_params' } })
    )
    serveList([item('legacy-run')])
    await refreshInbox()

    expect($inboxUnifiedAvailable.get()).toBe(false)
    expect($inboxTab.get()).toBe('scheduled')
    expect($inboxItems.get().map(e => e.session_id)).toEqual(['legacy-run'])
    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(1, 'local', 'default', 'inbox.list', {
      limit: 200,
      scope: 'all'
    })
    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(2, 'local', 'default', 'inbox.list', { limit: 200 })

    // Next refresh on same connection goes straight to scheduled-only without re-probing `scope`.
    serveList([item('legacy-run')])
    await refreshInbox()
    expect(requestGatewayForAgent).toHaveBeenNthCalledWith(3, 'local', 'default', 'inbox.list', { limit: 200 })

    // Switching to another connection probes `scope: 'all'` fresh; 4000 extra_forbidden also falls back cleanly.
    $activeConnectionId.set('older-tui')
    requestGatewayForAgent.mockRejectedValueOnce(Object.assign(new Error('extra_forbidden: scope'), { code: 4000 }))
    serveList([item('tui-run')])
    await refreshInbox()
    expect($inboxUnifiedAvailable.get()).toBe(false)
    expect($inboxItems.get().map(e => e.session_id)).toEqual(['tui-run'])

    // Switching to a modern connection keeps unified mode enabled.
    $activeConnectionId.set('modern-cloud')
    serveList([item('c1', { kind: 'chat', title: 'Deploy chat' }), item('s1', { kind: 'scheduled' })])
    await refreshInbox()
    expect($inboxUnifiedAvailable.get()).toBe(true)
    expect($inboxTab.get()).toBe('all')
    expect($inboxCounts.get()).toEqual({ all: 2, chats: 1, scheduled: 1 })
  })

  it('does not latch legacy fallback on a non-param 4001 refusal such as permission_denied', async () => {
    requestGatewayForAgent.mockRejectedValueOnce(
      Object.assign(new Error('permission_denied'), { code: 4001, data: { reason: 'permission_denied' } })
    )
    await refreshInbox()

    expect($inboxUnifiedAvailable.get()).toBe(true)
    expect($inboxLoadError.get()).toBe(true)
  })

  it('scopes markAllInboxRead and clearReadInboxItems to active tab, protects pending asks, and syncs sidebar eviction', async () => {
    const chatAsk = item('chat-ask', {
      attention: { count: 1, kind: 'approval' },
      delivered_at: 400,
      kind: 'chat',
      title: 'Approve deploy',
      unread: false
    })
    const chatUnread = item('chat-unread', {
      delivered_at: 300,
      kind: 'chat',
      project_id: 'proj-1',
      title: 'Fix bug',
      unread: true
    })
    const chatRead = item('chat-read', {
      delivered_at: 250,
      kind: 'chat',
      project_id: 'proj-1',
      title: 'Reviewed PR',
      unread: false
    })
    const schedUnread = item('sched-1', { delivered_at: 200, kind: 'scheduled', unread: true })

    serveList([chatAsk, chatUnread, chatRead, schedUnread])
    await refreshInbox()
    expect($inboxCounts.get()).toEqual({ all: 4, chats: 3, scheduled: 1 })

    // Pending-ask chat refuses single-row settle locally without sending an RPC.
    const askRes = await settleInboxItem('chat-ask')
    expect(askRes.settledIds).toEqual([])
    expect(requestGatewayForAgent).toHaveBeenCalledTimes(1)

    // Scoped Mark all read on Chats tab marks only chat-unread and preserves sched-1 unread!
    setInboxTab('chats')
    requestGatewayForAgent.mockResolvedValueOnce({ unread_count: 0, updated_ids: ['chat-unread'] })
    const readRes = await markAllInboxRead()
    expect(readRes.updatedIds).toEqual(['chat-unread'])
    expect(requestGatewayForAgent).toHaveBeenLastCalledWith('local', 'default', 'inbox.read_all', { scope: 'chats' })
    expect($inboxUnreadCount.get()).toBe(1)

    // Scoped Clear read on Chats tab settles read idle chats (skipping chat-ask), syncs sidebar eviction, and supports Undo!
    requestGatewayForAgent.mockResolvedValueOnce({
      previous_unread_ids: [],
      settled_ids: ['chat-unread', 'chat-read'],
      skipped_ids: [],
      unread_count: 0
    })
    const clearRes = await clearReadInboxItems()
    expect(clearRes.settledIds).toEqual(['chat-unread', 'chat-read'])
    expect(requestGatewayForAgent).toHaveBeenLastCalledWith('local', 'default', 'inbox.settle', {
      mode: 'read',
      scope: 'chats',
      session_ids: ['chat-unread', 'chat-read']
    })
    expect(syncSidebarOnInboxSettled).toHaveBeenCalledTimes(1)
    expect($inboxItems.get().map(e => e.session_id)).toEqual(['chat-ask', 'sched-1'])
    expect($inboxCounts.get()).toEqual({ all: 2, chats: 1, scheduled: 1 })

    // Undo restores both chats in /inbox AND rolls back sidebar eviction via syncSidebarOnInboxUnsettled.
    requestGatewayForAgent.mockResolvedValueOnce({ unread_count: 1, unsettled_ids: ['chat-unread', 'chat-read'] })
    await unsettleInboxItems(clearRes.settledIds, [], clearRes.settledItems, clearRes.sidebarSnapshots)
    expect(syncSidebarOnInboxUnsettled).toHaveBeenCalledTimes(1)
    expect($inboxCounts.get()).toEqual({ all: 4, chats: 3, scheduled: 1 })
    expect(requestGatewayForAgent).toHaveBeenLastCalledWith('local', 'default', 'inbox.unsettle', {
      scope: 'all',
      session_ids: ['chat-unread', 'chat-read']
    })
  })

  it('restores pinned state on Undo and keeps unified unread count when undoing a scheduled item', async () => {
    serveList([
      item('chat-pinned', { kind: 'chat', title: 'Pinned Chat', delivered_at: 300, unread: true }),
      item('sched-1', { kind: 'scheduled', delivered_at: 200, unread: false })
    ])
    await refreshInbox()
    expect($inboxUnreadCount.get()).toBe(1)

    // 1. Single Done on pinned chat returns previousPinnedIds and Undo forwards restore_pinned_ids.
    requestGatewayForAgent.mockResolvedValueOnce({
      previous_pinned_ids: ['chat-pinned'],
      previous_unread_ids: ['chat-pinned'],
      settled_ids: ['chat-pinned'],
      skipped_ids: [],
      unread_count: 0
    })
    const settledPin = await settleInboxItem('chat-pinned')
    expect(settledPin.previousPinnedIds).toEqual(['chat-pinned'])

    requestGatewayForAgent.mockResolvedValueOnce({ unread_count: 1, unsettled_ids: ['chat-pinned'] })
    await unsettleInboxItems(
      settledPin.settledIds,
      settledPin.previousUnreadIds,
      settledPin.settledItems,
      settledPin.sidebarSnapshots,
      settledPin.previousPinnedIds
    )
    expect(requestGatewayForAgent).toHaveBeenLastCalledWith('local', 'default', 'inbox.unsettle', {
      restore_pinned_ids: ['chat-pinned'],
      restore_unread_ids: ['chat-pinned'],
      scope: 'all',
      session_ids: ['chat-pinned']
    })
    expect($inboxUnreadCount.get()).toBe(1)

    // 2. Settling and undoing a scheduled-only item on a unified host passes scope='all' and preserves unread chat count.
    requestGatewayForAgent.mockResolvedValueOnce({
      previous_unread_ids: [],
      settled_ids: ['sched-1'],
      unread_count: 0
    })
    const settledSched = await settleInboxItem('sched-1')
    expect($inboxUnreadCount.get()).toBe(1)

    requestGatewayForAgent.mockResolvedValueOnce({ unread_count: 1, unsettled_ids: ['sched-1'] })
    await unsettleInboxItems(settledSched.settledIds, settledSched.previousUnreadIds, settledSched.settledItems)
    expect(requestGatewayForAgent).toHaveBeenLastCalledWith('local', 'default', 'inbox.unsettle', {
      scope: 'all',
      session_ids: ['sched-1']
    })
    expect($inboxUnreadCount.get()).toBe(1)
  })

  it('strictly allow-lists unsupported param errors and clears the legacy latch on gateway reconnect', async () => {
    expect(
      isUnsupportedRpcParamError(
        Object.assign(new Error('invalid_params'), { code: 4001, data: { field: 'scope', reason: 'invalid_params' } }),
        'scope'
      )
    ).toBe(true)
    expect(
      isUnsupportedRpcParamError(
        Object.assign(new Error('invalid_params'), { code: 4001, data: { field: 'limit', reason: 'invalid_params' } }),
        'scope'
      )
    ).toBe(false)
    expect(
      isUnsupportedRpcParamError(
        Object.assign(new Error('permission_denied'), { code: 4001, data: { reason: 'permission_denied' } }),
        'scope'
      )
    ).toBe(false)
    expect(
      isUnsupportedRpcParamError(Object.assign(new Error('unexpected failure'), { code: 4001 }), 'scope')
    ).toBe(false)
    expect(
      isUnsupportedRpcParamError(Object.assign(new Error('extra_forbidden: scope'), { code: 4000 }), 'scope')
    ).toBe(true)

    // Reconnect clears the legacy latch so an upgraded host is discovered without restarting Desktop.
    requestGatewayForAgent.mockRejectedValueOnce(
      Object.assign(new Error('invalid_params'), { code: 4001, data: { fields: ['scope'], reason: 'invalid_params' } })
    )
    serveList([item('legacy-run')])
    const stop = watchInbox({ announce: false })
    await vi.waitFor(() => expect($inboxUnifiedAvailable.get()).toBe(false))

    // Drop and reopen the socket -> latch clears and next list re-probes scope='all'.
    $gatewayState.set('closed')
    serveList([item('chat-upgraded', { kind: 'chat', title: 'Upgraded' })])
    $gatewayState.set('open')
    await vi.waitFor(() => expect($inboxUnifiedAvailable.get()).toBe(true))
    expect(requestGatewayForAgent).toHaveBeenLastCalledWith('local', 'default', 'inbox.list', {
      limit: 200,
      scope: 'all'
    })
    stop()
  })
})
