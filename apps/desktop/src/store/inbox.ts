/**
 * Unified Inbox (`All | Chats | Scheduled`): scheduled-job runs plus unread and
 * attention-bearing user chats, backed by the canonical gateway (`inbox.list`,
 * `inbox.read`, `inbox.read_all`, `inbox.settle`, `inbox.unsettle`).
 *
 * Legacy servers that predate the `scope` parameter answer RPC error `4000` /
 * `4001` (`invalid_params` / `extra_forbidden`); we fall back cleanly to
 * scheduled-only mode and latch that verdict per connection.
 *
 * New-result notifications fire only for scheduled runs that FINISH after the
 * first list in a scope (the baseline); chats keep their own turn/ask alerts.
 */
import { atom } from 'nanostores'

import { INBOX_ROUTE } from '@/app/routes'
import { translateNow } from '@/i18n'
import { isMissingRpcMethod } from '@/lib/gateway-rpc'
import { changeNoticeConnectionMatches, normalizeChangeProfile } from '@/store/change-notice-keys'
import { $activeConnectionId } from '@/store/connections'
import { requestGatewayForAgent } from '@/store/gateway'
import { recordIaAction } from '@/store/ia-metrics'
import {
  $changeEventsAvailable,
  $sessionsChangeTick,
  sessionsChangeNoticeForTick,
  sessionsNoticeMatchesOwner
} from '@/store/live-sync'
import { dispatchNativeNotification } from '@/store/native-notifications'
import { notify } from '@/store/notifications'
import { $activeGatewayProfile } from '@/store/profile'
import { $gatewayState, $sessions } from '@/store/session'
import {
  type InboxSettledSyncSnapshot,
  syncSidebarOnInboxSettled,
  syncSidebarOnInboxUnsettled
} from '@/store/sidebar-settled'

import {
  deriveInboxCounts,
  filterInboxItemsByTab,
  hasPendingAsk,
  type InboxAttention,
  type InboxCounts,
  type InboxItem,
  type InboxScopeTab,
  isChatInboxItem,
  isInboxItemClearableRead,
  isInboxItemSettleable,
  isUnsupportedInboxScopeError,
  itemMatchesInboxTab,
  mergeInboxItems
} from './inbox-helpers'

export {
  deriveInboxCounts,
  filterInboxItemsByTab,
  hasPendingAsk,
  type InboxAttention,
  type InboxCounts,
  type InboxItem,
  type InboxScopeTab,
  isChatInboxItem,
  isInboxItemClearableRead,
  isInboxItemSettleable
}

interface InboxListResponse {
  items: InboxItem[]
  unread_count: number
  revision?: string
  unchanged?: boolean
  counts?: InboxCounts
}

interface InboxReadResponse {
  session_id: string
  unread: boolean
}

interface InboxReadAllResponse {
  updated_ids: string[]
  unread_count: number
}

interface InboxSettleResponse {
  settled_ids: string[]
  previous_unread_ids?: string[]
  previous_pinned_ids?: string[]
  skipped_ids?: string[]
  unread_count: number
}

interface InboxUnsettleResponse {
  unsettled_ids: string[]
  unread_count: number
}

export interface InboxSettleResult {
  settledIds: string[]
  skippedIds: string[]
  previousUnreadIds: string[]
  previousPinnedIds: string[]
  settledItems: InboxItem[]
  sidebarSnapshots: InboxSettledSyncSnapshot[]
  unsupported: boolean
}

export interface InboxReadAllResult {
  updatedIds: string[]
  unreadCount: number
}

export interface InboxUnsettleResult {
  unsettledIds: string[]
  unsupported: boolean
}

const INBOX_LIST_LIMIT = 200
const TICK_COALESCE_MS = 1_500
const BACKSTOP_POLL_MS = 60_000

export const $inboxItems = atom<InboxItem[]>([])
export const $inboxUnreadCount = atom(0)
/** Per-tab live item counts (`all`, `chats`, `scheduled`). */
export const $inboxCounts = atom<InboxCounts>({ all: 0, chats: 0, scheduled: 0 })
/** Active `/inbox` tab (`all` | `chats` | `scheduled`). Falls back to `scheduled` on legacy hosts. */
export const $inboxTab = atom<InboxScopeTab>('all')
/** False until a backend answers `inbox.list`; false again on -32601 (older backend). */
export const $inboxAvailable = atom(false)
/** Optimistically true until `inbox.list(scope='all')` answers `4000`/`4001` on an older backend. */
export const $inboxUnifiedAvailable = atom(true)
/** Optimistically true until `inbox.settle` / `inbox.unsettle` answers -32601 on an older backend. */
export const $inboxSettleAvailable = atom(true)
/** True once the current scope's first list landed (the page's loading gate). */
export const $inboxLoaded = atom(false)
/** True when the current scope's first list failed (nothing to show yet). */
export const $inboxLoadError = atom(false)

interface PendingWriteEntry {
  unread: boolean
  inFlight: boolean
  seq: number
}

interface PendingSettledEntry {
  inFlight: boolean
  seq: number
}

