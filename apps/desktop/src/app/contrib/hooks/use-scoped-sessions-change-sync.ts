import { useEffect, useRef } from 'react'

import { sidebarFetchProfile } from '@/app/session/hooks/bot-mode-fetch-scope'
import { normalizeChangeConnectionId } from '@/store/change-notice-keys'
import { $sidebarShowArchived, $sidebarShowSettled } from '@/store/layout'
import {
  $gatewayBootGeneration,
  $sessionsChangeTick,
  createSessionsChangeBatch,
  type MergedSessionsChangeBatch,
  mergeSessionsChangeBatch,
  type SessionsChangeNotice,
  sessionsChangeNoticeForTick,
  sessionsNoticeMatchesOwner
} from '@/store/live-sync'
import { fetchPortalProjectSessions } from '@/store/portal-projects-sync'
import { $profileScope, $sessionListProfileScope, ALL_PROFILES } from '@/store/profile'
import { refreshProjectTree } from '@/store/projects'
import {
  applySessionsChangeDelta,
  batchTouchesSession,
  discoverSessionChanges,
  matchingBatchEntries,
  visibleListConnectionIds
} from '@/store/session-delta-patch'
import type { SessionOwnerRoute } from '@/store/session-request-router'
import { $sessionTiles, type SessionTile } from '@/store/session-states'
import { refreshArchivedSessionsSoon } from '@/store/sidebar-archive'
import { $flatSettledExpanded, loadSettledSessions } from '@/store/sidebar-settled'

import { documentIsActivelyViewed } from './window-actively-viewed'

// Coalesce tick-driven sidebar list refreshes: sessions.changed fires (floored
// to 2s server-side) on every state.db write during a streaming turn, and the
// full list refresh is heavier than the active_list snapshot. Trailing-edge
// scheduled, so the burst's last write always lands.
const SESSIONS_LIST_TICK_GAP_MS = 10_000

interface ResolvedSessionOwner {
  ownerRoute?: SessionOwnerRoute
  profile?: null | string
}

export interface ScopedSessionsChangeSyncParams {
  activeConnectionId: null | string
  activeGatewayProfile: string
  activeSessionId: null | string
  activeStoredSessionId: null | string
  changeEventsAvailable: boolean
  gatewayState: string
  isTypingBurstActive: (nowMs: number) => boolean
  reconcileTiles: (tiles?: SessionTile[]) => void
  refreshMessagingSessions: () => Promise<unknown> | unknown
  refreshSessions: () => Promise<unknown> | unknown
  remainingTypingQuietMs: (nowMs: number) => number
  requestActiveTranscriptRefresh: (preservePending: boolean) => void
  resolveActiveSession: (storedSessionId: string, runtimeSessionId: string) => ResolvedSessionOwner | undefined
}

function noticeRelevantToWindow(
  notice: SessionsChangeNotice,
  ctx: Pick<
    ScopedSessionsChangeSyncParams,
    'activeConnectionId' | 'activeGatewayProfile' | 'activeSessionId' | 'activeStoredSessionId' | 'resolveActiveSession'
  >
): boolean {
  const listScope = sidebarFetchProfile($sessionListProfileScope.get())
  const treeScope = $profileScope.get() === ALL_PROFILES ? 'all' : ctx.activeGatewayProfile

  for (const conn of visibleListConnectionIds(ctx.activeConnectionId)) {
    if (sessionsNoticeMatchesOwner(notice, conn, listScope)) {
      return true
    }
  }

  if (sessionsNoticeMatchesOwner(notice, ctx.activeConnectionId, treeScope)) {
    return true
  }

  if (ctx.activeStoredSessionId && ctx.activeSessionId) {
    const activeTarget = ctx.resolveActiveSession(ctx.activeStoredSessionId, ctx.activeSessionId)
    const ownerConn = activeTarget?.ownerRoute?.connectionId ?? ctx.activeConnectionId
    const ownerProfile =
      activeTarget?.ownerRoute?.targetProfile ??
      activeTarget?.ownerRoute?.profile ??
      activeTarget?.profile ??
      ctx.activeGatewayProfile

    if (sessionsNoticeMatchesOwner(notice, ownerConn, ownerProfile)) {
      return true
    }
  }

  for (const tile of $sessionTiles.get()) {
    const tileConn = tile.ownerRoute?.connectionId ?? ctx.activeConnectionId
    const tileProfile = tile.ownerRoute?.targetProfile ?? tile.ownerRoute?.profile ?? ctx.activeGatewayProfile

    if (sessionsNoticeMatchesOwner(notice, tileConn, tileProfile)) {
      return true
    }
  }

  return false
}

