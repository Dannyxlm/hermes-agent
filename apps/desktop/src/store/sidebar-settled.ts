import { backendScopeKey } from '@hermes/shared'
import { atom } from 'nanostores'

import { $apiRequestScope } from '@/api/client'
import {
  listSettledSessions,
  type SessionSettleResponse,
  setSessionSettleAfterRun,
  setSessionSettled
} from '@/api/sessions'
import type { SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import { translateNow } from '@/i18n'
import { isMessagingSource, normalizeSessionSource } from '@/lib/session-source'
import type { SessionInfo } from '@/types/hermes'

import { changeNoticeConnectionMatches, normalizeChangeProfile } from './change-notice-keys'
import { nextDeltaFenceTick, recordDeltaRefreshCommit } from './delta-refresh-watermarks'
import { requestGatewayForAgent } from './gateway'
import { $pinnedSessionIds, $sidebarShowSettled } from './layout'
import { dismissNotification, notify, notifyError } from './notifications'
import {
  $selectedStoredSessionId,
  $sessions,
  markSessionRead,
  sessionMatchesStoredId,
  sessionPinId,
  setCronSessions,
  setMessagingSessions,
  setSessions
} from './session'
import { $sessionDotStateById, hasLiveTurn, showsRunningArc } from './session-dot-state'
import { clearOptimisticSettled, markOptimisticSettled, tombstoneRowIds } from './session-removal'
import { type SessionOwnerRoute, sessionOwnerRouteFromRow } from './session-request-router'
import { ackStoredSessionId } from './session-unread'
import {
  $projectSettledCounts,
  $settledCountsByOwner,
  adjustOwnerSettledCount,
  adjustProjectSettledCount,
  ownerSettledKey,
  projectSettledKey,
  recordProjectSettledCount,
  recordSettledCountsFromList,
  settledCountForOwner
} from './settled-counts'

export {
  $projectSettledCounts,
  $settledCountsByOwner,
  adjustOwnerSettledCount,
  adjustProjectSettledCount,
  ownerSettledKey,
  projectSettledKey,
  recordProjectSettledCount,
  recordSettledCountsFromList,
  settledCountForOwner
}

export const SETTLED_PAGE_SIZE = 25
export const SETTLED_UNDO_TOAST_MS = 6_000
const SETTLED_UNDO_KEYBIND_WINDOW_MS = 15_000
const PROJECT_SETTLED_TIMEOUT_MS = 20_000

export interface SettledSlice {
  sessions: SessionInfo[]
  loading: boolean
  loaded: boolean
  hasMore: boolean
  nextCursor: null | string
  total?: number
  error: null | string
}

function emptySettledSlice(): SettledSlice {
  return {
    error: null,
    hasMore: false,
    loaded: false,
    loading: false,
    nextCursor: null,
    sessions: []
  }
}

export interface SettleAdvanceHandlers {
  openSession: (sessionId: string, row?: SessionInfo) => void
  startFreshDraft: () => void
}

export interface SettleSessionOptions {
  advanceIfOpen?: boolean
  cascadeChildren?: boolean
  onAdvanceToSession?: (sessionId: string, row?: SessionInfo) => void
  onStartFreshDraft?: () => void
  projectId?: null | string
  siblingRows?: readonly SessionInfo[]
  whenDone?: boolean
}

export interface UnsettleSessionOptions {
  cascadedTargets?: readonly string[]
  crossProfileTargets?: readonly { profile: string; session_id: string }[]
  projectId?: null | string
  restorePinned?: boolean
  restoreUnread?: boolean
  selectAfter?: boolean
}

export interface SettleSessionResult {
  armed?: boolean
  cascadedTargets?: string[]
  crossProfileTargets?: Array<{ profile: string; session_id: string }>
  ok: boolean
  previousPinned?: boolean
  previousUnread?: boolean
  reason?: 'already_settled' | 'bot_chat_protected' | 'error' | 'pending_human_input' | 'session_busy'
}

export interface BatchSettleResult {
  settledCount: number
  skippedCount: number
}

interface PendingSettleUndo {
  expiresAt: number
  toastId: null | string
  undo: () => Promise<void>
}

/** Active scope's flat settled shelf rows, lazily loaded ONLY on expand. */
export const $settledSessions = atom<SessionInfo[]>([])
/** Active scope's flat settled slice metadata (loading, keyset cursor, hasMore). */
export const $settledSliceState = atom<SettledSlice>(emptySettledSlice())
/** Per-project settled slices keyed by `projectSettledKey(connectionId, profile, projectId)`. */
export const $projectSettledSlices = atom<Record<string, SettledSlice>>({})
/** Whether the flat global `Settled (N)` shelf is currently expanded (collapsed by default). */
export const $flatSettledExpanded = atom(false)

let settledGeneration = 0
let loadingScope: null | string = null
let advanceHandlers: null | SettleAdvanceHandlers = null
let lastUndoEntry: null | PendingSettleUndo = null
const projectSettledInFlight = new Map<string, Promise<void>>()

export function registerSettleAdvanceHandlers(handlers: null | SettleAdvanceHandlers): () => void {
  advanceHandlers = handlers

  return () => {
    if (advanceHandlers === handlers) {
      advanceHandlers = null
    }
  }
}

function settledScopeKey(): string {
  const { connectionId, profile } = $apiRequestScope.get()

  return backendScopeKey(connectionId, profile)
}

function rowOwner(row: Pick<SessionInfo, 'connection_id' | 'profile'>): { connectionId: null | string; profile: string } {
  return {
    connectionId: row.connection_id?.trim() || null,
    profile: normalizeChangeProfile(row.profile)
  }
}

function rowMatchesOwner(
  row: Pick<SessionInfo, 'connection_id' | 'profile'>,
  owner: { connectionId: null | string; profile: string }
): boolean {
  return (
    normalizeChangeProfile(row.profile) === normalizeChangeProfile(owner.profile) &&
    changeNoticeConnectionMatches(row.connection_id ?? null, owner.connectionId)
  )
}

function settledIdentity(row: Pick<SessionInfo, 'connection_id' | 'id' | 'profile'>): string {
  return `${row.connection_id || ''}\u0000${normalizeChangeProfile(row.profile)}\u0000${row.id}`
}

function deriveSettledCursor(rows: readonly SessionInfo[]): null | string {
  const last = rows.at(-1)

  if (!last) {
    return null
  }

  const ts = last.settled_at ?? last.last_active ?? last.started_at ?? 0

  return `${ts}:${last.id}`
}

function sortSettledRows(rows: SessionInfo[]): SessionInfo[] {
  return [...rows].sort((a, b) => {
    const ta = Number(a.settled_at ?? a.last_active ?? a.started_at ?? 0)
    const tb = Number(b.settled_at ?? b.last_active ?? b.started_at ?? 0)

    if (tb !== ta) {
      return tb - ta
    }

    return b.id.localeCompare(a.id)
  })
}

function dedupeSettledRows(existing: readonly SessionInfo[], incoming: readonly SessionInfo[]): SessionInfo[] {
  const byKey = new Map<string, SessionInfo>()

  for (const row of existing) {
    byKey.set(settledIdentity(row), row)
  }

  for (const row of incoming) {
    byKey.set(settledIdentity(row), row)
  }

  return sortSettledRows([...byKey.values()])
}

export function totalSettledCount(): number {
  const counts = $settledCountsByOwner.get()
  let sum = 0

  for (const value of Object.values(counts)) {
    sum += value
  }

  return Math.max(sum, $settledSessions.get().length)
}

function applyLoadedSettledPage(
  page: Awaited<ReturnType<typeof listSettledSessions>>,
  ctx: {
    ambientProfile: null | string
    connectionId: null | string
    fetchStartedAt: number
    reset: boolean
    targetProfile: string
  }
): void {
  // Safety net: an older backend ignoring `settled=only` would echo active rows.
  const incoming = (page.sessions ?? []).filter(row => row.settled === true && !row.archived)
  const merged = ctx.reset ? sortSettledRows(incoming) : dedupeSettledRows($settledSessions.get(), incoming)
  const serverCursor = page.next_settled_cursor ?? page.next_cursor ?? page.settled_cursor ?? null
  const hasMore = computeSettledHasMore(serverCursor, page.total, merged.length, incoming.length)
  const nextCursor = hasMore ? (serverCursor ?? deriveSettledCursor(merged)) : null

  $settledSessions.set(merged)
  $settledSliceState.set({
    error: null,
    hasMore,
    loaded: true,
    loading: false,
    nextCursor,
    sessions: merged,
    total: typeof page.total === 'number' ? page.total : undefined
  })

  recordSettledCountsFromList({
    connectionId: ctx.connectionId,
    profile: ctx.targetProfile === 'all' ? ctx.ambientProfile : ctx.targetProfile,
    settledCount: typeof page.total === 'number' ? page.total : page.settled_count,
    settledCountsByProfile: page.settled_counts_by_profile
  })

  recordDeltaRefreshCommit({
    connectionId: ctx.connectionId,
    excludedConnections: page.uncovered_connections ?? [],
    excludedProfiles: (page.errors ?? []).map(err => err.profile).filter(Boolean),
    kind: 'all',
    startedAt: ctx.fetchStartedAt,
    target: 'settled'
  })
}

function computeSettledHasMore(
  serverCursor: null | string,
  total: number | undefined,
  mergedLength: number,
  incomingLength: number
): boolean {
  if (serverCursor !== null) {
    return incomingLength > 0
  }

  if (typeof total === 'number') {
    return mergedLength < total && incomingLength > 0
  }

  return incomingLength >= SETTLED_PAGE_SIZE
}

/** Lazy keyset-paginated load for the flat/global Settled shelf (`settled=only&order=settled`). */
export async function loadSettledSessions(options: { profile?: 'all' | (string & {}); reset?: boolean } = {}): Promise<void> {
  const scope = settledScopeKey()
  const prev = $settledSliceState.get()

  if (prev.loading && loadingScope === scope && !options.reset) {
    return
  }

  const reset = Boolean(options.reset || !prev.loaded)
  const cursor = reset ? undefined : (prev.nextCursor ?? undefined)

  if (!reset && !prev.hasMore) {
    return
  }

  const generation = ++settledGeneration
  const { connectionId, profile: ambientProfile } = $apiRequestScope.get()
  const targetProfile = options.profile ?? 'all'
  const fetchStartedAt = nextDeltaFenceTick()
  loadingScope = scope

  $settledSliceState.set({ ...prev, error: null, loading: true })

  try {
    const page = await listSettledSessions({
      cursor,
      limit: SETTLED_PAGE_SIZE,
      profile: targetProfile
    })

    if (generation !== settledGeneration || settledScopeKey() !== scope) {
      return
    }

    applyLoadedSettledPage(page, { ambientProfile, connectionId, fetchStartedAt, reset, targetProfile })
  } catch (error) {
    if (generation === settledGeneration && settledScopeKey() === scope) {
      $settledSliceState.set({
        ...$settledSliceState.get(),
        error: error instanceof Error ? error.message : String(error),
        loading: false
      })
    }
  }
}

function flattenSettledTreeNode(
  node: SidebarProjectTree | null | undefined,
  owner: { connectionId: null | string; profile: string }
): SessionInfo[] {
  if (!node) {
    return []
  }

  const out: SessionInfo[] = []
  const seen = new Set<string>()

  const pushRow = (row: SessionInfo) => {
    if (!row?.id || seen.has(row.id) || row.archived) {
      return
    }

    // Only accept rows marked settled=true (protects against older backends ignoring `settled=only`).
    if (row.settled !== true) {
      return
    }

    seen.add(row.id)
    out.push({
      ...row,
      ...(owner.connectionId && !row.connection_id ? { connection_id: owner.connectionId } : {}),
      profile: row.profile || owner.profile
    })
  }

  for (const repo of node.repos ?? []) {
    for (const group of repo.groups ?? []) {
      for (const row of group.sessions ?? []) {
        pushRow(row)
      }
    }
  }

  for (const row of node.previewSessions ?? []) {
    pushRow(row)
  }

  return sortSettledRows(out)
}

/** Lazy keyset-paginated load for one project's collapsed `Settled (N)` shelf via `projects.project_sessions`. */
export function loadProjectSettledSessions(
  owner: { connectionId: null | string; profile: string },
  projectId: string,
  options: { reset?: boolean } = {}
): Promise<void> {
  const key = projectSettledKey(owner.connectionId, owner.profile, projectId)
  const existing = projectSettledInFlight.get(key)

  if (existing && !options.reset) {
    return existing
  }

  const prev = $projectSettledSlices.get()[key] ?? emptySettledSlice()
  const reset = Boolean(options.reset || !prev.loaded)

  if (!reset && !prev.hasMore) {
    return Promise.resolve()
  }

  const cursor = reset ? undefined : (prev.nextCursor ?? undefined)
  $projectSettledSlices.set({
    ...$projectSettledSlices.get(),
    [key]: { ...prev, error: null, loading: true }
  })

  const job: Promise<void> = (async () => {
    try {
      const payload = await requestGatewayForAgent<{
        has_more?: boolean
        next_cursor?: null | string
        project?: (SidebarProjectTree & { settled_count?: number; settledCount?: number }) | null
        sessions?: SessionInfo[]
      }>(
        owner.connectionId,
        owner.profile,
        'projects.project_sessions',
        {
          limit: SETTLED_PAGE_SIZE,
          profile: owner.profile,
          project_id: projectId,
          settled: 'only',
          ...(cursor ? { cursor } : {})
        },
        PROJECT_SETTLED_TIMEOUT_MS
      )

      const node = payload?.project ?? null
      const rawRows = node
        ? flattenSettledTreeNode(node, owner)
        : sortSettledRows(
            (payload?.sessions ?? [])
              .filter(row => row.settled === true && !row.archived)
              .map(row => ({
                ...row,
                ...(owner.connectionId && !row.connection_id ? { connection_id: owner.connectionId } : {}),
                profile: row.profile || owner.profile
              }))
          )
      const current = $projectSettledSlices.get()[key] ?? emptySettledSlice()
      const merged = reset ? rawRows : dedupeSettledRows(current.sessions, rawRows)
      const hasMore = Boolean(node?.hasMore ?? payload?.has_more ?? false) && rawRows.length > 0
      const nextCursor = hasMore ? (node?.nextCursor ?? payload?.next_cursor ?? deriveSettledCursor(merged)) : null
      const reportedCount = node?.settledCount ?? node?.settled_count

      if (typeof reportedCount === 'number' && Number.isFinite(reportedCount)) {
        recordProjectSettledCount(owner, projectId, reportedCount)
      }

      $projectSettledSlices.set({
        ...$projectSettledSlices.get(),
        [key]: {
          error: null,
          hasMore,
          loaded: true,
          loading: false,
          nextCursor,
          sessions: merged,
          total: typeof reportedCount === 'number' ? reportedCount : undefined
        }
      })
    } catch (error) {
      const current = $projectSettledSlices.get()[key] ?? emptySettledSlice()
      $projectSettledSlices.set({
        ...$projectSettledSlices.get(),
        [key]: {
          ...current,
          error: error instanceof Error ? error.message : String(error),
          loading: false
        }
      })
    }
  })()

  projectSettledInFlight.set(key, job)
  void job.finally(() => {
    if (projectSettledInFlight.get(key) === job) {
      projectSettledInFlight.delete(key)
    }
  })

  return job
}

/** Pick the next active sibling when settling the currently open chat (`settleAndAdvance`). */
export function pickNextActiveSibling(
  target: Pick<SessionInfo, '_lineage_ids' | '_lineage_root_id' | 'id'>,
  siblingRows: readonly SessionInfo[]
): null | SessionInfo {
  const active = siblingRows.filter(
    row =>
      !row.archived &&
      !row.provisional &&
      !row.hidden &&
      (!row.settled || sessionMatchesStoredId(row, target.id))
  )
  const index = active.findIndex(row => sessionMatchesStoredId(row, target.id))

  if (index === -1) {
    return active.find(row => !row.settled && !sessionMatchesStoredId(row, target.id)) ?? null
  }

  for (let i = index + 1; i < active.length; i += 1) {
    if (!active[i].settled) {
      return active[i]
    }
  }

  for (let i = index - 1; i >= 0; i -= 1) {
    if (!active[i].settled) {
      return active[i]
    }
  }

  return null
}

function patchRowFlagInActiveSlices(
  rowId: string,
  owner: { connectionId: null | string; profile: string },
  patch: Partial<SessionInfo>
): void {
  const apply = (prev: SessionInfo[]): SessionInfo[] => {
    let changed = false
    const next = prev.map(item => {
      if (sessionMatchesStoredId(item, rowId) && rowMatchesOwner(item, owner)) {
        changed = true

        return { ...item, ...patch }
      }

      return item
    })

    return changed ? next : prev
  }

  setSessions(apply)
  setMessagingSessions(apply)
  setCronSessions(apply)
}

function dropRowFromActiveSlices(rowId: string, owner: { connectionId: null | string; profile: string }): void {
  const keep = (prev: SessionInfo[]) => {
    const next = prev.filter(item => !(sessionMatchesStoredId(item, rowId) && rowMatchesOwner(item, owner)))

    return next.length === prev.length ? prev : next
  }

  setSessions(keep)
  setMessagingSessions(keep)
  setCronSessions(keep)
}

function restoreRowToActiveSlice(row: SessionInfo): void {
  const source = normalizeSessionSource(row.source ?? '')
  const target = isMessagingSource(source) ? setMessagingSessions : source === 'cron' ? setCronSessions : setSessions

  target(prev => [row, ...prev.filter(existing => !sessionMatchesStoredId(existing, row.id))])
}

function upsertInLoadedSettledSlices(row: SessionInfo, projectId?: null | string): void {
  if ($settledSliceState.get().loaded) {
    const next = dedupeSettledRows($settledSessions.get(), [row])
    $settledSessions.set(next)
    $settledSliceState.set({ ...$settledSliceState.get(), sessions: next })
  }

  if (projectId) {
    const owner = rowOwner(row)
    const key = projectSettledKey(owner.connectionId, owner.profile, projectId)
    const slices = $projectSettledSlices.get()
    const slice = slices[key]

    if (slice?.loaded) {
      const next = dedupeSettledRows(slice.sessions, [row])
      $projectSettledSlices.set({
        ...slices,
        [key]: { ...slice, sessions: next }
      })
    }
  }
}

/** Remove a session from every loaded settled slice (called on unsettle, archive, or delete). */
export function removeSessionFromSettledSlices(
  owner: { connectionId: null | string; profile: string },
  sessionId: string
): boolean {
  let removed = false
  const prevFlat = $settledSessions.get()
  const nextFlat = prevFlat.filter(row => !(sessionMatchesStoredId(row, sessionId) && rowMatchesOwner(row, owner)))

  if (nextFlat.length !== prevFlat.length) {
    removed = true
    $settledSessions.set(nextFlat)
    $settledSliceState.set({ ...$settledSliceState.get(), sessions: nextFlat })
  }

  const slices = $projectSettledSlices.get()
  let projectChanged = false
  const nextSlices: Record<string, SettledSlice> = { ...slices }

  for (const [key, slice] of Object.entries(slices)) {
    const kept = slice.sessions.filter(row => !(sessionMatchesStoredId(row, sessionId) && rowMatchesOwner(row, owner)))

    if (kept.length !== slice.sessions.length) {
      removed = true
      projectChanged = true
      nextSlices[key] = { ...slice, sessions: kept }
    }
  }

  if (projectChanged) {
    $projectSettledSlices.set(nextSlices)
  }

  return removed
}

/** Reconcile a single-row delta update (`session-delta-patch.ts`) against settled slices and counts. */
export function reconcileSettledRowFromDelta(
  owner: { connectionId: null | string; profile: string },
  row: SessionInfo,
  existing: SessionInfo | undefined
): boolean {
  if (row.settled && !row.archived) {
    const alreadyInFlat = $settledSessions.get().some(item => sessionMatchesStoredId(item, row.id) && rowMatchesOwner(item, owner))

    if (!existing?.settled && !alreadyInFlat) {
      adjustOwnerSettledCount(owner, 1)
    }

    if ($settledSliceState.get().loaded) {
      upsertInLoadedSettledSlices(row, row.project_id ?? undefined)
    }

    return true
  }

  // Row is active again (auto-unsettled or explicit unsettle) or archived: release any settle fence.
  clearOptimisticSettled(tombstoneRowIds(row))
  const removed = removeSessionFromSettledSlices(owner, row.id)

  if (removed) {
    adjustOwnerSettledCount(owner, -1)
  }

  return removed
}

function setPendingUndo(undo: () => Promise<void>, toastId: null | string): void {
  if (lastUndoEntry?.toastId && lastUndoEntry.toastId !== toastId) {
    dismissNotification(lastUndoEntry.toastId)
  }

  lastUndoEntry = {
    expiresAt: Date.now() + SETTLED_UNDO_KEYBIND_WINDOW_MS,
    toastId,
    undo
  }
}

export function hasPendingSettleUndo(): boolean {
  if (!lastUndoEntry) {
    return false
  }

  if (Date.now() > lastUndoEntry.expiresAt) {
    lastUndoEntry = null

    return false
  }

  return true
}

export function clearPendingSettleUndo(): void {
  lastUndoEntry = null
}

/** Trigger Undo for the most recent settle action (wired to `Mod+Z` when no input is focused). */
export function undoLastSettle(): boolean {
  if (!hasPendingSettleUndo() || !lastUndoEntry) {
    return false
  }

  const entry = lastUndoEntry
  lastUndoEntry = null

  if (entry.toastId) {
    dismissNotification(entry.toastId)
  }

  void entry.undo().catch(error => notifyError(error, translateNow('settled.undoFailed')))

  return true
}

function classifySettleRefusal(error: unknown): SettleSessionResult['reason'] {
  const data = error && typeof error === 'object' ? (error as { data?: { reason?: unknown } }).data : undefined
  const reason = typeof data?.reason === 'string' ? data.reason : ''
  const msg = error instanceof Error ? error.message : String(error ?? '')

  if (reason === 'pending_human_input' || /pending_human_input|pending.*request|pending.*ask/i.test(msg)) {
    return 'pending_human_input'
  }

  if (reason === 'bot_chat_protected' || /bot_chat_protected/i.test(msg)) {
    return 'bot_chat_protected'
  }

  if (reason === 'session_busy' || /session_busy/i.test(msg)) {
    return 'session_busy'
  }

  return 'error'
}

/** Cancel an armed "Settle when done" flag on a running chat. */
export async function cancelSettleWhenDone(row: SessionInfo): Promise<boolean> {
  const owner = rowOwner(row)
  const ownerRoute = sessionOwnerRouteFromRow(row) ?? owner.profile

  patchRowFlagInActiveSlices(row.id, owner, { settle_after_run: false })

  try {
    await setSessionSettleAfterRun(row.id, false, ownerRoute)
    notify({ durationMs: 2_500, kind: 'info', message: translateNow('settled.canceledSettleWhenDone') })

    return true
  } catch (error) {
    patchRowFlagInActiveSlices(row.id, owner, { settle_after_run: true })
    notifyError(error, translateNow('settled.settleFailed'))

    return false
  }
}

interface OptimisticSettleContext {
  previousPinnedList: string[]
  rowIds: Array<null | string | undefined>
  settledRow: SessionInfo
  targetProjectId: null | string
  wasPinned: boolean
  wasSelected: boolean
  wasUnread: boolean
}

function notifySettleError(error: unknown): SettleSessionResult['reason'] {
  const reason = classifySettleRefusal(error)

  if (reason === 'pending_human_input') {
    notify({ durationMs: 4_500, kind: 'warning', message: translateNow('settled.pendingAskBlocked') })
  } else {
    notifyError(error, translateNow('settled.settleFailed'))
  }

  return reason
}

async function armSettleWhenDone(
  row: SessionInfo,
  owner: { connectionId: null | string; profile: string },
  ownerRoute: SessionOwnerRoute | string,
  options: SettleSessionOptions
): Promise<SettleSessionResult> {
  if (row.settle_after_run && !options.whenDone) {
    const canceled = await cancelSettleWhenDone(row)

    return { armed: false, ok: canceled }
  }

  patchRowFlagInActiveSlices(row.id, owner, { settle_after_run: true })

  try {
    const response = await setSessionSettled(row.id, true, ownerRoute, {
      cascadeChildren: options.cascadeChildren,
      whenDone: true
    })

    // If the turn finished just before the request landed, the backend settles immediately.
    if (response?.settled === true) {
      return finalizeImmediateSettleLocal(row, owner, ownerRoute, options, response, false, false)
    }

    const undoAction = async () => {
      await cancelSettleWhenDone(row)
    }
    const toastId = notify({
      action: {
        label: translateNow('settled.undo'),
        onClick: () => {
          clearPendingSettleUndo()
          void undoAction()
        }
      },
      durationMs: SETTLED_UNDO_TOAST_MS,
      kind: 'info',
      message: translateNow('settled.willSettleWhenDone')
    })
    setPendingUndo(undoAction, toastId)

    return { armed: true, ok: true }
  } catch (error) {
    patchRowFlagInActiveSlices(row.id, owner, { settle_after_run: false })

    return { ok: false, reason: notifySettleError(error) }
  }
}

function applyOptimisticSettle(
  row: SessionInfo,
  owner: { connectionId: null | string; profile: string },
  dotState: string,
  options: SettleSessionOptions
): OptimisticSettleContext {
  const selectedId = $selectedStoredSessionId.get()
  const wasSelected = Boolean(selectedId && sessionMatchesStoredId(row, selectedId))
  const nextSibling =
    options.advanceIfOpen && wasSelected ? pickNextActiveSibling(row, options.siblingRows ?? $sessions.get()) : null

  const previousPinnedList = $pinnedSessionIds.get()
  const pinId = sessionPinId(row)
  const wasPinned = Boolean(row.pinned) || previousPinnedList.includes(pinId) || previousPinnedList.includes(row.id)
  const wasUnread = Boolean(row.unread) || dotState === 'unread'
  const rowIds = tombstoneRowIds(row)
  const settledRow: SessionInfo = {
    ...row,
    pinned: false,
    settle_after_run: false,
    settled: true,
    settled_at: Date.now() / 1000,
    unread: false
  }
  const targetProjectId = options.projectId ?? (row.project_id && row.project_id.trim() ? row.project_id : null)

  markOptimisticSettled(rowIds)
  dropRowFromActiveSlices(row.id, owner)

  if (wasPinned) {
    $pinnedSessionIds.set(previousPinnedList.filter(id => id !== pinId && id !== row.id))
  }

  if (wasUnread) {
    markSessionRead(row.id)
    ackStoredSessionId(row.id)
  }

  adjustOwnerSettledCount(owner, 1)
  adjustProjectSettledCount(owner, targetProjectId, 1)
  upsertInLoadedSettledSlices(settledRow, targetProjectId)

  if (options.advanceIfOpen && wasSelected) {
    const openNext = options.onAdvanceToSession ?? advanceHandlers?.openSession
    const openDraft = options.onStartFreshDraft ?? advanceHandlers?.startFreshDraft

    if (nextSibling && openNext) {
      openNext(nextSibling.id, nextSibling)
    } else if (openDraft) {
      openDraft()
    }
  }

  return { previousPinnedList, rowIds, settledRow, targetProjectId, wasPinned, wasSelected, wasUnread }
}

function rollbackOptimisticSettle(
  row: SessionInfo,
  owner: { connectionId: null | string; profile: string },
  ctx: OptimisticSettleContext,
  error: unknown
): SettleSessionResult {
  clearOptimisticSettled(ctx.rowIds)
  removeSessionFromSettledSlices(owner, row.id)
  adjustOwnerSettledCount(owner, -1)
  adjustProjectSettledCount(owner, ctx.targetProjectId, -1)
  restoreRowToActiveSlice(row)

  if (ctx.wasPinned) {
    $pinnedSessionIds.set(ctx.previousPinnedList)
  }

  return { ok: false, reason: notifySettleError(error) }
}

function registerSettledUndoToast(
  ctx: OptimisticSettleContext,
  cascadedTargets: string[],
  crossProfileTargets: Array<{ profile: string; session_id: string }>,
  restorePinned: boolean
): void {
  const undoAction = async () => {
    await unsettleSession(ctx.settledRow, {
      cascadedTargets,
      crossProfileTargets,
      projectId: ctx.targetProjectId,
      restorePinned,
      restoreUnread: ctx.wasUnread,
      selectAfter: ctx.wasSelected
    })
  }
  const totalCascaded = cascadedTargets.length + crossProfileTargets.length
  const message =
    totalCascaded > 0
      ? translateNow('settled.settledWithWorkersToast', totalCascaded)
      : translateNow('settled.settledToast')
  const toastId = notify({
    action: {
      label: translateNow('settled.undo'),
      onClick: () => {
        clearPendingSettleUndo()
        void undoAction().catch(err => notifyError(err, translateNow('settled.undoFailed')))
      }
    },
    durationMs: SETTLED_UNDO_TOAST_MS,
    kind: 'info',
    message
  })
  setPendingUndo(undoAction, toastId)
}

/** Settle an idle chat (or arm "Settle when done" on an actively running chat).
 *  Supports `settleAndAdvance`, same-profile + cross-profile `thread:*` cascade,
 *  and Undo toast + `Mod+Z` Undo. */
export async function settleSession(row: SessionInfo, options: SettleSessionOptions = {}): Promise<SettleSessionResult> {
  if (row.settled) {
    return { ok: true, reason: 'already_settled' }
  }

  const dotState = $sessionDotStateById.get()[row.id] ?? 'idle'

  if (dotState === 'needs-input') {
    notify({ durationMs: 4_500, kind: 'warning', message: translateNow('settled.pendingAskBlocked') })

    return { ok: false, reason: 'pending_human_input' }
  }

  const owner = rowOwner(row)
  const ownerRoute: SessionOwnerRoute | string = sessionOwnerRouteFromRow(row) ?? owner.profile

  if (showsRunningArc(dotState) || options.whenDone) {
    return armSettleWhenDone(row, owner, ownerRoute, options)
  }

  const ctx = applyOptimisticSettle(row, owner, dotState, options)

  try {
    const response = await setSessionSettled(row.id, true, ownerRoute, {
      cascadeChildren: options.cascadeChildren
    })
    const crossProfileTargets = await dispatchCrossProfileCascade(
      response?.pending_cross_profile_children,
      owner.connectionId
    )
    const cascadedTargets = response?.cascaded_targets ?? []
    const restorePinned = response?.previous_pinned ?? ctx.wasPinned

    registerSettledUndoToast(ctx, cascadedTargets, crossProfileTargets, restorePinned)

    return {
      cascadedTargets,
      crossProfileTargets,
      ok: true,
      previousPinned: restorePinned,
      previousUnread: ctx.wasUnread
    }
  } catch (error) {
    return rollbackOptimisticSettle(row, owner, ctx, error)
  }
}

async function finalizeImmediateSettleLocal(
  row: SessionInfo,
  owner: { connectionId: null | string; profile: string },
  _ownerRoute: SessionOwnerRoute | string,
  options: SettleSessionOptions,
  response: SessionSettleResponse,
  wasPinned: boolean,
  wasUnread: boolean
): Promise<SettleSessionResult> {
  const rowIds = tombstoneRowIds(row)
  const targetProjectId = options.projectId ?? (row.project_id && row.project_id.trim() ? row.project_id : null)
  const settledRow: SessionInfo = {
    ...row,
    pinned: false,
    settle_after_run: false,
    settled: true,
    settled_at: response.settled_at ?? Date.now() / 1000,
    unread: false
  }
  markOptimisticSettled(rowIds)
  dropRowFromActiveSlices(row.id, owner)
  adjustOwnerSettledCount(owner, 1)
  adjustProjectSettledCount(owner, targetProjectId, 1)
  upsertInLoadedSettledSlices(settledRow, targetProjectId)

  const crossProfileTargets = await dispatchCrossProfileCascade(
    response.pending_cross_profile_children,
    owner.connectionId
  )
  const cascadedTargets = response.cascaded_targets ?? []
  const restorePinned = response.previous_pinned ?? wasPinned
  const undoAction = async () => {
    await unsettleSession(settledRow, {
      cascadedTargets,
      crossProfileTargets,
      projectId: targetProjectId,
      restorePinned,
      restoreUnread: wasUnread
    })
  }
  const toastId = notify({
    action: {
      label: translateNow('settled.undo'),
      onClick: () => {
        clearPendingSettleUndo()
        void undoAction().catch(err => notifyError(err, translateNow('settled.undoFailed')))
      }
    },
    durationMs: SETTLED_UNDO_TOAST_MS,
    kind: 'info',
    message: translateNow('settled.settledToast')
  })
  setPendingUndo(undoAction, toastId)

  return {
    armed: false,
    cascadedTargets,
    crossProfileTargets,
    ok: true,
    previousPinned: restorePinned,
    previousUnread: wasUnread
  }
}

async function dispatchCrossProfileCascade(
  children: Array<{ profile: string; session_id: string }> | undefined,
  connectionId: null | string
): Promise<Array<{ profile: string; session_id: string }>> {
  if (!children?.length) {
    return []
  }

  const results = await Promise.allSettled(
    children.map(async child => {
      await setSessionSettled(child.session_id, true, {
        ...(connectionId ? { connectionId } : {}),
        profile: child.profile
      })

      return child
    })
  )

  const succeeded: Array<{ profile: string; session_id: string }> = []

  for (const result of results) {
    if (result.status === 'fulfilled') {
      succeeded.push(result.value)
    }
  }

  return succeeded
}

/** Restore a settled chat back to Active, optionally restoring prior pin/unread state and cascaded workers. */
export async function unsettleSession(row: SessionInfo, options: UnsettleSessionOptions = {}): Promise<boolean> {
  const owner = rowOwner(row)
  const ownerRoute: SessionOwnerRoute | string = sessionOwnerRouteFromRow(row) ?? owner.profile
  const rowIds = tombstoneRowIds(row)
  const targetProjectId = options.projectId ?? (row.project_id && row.project_id.trim() ? row.project_id : null)
  const restorePinned = Boolean(options.restorePinned)
  const restoreUnread = Boolean(options.restoreUnread)
  const restoredRow: SessionInfo = {
    ...row,
    pinned: restorePinned,
    settle_after_run: false,
    settled: false,
    settled_at: null,
    unread: restoreUnread
  }

  clearOptimisticSettled(rowIds)
  removeSessionFromSettledSlices(owner, row.id)
  adjustOwnerSettledCount(owner, -1)
  adjustProjectSettledCount(owner, targetProjectId, -1)
  restoreRowToActiveSlice(restoredRow)

  const previousPinnedList = $pinnedSessionIds.get()
  const pinId = sessionPinId(row)

  if (restorePinned && !previousPinnedList.includes(pinId)) {
    $pinnedSessionIds.set([pinId, ...previousPinnedList])
  }

  if (options.selectAfter) {
    advanceHandlers?.openSession(row.id, restoredRow)
  }

  try {
    await setSessionSettled(row.id, false, ownerRoute, {
      restorePinned,
      restoreUnread
    })

    const cascaded = options.cascadedTargets ?? []
    const crossProfile = options.crossProfileTargets ?? []

    if (cascaded.length > 0 || crossProfile.length > 0) {
      await Promise.allSettled([
        ...cascaded.map(id => setSessionSettled(id, false, ownerRoute)),
        ...crossProfile.map(child =>
          setSessionSettled(child.session_id, false, {
            ...(owner.connectionId ? { connectionId: owner.connectionId } : {}),
            profile: child.profile
          })
        )
      ])
    }

    return true
  } catch (error) {
    // Roll back optimistic unsettle.
    markOptimisticSettled(rowIds)
    dropRowFromActiveSlices(row.id, owner)
    adjustOwnerSettledCount(owner, 1)
    adjustProjectSettledCount(owner, targetProjectId, 1)
    upsertInLoadedSettledSlices(row, targetProjectId)

    if (restorePinned) {
      $pinnedSessionIds.set(previousPinnedList)
    }

    notifyError(error, translateNow('settled.unsettleFailed'))

    return false
  }
}

/** Per-project "Settle all read": settles all read, idle, unpinned, ask-free chats in one project
 *  with a single batch Undo toast. */
export async function settleReadProjectSessions(
  owner: { connectionId: null | string; profile: string },
  projectId: string,
  rows: readonly SessionInfo[],
  pinnedIds: ReadonlySet<string>
): Promise<BatchSettleResult> {
  const dotStates = $sessionDotStateById.get()
  const eligible = rows.filter(row => {
    if (row.archived || row.settled || row.provisional || row.hidden) {
      return false
    }

    if (row.pinned || pinnedIds.has(row.id) || pinnedIds.has(sessionPinId(row))) {
      return false
    }

    const dot = dotStates[row.id] ?? 'idle'

    if (row.unread === true || dot === 'unread' || hasLiveTurn(dot)) {
      return false
    }

    return true
  })

  if (eligible.length === 0) {
    return { settledCount: 0, skippedCount: rows.length }
  }

  const settledRows: SessionInfo[] = []
  const selectedId = $selectedStoredSessionId.get()
  let settledSelected = false

  for (const row of eligible) {
    const rowOwnerRoute: SessionOwnerRoute | string = sessionOwnerRouteFromRow(row) ?? owner.profile
    const rowIds = tombstoneRowIds(row)
    const nowSec = Date.now() / 1000
    const settledRow: SessionInfo = {
      ...row,
      pinned: false,
      settle_after_run: false,
      settled: true,
      settled_at: nowSec,
      unread: false
    }

    if (selectedId && sessionMatchesStoredId(row, selectedId)) {
      settledSelected = true
    }

    markOptimisticSettled(rowIds)
    dropRowFromActiveSlices(row.id, owner)
    adjustOwnerSettledCount(owner, 1)
    adjustProjectSettledCount(owner, projectId, 1)
    upsertInLoadedSettledSlices(settledRow, projectId)

    try {
      await setSessionSettled(row.id, true, rowOwnerRoute)
      settledRows.push(settledRow)
    } catch {
      clearOptimisticSettled(rowIds)
      removeSessionFromSettledSlices(owner, row.id)
      adjustOwnerSettledCount(owner, -1)
      adjustProjectSettledCount(owner, projectId, -1)
      restoreRowToActiveSlice(row)
    }
  }

  if (settledSelected && settledRows.length > 0) {
    const remaining = rows.filter(
      r => !settledRows.some(s => sessionMatchesStoredId(r, s.id)) && !r.archived && !r.settled
    )

    if (remaining[0]) {
      advanceHandlers?.openSession(remaining[0].id, remaining[0])
    } else {
      advanceHandlers?.startFreshDraft()
    }
  }

  if (settledRows.length > 0) {
    const undoAction = async () => {
      await Promise.allSettled(
        settledRows.map(item => unsettleSession(item, { projectId }))
      )
    }
    const toastId = notify({
      action: {
        label: translateNow('settled.undo'),
        onClick: () => {
          clearPendingSettleUndo()
          void undoAction().catch(err => notifyError(err, translateNow('settled.undoFailed')))
        }
      },
      durationMs: SETTLED_UNDO_TOAST_MS,
      kind: 'info',
      message: translateNow('settled.settledReadToast', settledRows.length)
    })
    setPendingUndo(undoAction, toastId)
  }

  return {
    settledCount: settledRows.length,
    skippedCount: rows.length - settledRows.length
  }
}

export interface InboxSettledSyncSnapshot {
  previousPinnedList: string[]
  projectId: null | string
  row: SessionInfo | null
  rowIds: string[]
  sessionId: string
  wasPinned: boolean
}

/** Optimistically evict chats settled from `/inbox` out of active sidebar lists and update settled counts/slices. */
export function syncSidebarOnInboxSettled(
  owner: { connectionId: null | string; profile: string },
  items: ReadonlyArray<{ project_id?: null | string; session_id: string }>
): InboxSettledSyncSnapshot[] {
  const snapshots: InboxSettledSyncSnapshot[] = []
  const nowSec = Date.now() / 1000

  for (const item of items) {
    const existing =
      $sessions.get().find(row => sessionMatchesStoredId(row, item.session_id) && rowMatchesOwner(row, owner)) ?? null
    const rowIds = existing ? tombstoneRowIds(existing).filter((id): id is string => Boolean(id)) : [item.session_id]
    const previousPinnedList = $pinnedSessionIds.get()
    const pinId = existing ? sessionPinId(existing) : item.session_id
    const wasPinned =
      Boolean(existing?.pinned) || previousPinnedList.includes(pinId) || previousPinnedList.includes(item.session_id)
    const targetProjectId =
      (item.project_id && item.project_id.trim() ? item.project_id.trim() : null) ??
      (existing?.project_id && existing.project_id.trim() ? existing.project_id.trim() : null)

    markOptimisticSettled(rowIds)
    dropRowFromActiveSlices(item.session_id, owner)

    if (wasPinned) {
      $pinnedSessionIds.set(previousPinnedList.filter(id => id !== pinId && id !== item.session_id))
    }

    markSessionRead(item.session_id)
    ackStoredSessionId(item.session_id)
    adjustOwnerSettledCount(owner, 1)
    adjustProjectSettledCount(owner, targetProjectId, 1)

    if (existing) {
      upsertInLoadedSettledSlices(
        { ...existing, pinned: false, settle_after_run: false, settled: true, settled_at: nowSec, unread: false },
        targetProjectId
      )
    }

    snapshots.push({
      previousPinnedList,
      projectId: targetProjectId,
      row: existing,
      rowIds,
      sessionId: item.session_id,
      wasPinned
    })
  }

  return snapshots
}

/** Roll back or Undo `/inbox` chat settlements against active sidebar lists and settled counts/slices. */
export function syncSidebarOnInboxUnsettled(
  owner: { connectionId: null | string; profile: string },
  entries: ReadonlyArray<InboxSettledSyncSnapshot | { project_id?: null | string; session_id: string }>
): void {
  for (const entry of entries) {
    const isSnap = 'sessionId' in entry
    const sessionId = isSnap ? entry.sessionId : entry.session_id
    const rowIds = isSnap ? entry.rowIds : [sessionId]
    const projectId = isSnap ? entry.projectId : (entry.project_id ?? null)

    clearOptimisticSettled(rowIds)
    removeSessionFromSettledSlices(owner, sessionId)
    adjustOwnerSettledCount(owner, -1)
    adjustProjectSettledCount(owner, projectId, -1)

    if (isSnap && entry.row) {
      restoreRowToActiveSlice({ ...entry.row, settled: false, settled_at: null })

      if (entry.wasPinned) {
        $pinnedSessionIds.set(entry.previousPinnedList)
      }
    }
  }
}

// Clear per-scope settled caches on connection/profile change; reload ONLY if
// the flat shelf or Show Settled filter is currently open (0 eager fetches).
let observedScope = settledScopeKey()

$apiRequestScope.listen(() => {
  const scope = settledScopeKey()

  if (scope === observedScope) {
    return
  }

  observedScope = scope
  $settledSessions.set([])
  $settledSliceState.set(emptySettledSlice())
  $projectSettledSlices.set({})
  $flatSettledExpanded.set(false)
  clearPendingSettleUndo()

  if ($sidebarShowSettled.get()) {
    void loadSettledSessions({ reset: true })
  }
})

/** @internal Tests: reset all settled shelf atoms and bookkeeping. */
export function _resetSidebarSettledForTests(): void {
  settledGeneration = 0
  loadingScope = null
  lastUndoEntry = null
  projectSettledInFlight.clear()
  $settledCountsByOwner.set({})
  $projectSettledCounts.set({})
  $settledSessions.set([])
  $settledSliceState.set(emptySettledSlice())
  $projectSettledSlices.set({})
  $flatSettledExpanded.set(false)
}