interface PendingUnsettledEntry {
  item: InboxItem
  inFlight: boolean
  seq: number
}

interface ScopeState {
  scope: string
  /** Scheduled runs already seen FINISHED in this scope. Null = no baseline yet. */
  seenFinished: null | Set<string>
  /** Monotonic mutation counter used to fence stale in-flight `inbox.list` replies. */
  mutationSeq: number
  /** Last known list rank per session_id so rollbacks/Undo restore exact order on timestamp ties. */
  knownOrder: Map<string, number>
  /** session_id -> unread value we wrote and have not seen confirmed. */
  pendingWrites: Map<string, PendingWriteEntry>
  /** session_ids optimistically cleared/settled so stale polls cannot repaint them. */
  pendingSettled: Map<string, PendingSettledEntry>
  /** session_ids optimistically unsettled (Undo) until confirmed back in `inbox.list`. */
  pendingUnsettled: Map<string, PendingUnsettledEntry>
}

function emptyScopeState(scope = ''): ScopeState {
  return {
    scope,
    seenFinished: null,
    mutationSeq: 0,
    knownOrder: new Map(),
    pendingWrites: new Map(),
    pendingSettled: new Map(),
    pendingUnsettled: new Map()
  }
}

let state: ScopeState = emptyScopeState()
// Per-connection latch: once a host answers 4000/4001 on `scope`, stop probing `scope` on that host.
const unifiedSupportByConnection = new Map<string, boolean>()
let announces = true
let inFlight: null | Promise<void> = null
let rerunRequested = false

interface InboxScope {
  connectionId: null | string
  connectionKey: string
  profile: string
  scope: string
}

function currentScope(): InboxScope {
  const connectionId = $activeConnectionId.get() ?? null
  const connectionKey = connectionId ?? ''
  const profile = $activeGatewayProfile.get()

  return { connectionId, connectionKey, profile, scope: `${connectionKey}\u0000${profile}` }
}

function isLive(scope: string): boolean {
  return state.scope === scope && currentScope().scope === scope
}

function unifiedSupportedFor(connectionKey: string): boolean {
  return unifiedSupportByConnection.get(connectionKey) ?? true
}

function latchUnifiedUnavailable(connectionKey: string): void {
  unifiedSupportByConnection.set(connectionKey, false)
  $inboxUnifiedAvailable.set(false)

  if ($inboxTab.get() !== 'scheduled') {
    $inboxTab.set('scheduled')
  }
}

function clearUnifiedLatch(connectionKey: string): void {
  if (!unifiedSupportByConnection.delete(connectionKey)) {
    return
  }

  if (currentScope().connectionKey === connectionKey) {
    $inboxUnifiedAvailable.set(true)
    $inboxTab.set('all')
  }
}

function enterScope(scope: string, connectionKey: string): void {
  if (state.scope === scope) {
    return
  }

  const unified = unifiedSupportedFor(connectionKey)
  state = emptyScopeState(scope)
  $inboxItems.set([])
  $inboxUnreadCount.set(0)
  $inboxCounts.set({ all: 0, chats: 0, scheduled: 0 })
  $inboxUnifiedAvailable.set(unified)
  $inboxTab.set(unified ? 'all' : 'scheduled')
  $inboxSettleAvailable.set(true)
  $inboxLoaded.set(false)
  $inboxLoadError.set(false)
}

/** Switch the active `/inbox` tab (`all` | `chats` | `scheduled`). */
export function setInboxTab(tab: InboxScopeTab): void {
  if (!$inboxUnifiedAvailable.get()) {
    $inboxTab.set('scheduled')

    return
  }

  $inboxTab.set(tab)
}

function updateItemsAndCounts(items: InboxItem[]): void {
  $inboxItems.set(items)
  $inboxCounts.set(deriveInboxCounts(items))
}

function announce(fresh: InboxItem[]): void {
  if (!announces || !fresh.length) {
    return
  }

  const [first] = fresh
  const single = fresh.length === 1
  const title = single ? first.job_name : translateNow('inbox.newResultsTitle', fresh.length)
  const body = single ? first.preview || translateNow('inbox.noPreview') : translateNow('inbox.newResultsBody')

  notify({ icon: 'inbox', kind: 'info', message: body, title })
  dispatchNativeNotification({
    activate: INBOX_ROUTE,
    body,
    global: true,
    kind: 'inbox',
    tag: single ? `inbox:${first.session_id}` : 'inbox',
    title
  })
}

function applySettledFences(
  rawItems: InboxItem[],
  rawById: Map<string, InboxItem>,
  fetchSeq: number
): { filtered: InboxItem[]; unreadDelta: number } {
  for (const [id, entry] of state.pendingSettled) {
    if (!entry.inFlight && (fetchSeq >= entry.seq || !rawById.has(id))) {
      state.pendingSettled.delete(id)
    }
  }

  let unreadDelta = 0
  const filtered: InboxItem[] = []

  for (const item of rawItems) {
    const settledFence = state.pendingSettled.get(item.session_id)

    if (settledFence && (settledFence.inFlight || fetchSeq < settledFence.seq)) {
      if (item.unread) {
        unreadDelta -= 1
      }

      continue
    }

    filtered.push(item)
  }

  return { filtered, unreadDelta }
}

