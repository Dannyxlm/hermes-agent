/**
 * Inbox: finished scheduled-job (cron) runs, newest first, with a backend read
 * state. The gateway is the authority (`inbox.list` / `inbox.read`, profile
 * scoped); these atoms are a cache of the ACTIVE profile's inbox on the active
 * connection.
 *
 * Read state is the backend session-unread watermark, so opening the run
 * anywhere (sidebar, another surface) clears it too; the next refresh shows
 * that. `markInboxItemRead` is the explicit write from the Inbox view:
 * optimistic, rolled back on failure, and a list page that lands mid-write
 * cannot repaint the old value over it.
 *
 * New-result notifications fire only for runs that FINISH after the first list
 * in a scope (the baseline): a run first seen while still running notifies
 * when it completes; nothing replays on launch, reconnect or profile switch.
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

export interface InboxItem {
  session_id: string
  job_id: string
  job_name: string
  /** Unix seconds. */
  delivered_at: number
  preview: string
  unread: boolean
  running: boolean
}

interface InboxListResponse {
  items: InboxItem[]
  unread_count: number
  revision?: string
  unchanged?: boolean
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
  unread_count: number
}

interface InboxUnsettleResponse {
  unsettled_ids: string[]
  unread_count: number
}

export interface InboxSettleResult {
  settledIds: string[]
  previousUnreadIds: string[]
  settledItems: InboxItem[]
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

// The whole server window: `inbox.list` reads only the newest 200
// runs (`LIST_MAX`, gateway/session_inbox.py) and counts `unread_count` over that same
// window, so asking for all of it keeps every counted unread run listed.
const INBOX_LIST_LIMIT = 200
// A cron run's finish moves state.db several times in a row; one list read
// after the burst settles is enough.
const TICK_COALESCE_MS = 1_500
// Older backends broadcast no change events: poll slowly instead.
const BACKSTOP_POLL_MS = 60_000

export const $inboxItems = atom<InboxItem[]>([])
export const $inboxUnreadCount = atom(0)
/** False until a backend answers `inbox.list`; false again on -32601 (older
 *  backend). Hides the sidebar entry rather than showing a dead page. */
export const $inboxAvailable = atom(false)
/** Optimistically true until `inbox.settle` / `inbox.unsettle` answers -32601 on
 *  an older backend. Hides Clear read / Done quick actions cleanly when absent. */
export const $inboxSettleAvailable = atom(true)
/** True once the current scope's first list landed (the page's loading gate). */
export const $inboxLoaded = atom(false)
/** True when the current scope's first list failed (nothing to show yet), so
 *  the page offers Retry instead of loading forever. Cleared by a landed list. */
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
  /** Runs already seen FINISHED in this scope. Null = no baseline yet. */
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
// Only one window per app raises new-result alerts; peers just mirror the list.
let announces = true
let inFlight: null | Promise<void> = null
let rerunRequested = false

interface InboxScope {
  connectionId: null | string
  profile: string
  scope: string
}

function currentScope(): InboxScope {
  const connectionId = $activeConnectionId.get() ?? null
  const profile = $activeGatewayProfile.get()

  return { connectionId, profile, scope: `${connectionId ?? ''}\u0000${profile}` }
}

/** A reply belongs on screen only while its scope is both the cached one and
 *  the one the window is on NOW (a switch may not have re-entered yet). */
function isLive(scope: string): boolean {
  return state.scope === scope && currentScope().scope === scope
}

function enterScope(scope: string): void {
  if (state.scope === scope) {
    return
  }

  state = emptyScopeState(scope)
  $inboxItems.set([])
  $inboxUnreadCount.set(0)
  $inboxSettleAvailable.set(true)
  $inboxLoaded.set(false)
  $inboxLoadError.set(false)
}

function mergeItemsChronologically(existing: InboxItem[], restored: InboxItem[]): InboxItem[] {
  if (restored.length === 0) {
    return existing
  }

  const byId = new Map<string, InboxItem>()

  for (const item of existing) {
    byId.set(item.session_id, item)
  }

  for (const item of restored) {
    byId.set(item.session_id, item)
  }

  return [...byId.values()].sort((a, b) => {
    if (b.delivered_at !== a.delivered_at) {
      return b.delivered_at - a.delivered_at
    }

    const rankA = state.knownOrder.get(a.session_id) ?? Number.MAX_SAFE_INTEGER
    const rankB = state.knownOrder.get(b.session_id) ?? Number.MAX_SAFE_INTEGER

    if (rankA !== rankB) {
      return rankA - rankB
    }

    return a.session_id.localeCompare(b.session_id)
  })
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
  // Global: a cron result belongs to no open chat. Fires only while Hermes is
  // in the background; a click lands on the Inbox page via the activate path.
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
  // Retire settled fences once a list fetched AFTER the settle completed lands.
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
  const combined = injected.length > 0 ? mergeItemsChronologically(filtered, injected) : filtered
  const items = combined.map(item => applyPendingWriteOverlay(item, fetchSeq))

  const baseUnread = response.unread_count ?? rawItems.filter(item => item.unread).length
  const unreadCount = baseUnread + settledDelta + unsettledDelta + computePendingUnreadDelta(rawById)

  const finished = items.filter(item => !item.running)

  if (state.seenFinished) {
    const seenFinished = state.seenFinished

    // The first routine result to land in an Inbox that had none (one alerting window counts it).
    if (announces && seenFinished.size === 0 && finished.length > 0) {
      recordIaAction('ia.first_result.proactive', 'state')
    }

    announce(finished.filter(item => item.unread && !seenFinished.has(item.session_id)))
  }

  state.seenFinished = new Set([...(state.seenFinished ?? []), ...finished.map(item => item.session_id)])
  $inboxItems.set(items)
  $inboxUnreadCount.set(Math.max(0, unreadCount))
  $inboxAvailable.set(true)
  $inboxLoaded.set(true)
  $inboxLoadError.set(false)
}

async function fetchOnce(): Promise<void> {
  const { connectionId, profile, scope } = currentScope()

  enterScope(scope)
  const fetchSeq = state.mutationSeq

  try {
    const response = await requestGatewayForAgent<InboxListResponse>(connectionId, profile, 'inbox.list', {
      limit: INBOX_LIST_LIMIT
    })

    if (isLive(scope)) {
      commit(response, fetchSeq)
    }
  } catch (error) {
    if (!isLive(scope)) {
      return
    }

    if (isMissingRpcMethod(error)) {
      $inboxAvailable.set(false)
      $inboxItems.set([])
      $inboxUnreadCount.set(0)
    } else if (!$inboxLoaded.get()) {
      $inboxLoadError.set(true)
    }
    // After a landed list a failure is transient: keep it; the next tick retries.
  }
}

/** Fetch the active scope's inbox. Coalesced: calls during an in-flight fetch
 *  collapse into ONE follow-up fetch, so a burst of change ticks costs two
 *  requests at most. */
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

/** Mark one run read (or unread): paint now, write `inbox.read`, roll back if
 *  the backend refuses. No-op when the row is unknown or already in that state. */
export async function markInboxItemRead(sessionId: string, read = true): Promise<void> {
  const { connectionId, profile, scope } = currentScope()

  if (state.scope !== scope || !paintUnread(sessionId, !read)) {
    return
  }

  const startSeq = ++state.mutationSeq
  state.pendingWrites.set(sessionId, { inFlight: true, seq: startSeq, unread: !read })

  try {
    await requestGatewayForAgent<InboxReadResponse>(connectionId, profile, 'inbox.read', {
      read,
      session_id: sessionId
    })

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

/** Mark every currently unread item in the Inbox as read in a single atomic
 *  `inbox.read_all` RPC, falling back to per-item `inbox.read` on older backends
 *  that answer `-32601`. Rolls back optimistically painted state on error. */
export async function markAllInboxRead(): Promise<InboxReadAllResult> {
  const { connectionId, profile, scope } = currentScope()

  if (state.scope !== scope) {
    return { unreadCount: $inboxUnreadCount.get(), updatedIds: [] }
  }

  const items = $inboxItems.get()
  const unreadIds = items.filter(item => item.unread).map(item => item.session_id)

  if (unreadIds.length === 0) {
    return { unreadCount: $inboxUnreadCount.get(), updatedIds: [] }
  }

  const unreadSet = new Set(unreadIds)
  const previousUnreadCount = $inboxUnreadCount.get()
  const startSeq = ++state.mutationSeq

  for (const id of unreadIds) {
    state.pendingWrites.set(id, { inFlight: true, seq: startSeq, unread: false })
  }

  $inboxItems.set(items.map(item => (unreadSet.has(item.session_id) ? { ...item, unread: false } : item)))
  $inboxUnreadCount.set(Math.max(0, previousUnreadCount - unreadIds.length))

  try {
    let response: InboxReadAllResponse

    try {
      response = await requestGatewayForAgent<InboxReadAllResponse>(connectionId, profile, 'inbox.read_all', {})
    } catch (error) {
      if (!isMissingRpcMethod(error)) {
        throw error
      }

      // Older backend without `inbox.read_all`: preserve Mark all read via `inbox.read`.
      await Promise.all(
        unreadIds.map(sessionId =>
          requestGatewayForAgent<InboxReadResponse>(connectionId, profile, 'inbox.read', {
            read: true,
            session_id: sessionId
          })
        )
      )
      response = { unread_count: Math.max(0, previousUnreadCount - unreadIds.length), updated_ids: unreadIds }
    }

    if (!isLive(scope)) {
      return { unreadCount: 0, updatedIds: [] }
    }

    const doneSeq = ++state.mutationSeq

    for (const id of unreadIds) {
      const entry = state.pendingWrites.get(id)

      if (entry && entry.seq === startSeq) {
        state.pendingWrites.set(id, { inFlight: false, seq: doneSeq, unread: false })
      }
    }

    if (typeof response.unread_count === 'number') {
      $inboxUnreadCount.set(Math.max(0, response.unread_count))
    }

    return {
      unreadCount: $inboxUnreadCount.get(),
      updatedIds: response.updated_ids?.length ? response.updated_ids : unreadIds
    }
  } catch (error) {
    if (!isLive(scope)) {
      return { unreadCount: 0, updatedIds: [] }
    }

    const rollbackIds = new Set<string>()

    for (const id of unreadIds) {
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

    throw error
  }
}

/** Restore unread state for a batch of items (Undo for `markAllInboxRead`). */
export async function markInboxItemsUnread(sessionIds: string[]): Promise<void> {
  await Promise.all(sessionIds.map(sessionId => markInboxItemRead(sessionId, false)))
}

/** Clear/settle a single finished Inbox item (`inbox.settle`). Paints removal
 *  optimistically, fences stale `inbox.list` polls, hides settle controls cleanly
 *  on `-32601`, and rolls back on failure. */
export async function settleInboxItem(sessionId: string): Promise<InboxSettleResult> {
  const { connectionId, profile, scope } = currentScope()

  if (state.scope !== scope) {
    return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
  }

  const items = $inboxItems.get()
  const target = items.find(item => item.session_id === sessionId)

  if (!target || target.running) {
    return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
  }

  const startSeq = ++state.mutationSeq
  state.pendingWrites.delete(sessionId)
  state.pendingUnsettled.delete(sessionId)
  state.pendingSettled.set(sessionId, { inFlight: true, seq: startSeq })

  $inboxItems.set(items.filter(item => item.session_id !== sessionId))

  if (target.unread) {
    $inboxUnreadCount.set(Math.max(0, $inboxUnreadCount.get() - 1))
  }

  const rollback = () => {
    const entry = state.pendingSettled.get(sessionId)

    if (!entry || entry.seq !== startSeq) {
      return
    }

    state.pendingSettled.delete(sessionId)
    $inboxItems.set(mergeItemsChronologically($inboxItems.get(), [target]))

    if (target.unread) {
      $inboxUnreadCount.set($inboxUnreadCount.get() + 1)
    }
  }

  try {
    const response = await requestGatewayForAgent<InboxSettleResponse>(connectionId, profile, 'inbox.settle', {
      session_id: sessionId
    })

    if (!isLive(scope)) {
      return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
    }

    const settledIds = response.settled_ids ?? [sessionId]
    const previousUnreadIds = response.previous_unread_ids ?? (target.unread ? [sessionId] : [])

    if (!settledIds.includes(sessionId)) {
      // Backend skipped settling (e.g. continued chat mid-turn). Restore the row cleanly.
      rollback()

      return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
    }

    const entry = state.pendingSettled.get(sessionId)

    if (entry && entry.seq === startSeq) {
      state.pendingSettled.set(sessionId, { inFlight: false, seq: ++state.mutationSeq })
    }

    if (typeof response.unread_count === 'number') {
      $inboxUnreadCount.set(Math.max(0, response.unread_count))
    }

    return { previousUnreadIds, settledIds, settledItems: [target], unsupported: false }
  } catch (error) {
    if (!isLive(scope)) {
      return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
    }

    rollback()

    if (isMissingRpcMethod(error)) {
      $inboxSettleAvailable.set(false)

      return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: true }
    }

    throw error
  }
}

/** Clear/settle all read, finished Inbox items in one atomic `inbox.settle({ mode: 'read' })`
 *  RPC. Skips running items locally and reconciles any mid-turn continued chats the
 *  backend declined to settle. */
export async function clearReadInboxItems(): Promise<InboxSettleResult> {
  const { connectionId, profile, scope } = currentScope()

  if (state.scope !== scope) {
    return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
  }

  const items = $inboxItems.get()
  const candidates = items.filter(item => !item.unread && !item.running)

  if (candidates.length === 0) {
    return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
  }

  const candidateIds = new Set(candidates.map(item => item.session_id))
  const startSeq = ++state.mutationSeq

  for (const candidate of candidates) {
    state.pendingWrites.delete(candidate.session_id)
    state.pendingUnsettled.delete(candidate.session_id)
    state.pendingSettled.set(candidate.session_id, { inFlight: true, seq: startSeq })
  }

  $inboxItems.set(items.filter(item => !candidateIds.has(item.session_id)))

  const restoreItems = (toRestore: InboxItem[]) => {
    const owned = toRestore.filter(item => state.pendingSettled.get(item.session_id)?.seq === startSeq)

    for (const item of owned) {
      state.pendingSettled.delete(item.session_id)
    }

    if (owned.length > 0) {
      $inboxItems.set(mergeItemsChronologically($inboxItems.get(), owned))
    }
  }

  try {
    const response = await requestGatewayForAgent<InboxSettleResponse>(connectionId, profile, 'inbox.settle', {
      mode: 'read'
    })

    if (!isLive(scope)) {
      return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
    }

    const settledIds = response.settled_ids ?? []
    const settledSet = new Set(settledIds)
    const skipped = candidates.filter(candidate => !settledSet.has(candidate.session_id))
    const settledItems = candidates.filter(candidate => settledSet.has(candidate.session_id))

    if (skipped.length > 0) {
      restoreItems(skipped)
    }

    const doneSeq = ++state.mutationSeq

    for (const id of settledSet) {
      const entry = state.pendingSettled.get(id)

      if (!entry || entry.seq === startSeq) {
        state.pendingSettled.set(id, { inFlight: false, seq: doneSeq })
      }
    }

    // Ensure any additional read items settled server-side are also removed locally.
    if (settledSet.size > 0) {
      $inboxItems.set($inboxItems.get().filter(item => !settledSet.has(item.session_id)))
    }

    if (typeof response.unread_count === 'number') {
      $inboxUnreadCount.set(Math.max(0, response.unread_count))
    }

    return {
      previousUnreadIds: response.previous_unread_ids ?? [],
      settledIds,
      settledItems,
      unsupported: false
    }
  } catch (error) {
    if (!isLive(scope)) {
      return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: false }
    }

    restoreItems(candidates)

    if (isMissingRpcMethod(error)) {
      $inboxSettleAvailable.set(false)

      return { previousUnreadIds: [], settledIds: [], settledItems: [], unsupported: true }
    }

    throw error
  }
}

/** Undo clearing/settling one or more Inbox items (`inbox.unsettle`), restoring
 *  their prior unread state when provided. */
export async function unsettleInboxItems(
  sessionIds: string[],
  restoreUnreadIds: string[] = [],
  optimisticItems: InboxItem[] = []
): Promise<InboxUnsettleResult> {
  const { connectionId, profile, scope } = currentScope()

  if (state.scope !== scope || sessionIds.length === 0) {
    return { unsettledIds: [], unsupported: false }
  }

  const restoreUnreadSet = new Set(restoreUnreadIds)
  const startSeq = ++state.mutationSeq

  for (const id of sessionIds) {
    state.pendingSettled.delete(id)
  }

  const restoredSnapshots = optimisticItems.map(item => ({
    ...item,
    unread: restoreUnreadSet.has(item.session_id)
  }))

  const existingIds = new Set($inboxItems.get().map(item => item.session_id))
  const newlyRestored = restoredSnapshots.filter(item => !existingIds.has(item.session_id))

  if (newlyRestored.length > 0) {
    for (const item of newlyRestored) {
      state.pendingUnsettled.set(item.session_id, { inFlight: true, item, seq: startSeq })
    }

    $inboxItems.set(mergeItemsChronologically($inboxItems.get(), newlyRestored))
    const addedUnread = newlyRestored.filter(item => item.unread).length

    if (addedUnread > 0) {
      $inboxUnreadCount.set($inboxUnreadCount.get() + addedUnread)
    }
  }

  const rollback = () => {
    const ownedIds = new Set(
      newlyRestored.filter(item => state.pendingUnsettled.get(item.session_id)?.seq === startSeq).map(i => i.session_id)
    )

    if (ownedIds.size === 0) {
      return
    }

    let removedUnread = 0

    for (const id of ownedIds) {
      const entry = state.pendingUnsettled.get(id)

      if (entry?.item.unread) {
        removedUnread += 1
      }

      state.pendingUnsettled.delete(id)
    }

    $inboxItems.set($inboxItems.get().filter(item => !ownedIds.has(item.session_id)))

    if (removedUnread > 0) {
      $inboxUnreadCount.set(Math.max(0, $inboxUnreadCount.get() - removedUnread))
    }
  }

  try {
    const params: { session_ids: string[]; restore_unread_ids?: string[] } = { session_ids: sessionIds }

    if (restoreUnreadIds.length > 0) {
      params.restore_unread_ids = restoreUnreadIds
    }

    const response = await requestGatewayForAgent<InboxUnsettleResponse>(connectionId, profile, 'inbox.unsettle', params)

    if (!isLive(scope)) {
      return { unsettledIds: [], unsupported: false }
    }

    const doneSeq = ++state.mutationSeq

    for (const item of newlyRestored) {
      const entry = state.pendingUnsettled.get(item.session_id)

      if (entry && entry.seq === startSeq) {
        state.pendingUnsettled.set(item.session_id, { ...entry, inFlight: false, seq: doneSeq })
      }
    }

    if (typeof response.unread_count === 'number') {
      $inboxUnreadCount.set(Math.max(0, response.unread_count))
    }

    if (newlyRestored.length === 0) {
      void refreshInbox()
    }

    return { unsettledIds: response.unsettled_ids ?? sessionIds, unsupported: false }
  } catch (error) {
    if (!isLive(scope)) {
      return { unsettledIds: [], unsupported: false }
    }

    rollback()

    if (isMissingRpcMethod(error)) {
      $inboxSettleAvailable.set(false)

      return { unsettledIds: [], unsupported: true }
    }

    throw error
  }
}

/** Keep the inbox live for the window's life: refetch on gateway open and on
 *  scope change, on each (coalesced) `sessions.changed` tick, and on a slow
 *  poll only while the backend cannot push change events. Call once at boot
 *  from each full-shell window; `announce` only in the one that owns alerts. */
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
    const notice = sessionsChangeNoticeForTick(tick)

    if (!sessionsNoticeMatchesOwner(notice, scope.connectionId, scope.profile)) {
      return
    }

    // Only skip a positively identified unrelated edit. New filings and
    // compression tips can have opaque IDs, and continued runs look like chats.
    const profile = normalizeChangeProfile(scope.profile)
    const relevant = notice.changes?.some(change => {
      if (change.profile !== profile) {
        return false
      }
      if (change.fullRefresh || change.treeChanged || change.deletedIds?.length || !change.sessionIds?.length) {
        return true
      }
      return change.sessionIds.some(id =>
        state.pendingWrites.has(id) || state.pendingSettled.has(id) || state.pendingUnsettled.has(id) ||
        state.seenFinished?.has(id) ||
        $inboxItems.get().some(item => item.session_id === id) ||
        !$sessions.get().some(row => row.id === id && row.source && row.source !== 'cron' &&
          normalizeChangeProfile(row.profile) === profile &&
          changeNoticeConnectionMatches(row.connection_id, scope.connectionId))
      )
    })
    if (relevant === false && $inboxLoaded.get()) {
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
    // Drop the old scope's cache now, socket open or not: an in-flight reply
    // for it then fails the scope check instead of painting or announcing.
    enterScope(currentScope().scope)
    syncPoll()
    refreshIfOpen()
  }

  const unsubscribers = [
    $gatewayState.listen(onScopeOrState),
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

/** @internal Tests: forget scope, baseline and in-flight bookkeeping. */
export function _resetInboxForTests(): void {
  state = emptyScopeState()
  inFlight = null
  rerunRequested = false
  announces = true
  $inboxItems.set([])
  $inboxUnreadCount.set(0)
  $inboxAvailable.set(false)
  $inboxSettleAvailable.set(true)
  $inboxLoaded.set(false)
  $inboxLoadError.set(false)
}
