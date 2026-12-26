import {
  dismissPromptSuggestion,
  EMPTY_PROMPT_SUGGESTION,
  hydratePromptSuggestionSnapshot,
  PROMPT_SUGGESTION_FRAME_TYPES,
  type PromptSuggestionSnapshot,
  type PromptSuggestionTrack,
  trackPromptSuggestion
} from '@hermes/shared/prompt-suggestion'
import { atom, computed } from 'nanostores'

// Keyed by runtime session id (what gateway events and the composer's `sessionId` both speak), so
// a suggestion never crosses into another chat or tile. Bounded so long runs do not leak closed ids.
export const $promptSuggestionTracks = atom<Record<string, PromptSuggestionTrack>>({})
const MAX_TRACKED_SESSIONS = 64
const reportedImpressions = new Set<string>()
const MAX_REPORTED_IMPRESSIONS = 128

/** Record `(sessionId, turnId)` once per client session; returns true only on first report. */
export function markPromptSuggestionImpressionReported(sessionId: string, turnId: string): boolean {
  const key = `${sessionId}:${turnId}`
  if (reportedImpressions.has(key)) {
    return false
  }
  if (reportedImpressions.size >= MAX_REPORTED_IMPRESSIONS) {
    const oldest = reportedImpressions.values().next().value
    if (oldest !== undefined) {
      reportedImpressions.delete(oldest)
    }
  }
  reportedImpressions.add(key)
  return true
}

/** Release an impression key when the RPC failed before acknowledgement so reconnects can retry. */
export function unmarkPromptSuggestionImpressionReported(sessionId: string, turnId: string): void {
  reportedImpressions.delete(`${sessionId}:${turnId}`)
}

function updateTrack(
  sessionId: null | string | undefined,
  fn: (current: PromptSuggestionTrack) => PromptSuggestionTrack
): void {
  if (!sessionId) {
    return
  }

  const tracks = $promptSuggestionTracks.get()
  const current = tracks[sessionId] ?? EMPTY_PROMPT_SUGGESTION
  const next = fn(current)

  if (next !== current) {
    const updated = { ...tracks, [sessionId]: next }
    const keys = Object.keys(updated)

    if (keys.length > MAX_TRACKED_SESSIONS) {
      delete updated[keys[0]!]
    }

    $promptSuggestionTracks.set(updated)
  }
}

/** Feed one gateway frame of `sessionId`'s stream, in wire order. Other frame types are ignored. */
export function notePromptSuggestionFrame(
  sessionId: null | string | undefined,
  frame: { payload?: unknown; type: string }
): void {
  if (!sessionId || !PROMPT_SUGGESTION_FRAME_TYPES.has(frame.type)) {
    return
  }
  updateTrack(sessionId, current => trackPromptSuggestion(current, frame))
}

/** Hydrate a verified late-attach suggestion from `session.resume` / `session.stream.snapshot`. */
export function hydrateSessionPromptSuggestion(
  sessionId: null | string | undefined,
  snapshot: null | PromptSuggestionSnapshot | undefined,
  options?: { authoritative?: boolean }
): void {
  if (!sessionId || !snapshot) {
    return
  }
  updateTrack(sessionId, current => hydratePromptSuggestionSnapshot(current, snapshot, options))
}

/** Hydrate a verified late-attach suggestion only when the resumed session is idle. */
export function hydrateIfIdlePromptSuggestion(
  sessionId: null | string | undefined,
  running: boolean | undefined,
  snapshot: null | PromptSuggestionSnapshot | undefined
): void {
  if (!running && snapshot) {
    hydrateSessionPromptSuggestion(sessionId, snapshot, { authoritative: true })
  }
}

/** Esc: hide this session's suggestion until its next new turn brings one. */
export function dismissSessionPromptSuggestion(sessionId: null | string | undefined): void {
  if (!sessionId || !$promptSuggestionTracks.get()[sessionId]) {
    return
  }
  updateTrack(sessionId, dismissPromptSuggestion)
}

export function sessionPromptSuggestionTrack(sessionId: null | string | undefined) {
  return computed($promptSuggestionTracks, tracks => (sessionId && tracks[sessionId]) || EMPTY_PROMPT_SUGGESTION)
}