function collectInjectedUnsettled(
  rawById: Map<string, InboxItem>,
  fetchSeq: number
): { injected: InboxItem[]; unreadDelta: number } {
  let unreadDelta = 0
  const injected: InboxItem[] = []

  for (const [id, entry] of state.pendingUnsettled) {
    if (rawById.has(id) || (!entry.inFlight && fetchSeq >= entry.seq)) {
      state.pendingUnsettled.delete(id)
      continue
    }

    injected.push(entry.item)

    if (entry.item.unread) {
      unreadDelta += 1
    }
  }

  return { injected, unreadDelta }
}

function applyPendingWriteOverlay(item: InboxItem, fetchSeq: number): InboxItem {
  const writeEntry = state.pendingWrites.get(item.session_id)

  if (!writeEntry) {
    return item
  }

  if ((!writeEntry.inFlight && fetchSeq >= writeEntry.seq) || writeEntry.unread === item.unread) {
    state.pendingWrites.delete(item.session_id)

    return item
  }

  return { ...item, unread: writeEntry.unread }
}

function computePendingUnreadDelta(rawById: Map<string, InboxItem>): number {
  let delta = 0

  for (const [id, writeEntry] of state.pendingWrites) {
    if (state.pendingSettled.has(id)) {
      continue
    }

    const listed = rawById.get(id)

    if (listed && listed.unread !== writeEntry.unread) {
      delta += writeEntry.unread ? 1 : -1
    }
  }

  return delta
}

function commit(response: InboxListResponse, fetchSeq: number): void {
  if (response.unchanged && $inboxLoaded.get()) {
    return
  }

  const rawItems = response.items ?? []
  const rawById = new Map(rawItems.map(item => [item.session_id, item]))
  rawItems.forEach((item, index) => state.knownOrder.set(item.session_id, index))

  const { filtered, unreadDelta: settledDelta } = applySettledFences(rawItems, rawById, fetchSeq)
  const { injected, unreadDelta: unsettledDelta } = collectInjectedUnsettled(rawById, fetchSeq)
  const combined = injected.length > 0 ? mergeInboxItems(filtered, injected, state.knownOrder) : filtered
  const items = combined.map(item => applyPendingWriteOverlay(item, fetchSeq))

  const baseUnread = response.unread_count ?? rawItems.filter(item => item.unread).length
  const unreadCount = baseUnread + settledDelta + unsettledDelta + computePendingUnreadDelta(rawById)

  // Only announce newly finished scheduled runs; chats have their own turn/ask notifications.
  const finishedScheduled = items.filter(item => !isChatInboxItem(item) && !item.running)

  if (state.seenFinished) {
    const seenFinished = state.seenFinished

    if (announces && seenFinished.size === 0 && finishedScheduled.length > 0) {
      recordIaAction('ia.first_result.proactive', 'state')
    }

    announce(finishedScheduled.filter(item => item.unread && !seenFinished.has(item.session_id)))
  }

  state.seenFinished = new Set([...(state.seenFinished ?? []), ...finishedScheduled.map(item => item.session_id)])
  updateItemsAndCounts(items)
  $inboxUnreadCount.set(Math.max(0, unreadCount))
  $inboxAvailable.set(true)
  $inboxLoaded.set(true)
  $inboxLoadError.set(false)
}

async function fetchListWithScopeFallback(
  connectionId: null | string,
  connectionKey: string,
  profile: string
): Promise<InboxListResponse> {
  if (!unifiedSupportedFor(connectionKey)) {
    return requestGatewayForAgent<InboxListResponse>(connectionId, profile, 'inbox.list', {
      limit: INBOX_LIST_LIMIT
    })
  }

  try {
    const response = await requestGatewayForAgent<InboxListResponse>(connectionId, profile, 'inbox.list', {
      limit: INBOX_LIST_LIMIT,
      scope: 'all'
    })
    unifiedSupportByConnection.set(connectionKey, true)
    $inboxUnifiedAvailable.set(true)

    return response
  } catch (error) {
    if (!isUnsupportedInboxScopeError(error)) {
      throw error
    }

    // Pre-PR4 server without `scope` on `inbox.list` (4000 / 4001 invalid_params):
    // latch scheduled-only mode per connection and retry cleanly without `scope`.
    latchUnifiedUnavailable(connectionKey)

    return requestGatewayForAgent<InboxListResponse>(connectionId, profile, 'inbox.list', {
      limit: INBOX_LIST_LIMIT
    })
  }
}

async function fetchOnce(): Promise<void> {
  const { connectionId, connectionKey, profile, scope } = currentScope()

  enterScope(scope, connectionKey)
  const fetchSeq = state.mutationSeq

  try {
    const response = await fetchListWithScopeFallback(connectionId, connectionKey, profile)

    if (isLive(scope)) {
      commit(response, fetchSeq)
    }
  } catch (error) {
    if (!isLive(scope)) {
      return
    }

    if (isMissingRpcMethod(error)) {
      $inboxAvailable.set(false)
      updateItemsAndCounts([])
      $inboxUnreadCount.set(0)
    } else if (!$inboxLoaded.get()) {
      $inboxLoadError.set(true)
    }
  }
}