async function executeScopedSessionsChangeBatch(
  batch: MergedSessionsChangeBatch,
  ctx: ScopedSessionsChangeSyncParams,
  cursors: Map<string, string>,
  current: () => boolean
): Promise<void> {
  const work: unknown[] = []
  const runFullListRefresh = () => {
    // refreshSessions() already fetches and publishes the messaging slice via
    // listSidebarSessions; only fall back to refreshMessagingSessions() if it fails.
    work.push(
      Promise.resolve(ctx.refreshSessions()).catch(() => {
        return ctx.refreshMessagingSessions()
      })
    )

    if ($sidebarShowArchived.get()) {
      refreshArchivedSessionsSoon()
    }

    if ($sidebarShowSettled.get() || $flatSettledExpanded.get()) {
      work.push(loadSettledSessions({ reset: true }))
    }
  }

  if (batch.unscoped) {
    runFullListRefresh()
    work.push(refreshProjectTree())
    ctx.requestActiveTranscriptRefresh(true)
    ctx.reconcileTiles()
    await Promise.allSettled(work)
    return
  }

  if ([...batch.byOwner.values()].some(entry => entry.cursor)) {
    await discoverSessionChanges(batch, cursors, ctx.activeConnectionId)
    if (!current()) {
      return
    }
  }

  const listScope = sidebarFetchProfile($sessionListProfileScope.get())
  const treeScope = $profileScope.get() === ALL_PROFILES ? 'all' : ctx.activeGatewayProfile
  const visibleConnections = visibleListConnectionIds(ctx.activeConnectionId)
  const listMatch = matchingBatchEntries(batch, visibleConnections, listScope)
  const treeMatch = matchingBatchEntries(
    batch,
    new Set([normalizeChangeConnectionId(ctx.activeConnectionId)]),
    treeScope
  )
  const treeAlreadyRefreshed = treeMatch.fullRefresh || treeMatch.treeChanged

  if (listMatch.fullRefresh) {
    runFullListRefresh()
  }
  // A full refresh for one owner may leave sibling gateways uncovered.
  const deltas = listMatch.entries.filter(
    entry => !entry.fullRefresh && !batch.unscopedConnections.has(normalizeChangeConnectionId(entry.connectionId))
  )
  if (deltas.length) {
    work.push(applySessionsChangeDelta(deltas, ctx.activeConnectionId).then(async result => {
      if (!current()) {
        return
      }
      const followUps: unknown[] = []
      if (!listMatch.fullRefresh && result.fallbackToFullRefresh) {
        followUps.push(Promise.resolve(ctx.refreshSessions()).catch(() => ctx.refreshMessagingSessions()))
      }
      if (!listMatch.fullRefresh && (result.fallbackToFullRefresh || result.touchedArchived) && $sidebarShowArchived.get()) {
        refreshArchivedSessionsSoon()
      }
      if (
        !listMatch.fullRefresh &&
        (result.fallbackToFullRefresh || result.touchedSettled) &&
        ($sidebarShowSettled.get() || $flatSettledExpanded.get())
      ) {
        followUps.push(loadSettledSessions({ reset: true }))
      }
      if ((result.needsProjectTreeRefresh || result.touchedSettled) && !treeAlreadyRefreshed) {
        followUps.push(refreshProjectTree())
      }
      for (const { connectionId, profile, projectId } of result.stalePortalProjects) {
        followUps.push(fetchPortalProjectSessions({ connectionId, profile }, projectId, { force: true }))
      }
      await Promise.allSettled(followUps)
    }))
  }

  if (treeAlreadyRefreshed) {
    work.push(refreshProjectTree())
  }

  if (ctx.activeStoredSessionId && ctx.activeSessionId) {
    const activeTarget = ctx.resolveActiveSession(ctx.activeStoredSessionId, ctx.activeSessionId)
    const ownerConn = activeTarget?.ownerRoute?.connectionId ?? ctx.activeConnectionId
    const ownerProfile =
      activeTarget?.ownerRoute?.targetProfile ??
      activeTarget?.ownerRoute?.profile ??
      activeTarget?.profile ??
      ctx.activeGatewayProfile

    if (batchTouchesSession(batch, ownerConn, ownerProfile, ctx.activeStoredSessionId)) {
      ctx.requestActiveTranscriptRefresh(true)
    }
  }

  const matchedTiles = $sessionTiles.get().filter(tile => {
    const tileConn = tile.ownerRoute?.connectionId ?? ctx.activeConnectionId
    const tileProfile = tile.ownerRoute?.targetProfile ?? tile.ownerRoute?.profile ?? ctx.activeGatewayProfile

    return batchTouchesSession(batch, tileConn, tileProfile, tile.storedSessionId)
  })

  if (matchedTiles.length > 0) {
    ctx.reconcileTiles(matchedTiles)
  }
  await Promise.allSettled(work)
}

