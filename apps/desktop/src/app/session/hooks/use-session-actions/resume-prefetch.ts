import { transcriptProfileMatches } from '@/api/sessions'
import { getLatestSessionMessages, type ProfileScope } from '@/hermes'
import { sameTranscriptScope, type TranscriptTailScope } from '@/store/transcript-tail-cache'
import type { SessionMessagesResponse } from '@/types/hermes'

export interface HoistedTranscriptPrefetch {
  promise: Promise<SessionMessagesResponse | null>
  scope: TranscriptTailScope | undefined
}

export interface HoistedPrefetchGate {
  authoritativeSnapshot?: boolean
  watchWindow: boolean
  warmAtEntry: boolean
}

/**
 * Dispatch the cold REST read before the owner lookup / gateway swap
 * (HADESK-427), so the click-time `GET /messages` overlaps profile resolution
 * instead of being sent after it. The ambient/listed scope is a best-effort
 * probe; `reuseHoistedTranscriptPrefetch` only reuses it when the RESOLVED scope matches
 * exactly, so a cross-profile session still reads its backend.
 */
export function startHoistedTranscriptPrefetch(
  storedSessionId: string,
  scope: TranscriptTailScope | undefined,
  gate: HoistedPrefetchGate
): HoistedTranscriptPrefetch | null {
  // An undefined scope proves nothing about the owner, and the ambient
  // connection may change across `openResumeGateway`. Never hoist that probe.
  if (!scope || gate.warmAtEntry || gate.authoritativeSnapshot || gate.watchWindow) {
    return null
  }

  return {
    promise: (async () => getLatestSessionMessages(storedSessionId, scope, { handoff: 'consume' }))().catch(() => null),
    scope
  }
}

/** Join the early read when its scope matches, else read the resolved scope. */
export async function reuseHoistedTranscriptPrefetch(
  storedSessionId: string,
  hoisted: HoistedTranscriptPrefetch | null,
  resolvedScope: ProfileScope
): Promise<SessionMessagesResponse | null> {
  const joined = hoisted && sameTranscriptScope(hoisted.scope, resolvedScope)
  if (joined) {
    const page = await hoisted.promise
    if (page && transcriptProfileMatches(resolvedScope, page)) {
      return page
    }
  }

  // A missed or misrouted pre-dial read gets one fresh try on the resolved
  // owner. A contradictory echo cannot supply this owner's durable history.
  const page = joined
    ? await getLatestSessionMessages(storedSessionId, resolvedScope)
    : await getLatestSessionMessages(storedSessionId, resolvedScope, { handoff: 'consume' })

  return page && transcriptProfileMatches(resolvedScope, page) ? page : null
}

/** The cold prefetch decision: no read for watch windows or authoritative
 *  snapshots; otherwise join the hoisted read or start one on the resolved scope. */
export function coldTranscriptPrefetch(
  storedSessionId: string,
  hoisted: HoistedTranscriptPrefetch | null,
  resolvedScope: ProfileScope,
  gate: Pick<HoistedPrefetchGate, 'authoritativeSnapshot' | 'watchWindow'>
): Promise<SessionMessagesResponse | null> | null {
  if (gate.watchWindow || gate.authoritativeSnapshot) {
    return null
  }

  return reuseHoistedTranscriptPrefetch(storedSessionId, hoisted, resolvedScope)
}