/** Fetch the active scope's inbox. Coalesced: calls during an in-flight fetch
 *  collapse into ONE follow-up fetch. */
export function refreshInbox(): Promise<void> {
  if (inFlight) {
    rerunRequested = true

    return inFlight
  }

  inFlight = (async () => {
    try {
      do {
        rerunRequested = false
        await fetchOnce()
      } while (rerunRequested)
    } finally {
      inFlight = null
    }
  })()

  return inFlight
}

function paintUnread(sessionId: string, unread: boolean): boolean {
  const items = $inboxItems.get()
  const index = items.findIndex(item => item.session_id === sessionId)

  if (index === -1 || items[index].unread === unread) {
    return false
  }

  $inboxItems.set(items.map((item, i) => (i === index ? { ...item, unread } : item)))
  $inboxUnreadCount.set(Math.max(0, $inboxUnreadCount.get() + (unread ? 1 : -1)))

  return true
}

/** Mark one Inbox item (scheduled run or chat) read or unread. */
export async function markInboxItemRead(sessionId: string, read = true): Promise<void> {
  const { connectionId, profile, scope } = currentScope()
  const target = $inboxItems.get().find(item => item.session_id === sessionId)

  if (state.scope !== scope || !target || !paintUnread(sessionId, !read)) {
    return
  }

  const startSeq = ++state.mutationSeq
  state.pendingWrites.set(sessionId, { inFlight: true, seq: startSeq, unread: !read })
  const params: { read: boolean; scope?: InboxScopeTab; session_id: string } = {
    read,
    session_id: sessionId
  }

  if (isChatInboxItem(target)) {
    params.scope = 'chats'
  }

  try {
    await requestGatewayForAgent<InboxReadResponse>(connectionId, profile, 'inbox.read', params)

    if (!isLive(scope)) {
      return
    }

    const entry = state.pendingWrites.get(sessionId)

    if (entry && entry.seq === startSeq) {
      state.pendingWrites.set(sessionId, { inFlight: false, seq: ++state.mutationSeq, unread: !read })
    }
  } catch (error) {
    if (!isLive(scope)) {
      return
    }

    const entry = state.pendingWrites.get(sessionId)

    if (entry && entry.seq === startSeq) {
      state.pendingWrites.delete(sessionId)
      paintUnread(sessionId, read)
    }

    throw error
  }
}

async function sendReadAllRpc(
  connectionId: null | string,
  connectionKey: string,
  profile: string,
  activeTab: InboxScopeTab,
  unreadItems: InboxItem[],
  nextUnreadCount: number
): Promise<InboxReadAllResponse> {
  const sendScoped = $inboxUnifiedAvailable.get() && activeTab !== 'scheduled'

  try {
    return await requestGatewayForAgent<InboxReadAllResponse>(
      connectionId,
      profile,
      'inbox.read_all',
      sendScoped ? { scope: activeTab } : {}
    )
  } catch (error) {
    if (sendScoped && isUnsupportedInboxScopeError(error)) {
      latchUnifiedUnavailable(connectionKey)

      return requestGatewayForAgent<InboxReadAllResponse>(connectionId, profile, 'inbox.read_all', {})
    }

    if (!isMissingRpcMethod(error)) {
      throw error
    }

    await Promise.all(
      unreadItems.map(item =>
        requestGatewayForAgent<InboxReadResponse>(connectionId, profile, 'inbox.read', {
          read: true,
          session_id: item.session_id
        })
      )
    )

    return { unread_count: nextUnreadCount, updated_ids: unreadItems.map(item => item.session_id) }
  }
}

function finalizePendingReadWrites(ids: readonly string[], startSeq: number): void {
  const doneSeq = ++state.mutationSeq

  for (const id of ids) {
    const entry = state.pendingWrites.get(id)

    if (entry && entry.seq === startSeq) {
      state.pendingWrites.set(id, { inFlight: false, seq: doneSeq, unread: false })
    }
  }
}

function rollbackPendingReadWrites(ids: readonly string[], startSeq: number): void {
  const rollbackIds = new Set<string>()

  for (const id of ids) {
    const entry = state.pendingWrites.get(id)

    if (entry && entry.seq === startSeq) {
      state.pendingWrites.delete(id)
      rollbackIds.add(id)
    }
  }

  if (rollbackIds.size > 0) {
    $inboxItems.set($inboxItems.get().map(item => (rollbackIds.has(item.session_id) ? { ...item, unread: true } : item)))
    $inboxUnreadCount.set(Math.max(0, $inboxUnreadCount.get() + rollbackIds.size))
  }
}

function syncTotalUnreadCount(responseCount: number | undefined, appliesToTotal: boolean): void {
  if (appliesToTotal && typeof responseCount === 'number') {
    $inboxUnreadCount.set(Math.max(0, responseCount))
  }
}