/** Own the scoped `sessions.changed` subscription, trailing-edge batching,
 *  typing-burst deferral, and targeted delta/list/transcript flush lifecycle. */
export function useScopedSessionsChangeSync(params: ScopedSessionsChangeSyncParams): void {
  const { changeEventsAvailable, gatewayState } = params
  // Keep the latest selection/callbacks in a ref so switching chats or
  // profiles never tears down the throttled sessions.changed listener and
  // drops an armed pendingBatch whose seq has already been consumed.
  const ctxRef = useRef(params)
  ctxRef.current = params

  useEffect(() => {
    if (gatewayState !== 'open' || !changeEventsAvailable) {
      return
    }

    let lastRunAt = 0
    let timer: null | number = null
    let typingDeferTimer: null | number = null
    let pendingBatch = createSessionsChangeBatch()
    // An unviewed window (hidden, or visible-but-unfocused on macOS) keeps
    // merging notices into pendingBatch but defers the list work until the
    // user looks at it again; flushWhenViewed catches up on focus.
    let dirtyWhileUnviewed = false

    let running = false
    let queued = false
    let disposed = false
    const cursors = new Map<string, string>()
    const run = () => {
      if (running || !documentIsActivelyViewed()) {
        queued = true
        dirtyWhileUnviewed = !documentIsActivelyViewed()
        return
      }
      queued = false
      running = true
      const generation = $gatewayBootGeneration.get()
      const current = () => !disposed && generation === $gatewayBootGeneration.get()
      const batch = pendingBatch
      pendingBatch = createSessionsChangeBatch()
      lastRunAt = Date.now()
      const done = () => {
        running = false
        if (queued && !disposed) {
          scheduleTickRefresh()
        }
      }
      void executeScopedSessionsChangeBatch(batch, ctxRef.current, cursors, current).then(done, done)
    }

    // Hold the coalesced pass while a typing burst is warm (#95033) so the
    // heavy list work never lands under keystrokes. One timer services every
    // caller: ticks that arrive mid-deferral find it already armed and return.
    // Fire time is the remaining quiet window, not a poll — a later key
    // extends lastRendererInputAt, and the firing callback re-arms if still
    // warm. There is no starvation cap: a continuous burst keeps holding.
    const runWhenKeyboardQuiet = () => {
      const now = Date.now()
      const ctx = ctxRef.current

      if (!ctx.isTypingBurstActive(now)) {
        if (typingDeferTimer !== null) {
          window.clearTimeout(typingDeferTimer)
          typingDeferTimer = null
        }

        run()

        return
      }

      if (typingDeferTimer === null) {
        typingDeferTimer = window.setTimeout(() => {
          typingDeferTimer = null
          runWhenKeyboardQuiet()
        }, ctx.remainingTypingQuietMs(now))
      }
    }

    const scheduleTickRefresh = () => {
      if (running) {
        queued = true
        return
      }
      if (!documentIsActivelyViewed()) {
        dirtyWhileUnviewed = true

        return
      }

      const since = Date.now() - lastRunAt

      if (since >= SESSIONS_LIST_TICK_GAP_MS) {
        dirtyWhileUnviewed = false
        runWhenKeyboardQuiet()
      } else if (typingDeferTimer === null && timer === null) {
        // Within the gap a pass is already scheduled — trailing timer or a
        // typing deferral. Arming another one here would stack extra passes.
        timer = window.setTimeout(() => {
          timer = null

          if (!documentIsActivelyViewed()) {
            dirtyWhileUnviewed = true

            return
          }

          dirtyWhileUnviewed = false
          runWhenKeyboardQuiet()
        }, SESSIONS_LIST_TICK_GAP_MS - since)
      }
    }

    const flushWhenViewed = () => {
      if (dirtyWhileUnviewed && documentIsActivelyViewed()) {
        scheduleTickRefresh()
      }
    }

    const unsubscribe = $sessionsChangeTick.listen(tick => {
      const notice = sessionsChangeNoticeForTick(tick)
      const ctx = ctxRef.current

      if (!noticeRelevantToWindow(notice, ctx)) {
        return
      }

      mergeSessionsChangeBatch(pendingBatch, notice)
      scheduleTickRefresh()
    })

    document.addEventListener('visibilitychange', flushWhenViewed)
    window.addEventListener('focus', flushWhenViewed)

    return () => {
      disposed = true
      unsubscribe()
      document.removeEventListener('visibilitychange', flushWhenViewed)
      window.removeEventListener('focus', flushWhenViewed)

      if (timer !== null) {
        window.clearTimeout(timer)
      }

      if (typingDeferTimer !== null) {
        window.clearTimeout(typingDeferTimer)
      }
    }
  }, [changeEventsAvailable, gatewayState])
}
