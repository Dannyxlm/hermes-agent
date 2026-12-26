import { $messages, setActiveSessionId, setBusy, setMessages } from '@/store/session'
import { SessionOwnerResolutionError } from '@/store/session-owner-resolution'
import { type SessionProfileRoute } from '@/store/session-request-router'
import { $sessionTiles, closeSessionTile } from '@/store/session-states'
import { isWatchWindow } from '@/store/windows'

import type { SessionActionsOptions } from './options'
import { provisionalTranscriptPaint, transcriptRestScope } from './provisional-transcript'
import { rememberedOwnerForResume } from './remembered-owner'
import { clearResumeLatches, type ResumeAttemptOptions } from './resume-latches'
import { ambientResumeConnectionId, takeWarmSessionCache } from './resume-owner'
import { startHoistedTranscriptPrefetch } from './resume-prefetch'
import {
  createPersistedDisplayTranscriptProvenance,
  hasPersistedDisplayTranscriptProvenance
} from './transcript-provenance'
import { cachedSessionRow } from './utils'

type DisplayStart = Pick<
  SessionActionsOptions,
  'activeSessionIdRef' | 'busyRef' | 'runtimeIdByStoredSessionIdRef' | 'sessionStateByRuntimeIdRef'
> & {
  capturedOwner: SessionProfileRoute | undefined
  isCurrentResume: () => boolean
  options: ResumeAttemptOptions | undefined
  resumedSameSelectedSession: boolean
  storedSessionId: string
}

/** Start painting an existing chat synchronously, before metadata and the socket resolve. */
export function beginResumeDisplay({
  activeSessionIdRef,
  busyRef,
  capturedOwner,
  isCurrentResume,
  options,
  resumedSameSelectedSession,
  runtimeIdByStoredSessionIdRef,
  sessionStateByRuntimeIdRef,
  storedSessionId
}: DisplayStart) {
  const ownerRoute = capturedOwner ?? rememberedOwnerForResume(storedSessionId)

  // Main and a tile must never compete for the same runtime. Drop the
  // redundant tile synchronously while keeping the warm binding for main.
  if (ownerRoute !== null && $sessionTiles.get().some(t => t.storedSessionId === storedSessionId)) {
    closeSessionTile(storedSessionId)
  }

  clearResumeLatches(storedSessionId)

  // A warm cache entry is only trustworthy when it still BELONGS to the
  // session and owner being resumed (#89696 / twin stored ids across owners).
  const takeWarmCache = () =>
    takeWarmSessionCache(
      storedSessionId,
      runtimeIdByStoredSessionIdRef.current,
      sessionStateByRuntimeIdRef.current,
      capturedOwner,
      resumedSameSelectedSession && $messages.get().length > 0
    )

  // The selection moved above, but a warm runtime is only (re)bound after
  // the awaits below. Until then the foreground may stay on a runtime only
  // if it already IS this session's own warm runtime (a same-session
  // re-resume). Leaving another chat's runtime bound is #89696: the primary
  // view reads the active runtime's slice and the view sync admits only the
  // active runtime, so a turn still streaming there keeps painting under
  // this session's route, and a re-entrant resume of this target would
  // snapshot it as this session's local pending turn (resumeStartMessages).
  const warmAtEntry = ownerRoute === null ? null : takeWarmCache()
  const foregroundIsTarget = warmAtEntry !== null && warmAtEntry.runtimeId === activeSessionIdRef.current

  if (!foregroundIsTarget) {
    setActiveSessionId(null)
    activeSessionIdRef.current = null
    // History load is not turn-busy. Drop the previous session's leftover
    // lock so focusing this session cannot inherit another chat's run.
    busyRef.current = false
    setBusy(false)

    if (!resumedSameSelectedSession || ownerRoute === null) {
      setMessages([])
    }
  }

  if (ownerRoute === null) {
    throw new SessionOwnerResolutionError(storedSessionId, 'session.resume')
  }

  // Capture the list's source connection before the async metadata lookup.
  const ambientConnectionId = ambientResumeConnectionId()
  const { prefetchGate, hoistedColdPrefetch, provisional } = startPreview({
    ambientConnectionId,
    foregroundIsTarget,
    options,
    ownerRoute,
    storedSessionId,
    warmAtEntry,
    isCurrent: () => isCurrentResume() && !resumedSameSelectedSession && !takeWarmCache()
  })

  return { ambientConnectionId, hoistedColdPrefetch, ownerRoute, prefetchGate, provisional, takeWarmCache }
}

function startPreview({
  ambientConnectionId,
  foregroundIsTarget,
  isCurrent,
  options,
  ownerRoute,
  storedSessionId,
  warmAtEntry
}: {
  ambientConnectionId: string
  foregroundIsTarget: boolean
  isCurrent: () => boolean
  options: ResumeAttemptOptions | undefined
  ownerRoute: SessionProfileRoute | undefined
  storedSessionId: string
  warmAtEntry: ReturnType<typeof takeWarmSessionCache>
}) {
  const provisional = provisionalTranscriptPaint(storedSessionId, isCurrent)
  const listedStored = ownerRoute && !warmAtEntry ? undefined : cachedSessionRow(storedSessionId, ownerRoute)
  const prefetchGate = {
    authoritativeSnapshot: options?.authoritativeSnapshot,
    warmAtEntry: warmAtEntry !== null,
    watchWindow: isWatchWindow()
  }
  const scope = transcriptRestScope(ownerRoute, listedStored, ambientConnectionId)
  const hoistedColdPrefetch = startHoistedTranscriptPrefetch(storedSessionId, scope, prefetchGate)
  if (ownerRoute || listedStored?.profile) {
    provisional.paint(scope)
  }

  // An unbound warm target whose transcript is already persisted-display
  // authority paints now, display-only, instead of waiting out the awaits
  // below; the fast path re-proves it against the resolved owner before
  // binding. An unproven warm cache can be a compressed runtime tail, so it
  // keeps the loader (#73646).
  if (warmAtEntry && !foregroundIsTarget && listedStored) {
    const entryProvenance = createPersistedDisplayTranscriptProvenance({
      lineageRootId: listedStored._lineage_root_id ?? null,
      scope,
      storedSessionId
    })

    if (hasPersistedDisplayTranscriptProvenance(warmAtEntry.state, entryProvenance)) {
      setMessages(warmAtEntry.state.messages)
    }
  }

  return { prefetchGate, hoistedColdPrefetch, provisional }
}