/** Mark every currently unread item in the active tab read (never settles chats). */
export async function markAllInboxRead(tab?: InboxScopeTab): Promise<InboxReadAllResult> {
  const { connectionId, connectionKey, profile, scope } = currentScope()

  if (state.scope !== scope) {
    return { unreadCount: $inboxUnreadCount.get(), updatedIds: [] }
  }

  const activeTab: InboxScopeTab = $inboxUnifiedAvailable.get() ? (tab ?? $inboxTab.get()) : 'scheduled'
  const items = $inboxItems.get()
  const unreadItems = items.filter(item => itemMatchesInboxTab(item, activeTab) && item.unread)
  const unreadIds = unreadItems.map(item => item.session_id)

  if (unreadIds.length === 0) {
    return { unreadCount: $inboxUnreadCount.get(), updatedIds: [] }
  }

  const unreadSet = new Set(unreadIds)
  const optimisticUnreadCount = Math.max(0, $inboxUnreadCount.get() - unreadIds.length)
  const startSeq = ++state.mutationSeq

  for (const id of unreadIds) {
    state.pendingWrites.set(id, { inFlight: true, seq: startSeq, unread: false })
  }

  $inboxItems.set(items.map(item => (unreadSet.has(item.session_id) ? { ...item, unread: false } : item)))
  $inboxUnreadCount.set(optimisticUnreadCount)

  try {
    const response = await sendReadAllRpc(
      connectionId,
      connectionKey,
      profile,
      activeTab,
      unreadItems,
      optimisticUnreadCount
    )

    if (!isLive(scope)) {
      return { unreadCount: 0, updatedIds: [] }
    }

    finalizePendingReadWrites(unreadIds, startSeq)
    syncTotalUnreadCount(response.unread_count, activeTab === 'all' || !$inboxUnifiedAvailable.get())

    return {
      unreadCount: $inboxUnreadCount.get(),
      updatedIds: response.updated_ids?.length ? response.updated_ids : unreadIds
    }
  } catch (error) {
    if (!isLive(scope)) {
      return { unreadCount: 0, updatedIds: [] }
    }

    rollbackPendingReadWrites(unreadIds, startSeq)

    throw error
  }
}

/** Restore unread state for a batch of items (Undo for `markAllInboxRead`). */
export async function markInboxItemsUnread(sessionIds: string[]): Promise<void> {
  await Promise.all(sessionIds.map(sessionId => markInboxItemRead(sessionId, false)))
}

function emptySettleResult(unsupported = false): InboxSettleResult {
  return {
    previousPinnedIds: [],
    previousUnreadIds: [],
    settledIds: [],
    settledItems: [],
    sidebarSnapshots: [],
    skippedIds: [],
    unsupported
  }
}

function rollbackSingleSettle(
  target: InboxItem,
  startSeq: number,
  owner: { connectionId: null | string; profile: string },
  sidebarSnapshots: InboxSettledSyncSnapshot[]
): void {
  const entry = state.pendingSettled.get(target.session_id)

  if (!entry || entry.seq !== startSeq) {
    return
  }

  state.pendingSettled.delete(target.session_id)
  updateItemsAndCounts(mergeInboxItems($inboxItems.get(), [target], state.knownOrder))

  if (target.unread) {
    $inboxUnreadCount.set($inboxUnreadCount.get() + 1)
  }

  if (sidebarSnapshots.length > 0) {
    syncSidebarOnInboxUnsettled(owner, sidebarSnapshots)
  }
}

function finalizeSettledFences(ids: Iterable<string>, startSeq: number): void {
  const doneSeq = ++state.mutationSeq

  for (const id of ids) {
    const entry = state.pendingSettled.get(id)

    if (!entry || entry.seq === startSeq) {
      state.pendingSettled.set(id, { inFlight: false, seq: doneSeq })
    }
  }
}

function restoreBatchSettleCandidates(
  toRestore: InboxItem[],
  startSeq: number,
  owner: { connectionId: null | string; profile: string },
  snapshotById: Map<string, InboxSettledSyncSnapshot>
): void {
  const owned = toRestore.filter(item => state.pendingSettled.get(item.session_id)?.seq === startSeq)

  for (const item of owned) {
    state.pendingSettled.delete(item.session_id)
  }

  if (owned.length === 0) {
    return
  }

  updateItemsAndCounts(mergeInboxItems($inboxItems.get(), owned, state.knownOrder))
  const snaps = owned
    .map(item => snapshotById.get(item.session_id))
    .filter((snap): snap is InboxSettledSyncSnapshot => Boolean(snap))

  if (snaps.length > 0) {
    syncSidebarOnInboxUnsettled(owner, snaps)
  }
}

/** Clear/settle a single idle, ask-free Inbox item (scheduled run or chat).
 *  When targeting a chat, also evicts it optimistically from active sidebar lists. */
export async function settleInboxItem(sessionId: string): Promise<InboxSettleResult> {
  const { connectionId, profile, scope } = currentScope()
  const items = $inboxItems.get()
  const target = state.scope === scope ? items.find(item => item.session_id === sessionId) : undefined

  if (!target || !isInboxItemSettleable(target)) {
    return emptySettleResult()
  }

  const owner = { connectionId, profile }
  const isChat = isChatInboxItem(target)
  const startSeq = ++state.mutationSeq
  state.pendingWrites.delete(sessionId)
  state.pendingUnsettled.delete(sessionId)
  state.pendingSettled.set(sessionId, { inFlight: true, seq: startSeq })

  const sidebarSnapshots = isChat ? syncSidebarOnInboxSettled(owner, [target]) : []
  updateItemsAndCounts(items.filter(item => item.session_id !== sessionId))

  if (target.unread) {
    $inboxUnreadCount.set(Math.max(0, $inboxUnreadCount.get() - 1))
  }

  try {
    const params = isChat ? { scope: 'chats' as InboxScopeTab, session_id: sessionId } : { session_id: sessionId }
    const response = await requestGatewayForAgent<InboxSettleResponse>(connectionId, profile, 'inbox.settle', params)

    if (!isLive(scope)) {
      return emptySettleResult()
    }

    const settledIds = response.settled_ids ?? [sessionId]

    if (!settledIds.includes(sessionId)) {
      rollbackSingleSettle(target, startSeq, owner, sidebarSnapshots)

      return { ...emptySettleResult(), skippedIds: response.skipped_ids ?? [sessionId] }
    }

    finalizeSettledFences([sessionId], startSeq)
    syncTotalUnreadCount(response.unread_count, !isChat && !$inboxUnifiedAvailable.get())

    return {
      previousPinnedIds: response.previous_pinned_ids ?? [],
      previousUnreadIds: response.previous_unread_ids ?? (target.unread ? [sessionId] : []),
      settledIds,
      settledItems: [target],
      sidebarSnapshots,
      skippedIds: response.skipped_ids ?? [],
      unsupported: false
    }
  } catch (error) {
    if (!isLive(scope)) {
      return emptySettleResult()
    }

    rollbackSingleSettle(target, startSeq, owner, sidebarSnapshots)

    if (isMissingRpcMethod(error)) {
      $inboxSettleAvailable.set(false)

      return emptySettleResult(true)
    }

    throw error
  }
}

/** Clear/settle all read, idle, ask-free Inbox items in the active tab. */
export async function clearReadInboxItems(tab?: InboxScopeTab): Promise<InboxSettleResult> {
  const { connectionId, profile, scope } = currentScope()
  const activeTab: InboxScopeTab = $inboxUnifiedAvailable.get() ? (tab ?? $inboxTab.get()) : 'scheduled'
  const items = $inboxItems.get()
  const candidates =
    state.scope === scope
      ? items.filter(item => itemMatchesInboxTab(item, activeTab) && isInboxItemClearableRead(item))
      : []

  if (candidates.length === 0) {
    return emptySettleResult()
  }

  const owner = { connectionId, profile }
  const candidateIds = new Set(candidates.map(item => item.session_id))
  const chatCandidates = candidates.filter(isChatInboxItem)
  const startSeq = ++state.mutationSeq

  for (const candidate of candidates) {
    state.pendingWrites.delete(candidate.session_id)
    state.pendingUnsettled.delete(candidate.session_id)
    state.pendingSettled.set(candidate.session_id, { inFlight: true, seq: startSeq })
  }

  const sidebarSnapshots = chatCandidates.length > 0 ? syncSidebarOnInboxSettled(owner, chatCandidates) : []
  const snapshotById = new Map(sidebarSnapshots.map(snap => [snap.sessionId, snap]))
  updateItemsAndCounts(items.filter(item => !candidateIds.has(item.session_id)))

  try {
    const useScoped = $inboxUnifiedAvailable.get() && activeTab !== 'scheduled'
    const params = useScoped
      ? { mode: 'read' as const, scope: activeTab, session_ids: candidates.map(item => item.session_id) }
      : { mode: 'read' as const }
    const response = await requestGatewayForAgent<InboxSettleResponse>(connectionId, profile, 'inbox.settle', params)

    if (!isLive(scope)) {
      return emptySettleResult()
    }

    const settledIds = response.settled_ids ?? []
    const settledSet = new Set(settledIds)
    const skipped = candidates.filter(candidate => !settledSet.has(candidate.session_id))
    const settledItems = candidates.filter(candidate => settledSet.has(candidate.session_id))

    restoreBatchSettleCandidates(skipped, startSeq, owner, snapshotById)
    finalizeSettledFences(settledSet, startSeq)

    if (settledSet.size > 0) {
      updateItemsAndCounts($inboxItems.get().filter(item => !settledSet.has(item.session_id)))
    }

    syncTotalUnreadCount(response.unread_count, activeTab === 'all' || !$inboxUnifiedAvailable.get())

    return {
      previousPinnedIds: response.previous_pinned_ids ?? [],
      previousUnreadIds: response.previous_unread_ids ?? [],
      settledIds,
      settledItems,
      sidebarSnapshots: settledItems
        .map(item => snapshotById.get(item.session_id))
        .filter((snap): snap is InboxSettledSyncSnapshot => Boolean(snap)),
      skippedIds: response.skipped_ids ?? skipped.map(item => item.session_id),
      unsupported: false
    }
  } catch (error) {
    if (!isLive(scope)) {
      return emptySettleResult()
    }

    restoreBatchSettleCandidates(candidates, startSeq, owner, snapshotById)

    if (isMissingRpcMethod(error)) {
      $inboxSettleAvailable.set(false)

      return emptySettleResult(true)
    }

    throw error
  }
}

function applyOptimisticUnsettle(
  newlyRestored: InboxItem[],
  startSeq: number,
  owner: { connectionId: null | string; profile: string },
  chatItems: InboxItem[],
  sidebarSnapshots: InboxSettledSyncSnapshot[]
): void {
  if (newlyRestored.length > 0) {
    for (const item of newlyRestored) {
      state.pendingUnsettled.set(item.session_id, { inFlight: true, item, seq: startSeq })
    }

    updateItemsAndCounts(mergeInboxItems($inboxItems.get(), newlyRestored, state.knownOrder))
    const addedUnread = newlyRestored.filter(item => item.unread).length

    if (addedUnread > 0) {
      $inboxUnreadCount.set($inboxUnreadCount.get() + addedUnread)
    }
  }

  if (sidebarSnapshots.length > 0) {
    syncSidebarOnInboxUnsettled(owner, sidebarSnapshots)
  } else if (chatItems.length > 0) {
    syncSidebarOnInboxUnsettled(owner, chatItems)
  }
}

function rollbackOptimisticUnsettle(
  newlyRestored: InboxItem[],
  startSeq: number,
  owner: { connectionId: null | string; profile: string },
  chatItems: InboxItem[]
): void {
  const ownedIds = new Set(
    newlyRestored.filter(item => state.pendingUnsettled.get(item.session_id)?.seq === startSeq).map(i => i.session_id)
  )

  if (ownedIds.size === 0) {
    return
  }

  let removedUnread = 0

  for (const id of ownedIds) {
    if (state.pendingUnsettled.get(id)?.item.unread) {
      removedUnread += 1
    }

    state.pendingUnsettled.delete(id)
  }

  updateItemsAndCounts($inboxItems.get().filter(item => !ownedIds.has(item.session_id)))

  if (removedUnread > 0) {
    $inboxUnreadCount.set(Math.max(0, $inboxUnreadCount.get() - removedUnread))
  }

  if (chatItems.length > 0) {
    syncSidebarOnInboxSettled(owner, chatItems)
  }
}

function finalizeUnsettledFences(newlyRestored: InboxItem[], startSeq: number): void {
  const doneSeq = ++state.mutationSeq

  for (const item of newlyRestored) {
    const entry = state.pendingUnsettled.get(item.session_id)

    if (entry && entry.seq === startSeq) {
      state.pendingUnsettled.set(item.session_id, { ...entry, inFlight: false, seq: doneSeq })
    }
  }
}

/** Undo clearing/settling one or more Inbox items (`inbox.unsettle`), restoring
 *  their prior unread state, pin state, and active sidebar lists for chat items. */
export async function unsettleInboxItems(
  sessionIds: string[],
  restoreUnreadIds: string[] = [],
  optimisticItems: InboxItem[] = [],
  sidebarSnapshots: InboxSettledSyncSnapshot[] = [],
  restorePinnedIds: string[] = []
): Promise<InboxUnsettleResult> {
  const { connectionId, profile, scope } = currentScope()

  if (state.scope !== scope || sessionIds.length === 0) {
    return { unsettledIds: [], unsupported: false }
  }

  const owner = { connectionId, profile }
  const restoreUnreadSet = new Set(restoreUnreadIds)
  const startSeq = ++state.mutationSeq
  sessionIds.forEach(id => state.pendingSettled.delete(id))

  const existingIds = new Set($inboxItems.get().map(item => item.session_id))
  const newlyRestored = optimisticItems
    .map(item => ({ ...item, unread: restoreUnreadSet.has(item.session_id) }))
    .filter(item => !existingIds.has(item.session_id))
  const chatItems = optimisticItems.filter(isChatInboxItem)
  const unified = $inboxUnifiedAvailable.get()
  const useUnifiedScope = unified || chatItems.length > 0 || sidebarSnapshots.length > 0

  applyOptimisticUnsettle(newlyRestored, startSeq, owner, chatItems, sidebarSnapshots)

  try {
    const params: {
      restore_pinned_ids?: string[]
      restore_unread_ids?: string[]
      scope?: InboxScopeTab
      session_ids: string[]
    } = {
      session_ids: sessionIds,
      ...(restoreUnreadIds.length > 0 ? { restore_unread_ids: restoreUnreadIds } : {}),
      ...(restorePinnedIds.length > 0 ? { restore_pinned_ids: restorePinnedIds } : {}),
      ...(useUnifiedScope ? { scope: 'all' as InboxScopeTab } : {})
    }
    const response = await requestGatewayForAgent<InboxUnsettleResponse>(connectionId, profile, 'inbox.unsettle', params)

    if (!isLive(scope)) {
      return { unsettledIds: [], unsupported: false }
    }

    finalizeUnsettledFences(newlyRestored, startSeq)
    syncTotalUnreadCount(response.unread_count, params.scope === 'all' || !$inboxUnifiedAvailable.get())

    if (newlyRestored.length === 0) {
      void refreshInbox()
    }

    return { unsettledIds: response.unsettled_ids ?? sessionIds, unsupported: false }
  } catch (error) {
    if (!isLive(scope)) {
      return { unsettledIds: [], unsupported: false }
    }

    rollbackOptimisticUnsettle(newlyRestored, startSeq, owner, chatItems)

    if (isMissingRpcMethod(error)) {
      $inboxSettleAvailable.set(false)

      return { unsettledIds: [], unsupported: true }
    }

    throw error
  }
}

function isChangeNoticeRelevant(tick: number, scope: InboxScope): boolean {
  const notice = sessionsChangeNoticeForTick(tick)

  if (!sessionsNoticeMatchesOwner(notice, scope.connectionId, scope.profile)) {
    return false
  }

  // In Unified mode, ordinary chat updates can add/clear unread replies or pending asks.
  if ($inboxUnifiedAvailable.get()) {
    return true
  }

  const profile = normalizeChangeProfile(scope.profile)
  const relevant = notice.changes?.some(change => {
    if (change.profile !== profile) {
      return false
    }

    if (change.fullRefresh || change.treeChanged || change.deletedIds?.length || !change.sessionIds?.length) {
      return true
    }

    return change.sessionIds.some(
      id =>
        state.pendingWrites.has(id) ||
        state.pendingSettled.has(id) ||
        state.pendingUnsettled.has(id) ||
        state.seenFinished?.has(id) ||
        $inboxItems.get().some(item => item.session_id === id) ||
        !$sessions
          .get()
          .some(
            row =>
              row.id === id &&
              row.source &&
              row.source !== 'cron' &&
              normalizeChangeProfile(row.profile) === profile &&
              changeNoticeConnectionMatches(row.connection_id, scope.connectionId)
          )
    )
  })

  return relevant !== false || !$inboxLoaded.get()
}

/** Keep the inbox live for the window's life. */
export function watchInbox({ announce: raiseAlerts = true }: { announce?: boolean } = {}): () => void {
  announces = raiseAlerts
  let tickTimer: null | ReturnType<typeof setTimeout> = null
  let pollTimer: null | ReturnType<typeof setInterval> = null

  const open = () => $gatewayState.get() === 'open'

  const refreshIfOpen = () => {
    if (open()) {
      void refreshInbox()
    }
  }

  const syncPoll = () => {
    if (pollTimer !== null) {
      clearInterval(pollTimer)
      pollTimer = null
    }

    if (open() && !$changeEventsAvailable.get()) {
      pollTimer = setInterval(refreshIfOpen, BACKSTOP_POLL_MS)
    }
  }

  const onTick = (tick: number) => {
    const scope = currentScope()

    if (!isChangeNoticeRelevant(tick, scope)) {
      return
    }

    if (tickTimer === null) {
      tickTimer = setTimeout(() => {
        tickTimer = null
        refreshIfOpen()
      }, TICK_COALESCE_MS)
    }
  }

  const onScopeOrState = () => {
    if (tickTimer !== null) {
      clearTimeout(tickTimer)
      tickTimer = null
    }

    const scope = currentScope()
    enterScope(scope.scope, scope.connectionKey)
    syncPoll()
    refreshIfOpen()
  }

  let wasOpen = open()

  const onGatewayStateChange = () => {
    const isNowOpen = open()
    const scope = currentScope()

    // Clear the per-connection legacy latch whenever the socket drops or reconnects so
    // an in-place backend upgrade is discovered without restarting Desktop.
    if (!isNowOpen || !wasOpen) {
      clearUnifiedLatch(scope.connectionKey)
    }

    wasOpen = isNowOpen
    onScopeOrState()
  }

  const unsubscribers = [
    $gatewayState.listen(onGatewayStateChange),
    $activeGatewayProfile.listen(onScopeOrState),
    $activeConnectionId.listen(onScopeOrState),
    $changeEventsAvailable.listen(syncPoll),
    $sessionsChangeTick.listen(onTick)
  ]

  onScopeOrState()

  return () => {
    unsubscribers.forEach(unsubscribe => unsubscribe())

    if (tickTimer !== null) {
      clearTimeout(tickTimer)
    }

    if (pollTimer !== null) {
      clearInterval(pollTimer)
    }
  }
}

/** @internal Tests: forget scope, baseline, unified latch, and in-flight bookkeeping. */
export function _resetInboxForTests(): void {
  state = emptyScopeState()
  unifiedSupportByConnection.clear()
  inFlight = null
  rerunRequested = false
  announces = true
  $inboxItems.set([])
  $inboxUnreadCount.set(0)
  $inboxCounts.set({ all: 0, chats: 0, scheduled: 0 })
  $inboxTab.set('all')
  $inboxAvailable.set(false)
  $inboxUnifiedAvailable.set(true)
  $inboxSettleAvailable.set(true)
  $inboxLoaded.set(false)
  $inboxLoadError.set(false)
}
