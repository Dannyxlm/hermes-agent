/**
 * Next-prompt suggestions: the one client rule every composer (Desktop, TUI, classic CLI,
 * Hermex Ava iOS / mobile) applies to the gateway's `prompt.suggestion` event and late-attach snapshots.
 *
 * After a person's turn the gateway predicts the message they are likely to type next and publishes
 * `{text, turn_id}`, where `turn_id` is that turn's `message.start` identity. It publishes only while
 * the session is still idle on that turn, so on a live stream the suggestion always arrives after the
 * turn's `message.complete` and before the next `message.start`. A composer still checks the anchor
 * itself: a replayed or reordered stream (reconnect, another emitter) must never paint a suggestion
 * for an older turn.
 *
 * Feed every `message.start`, `message.complete` and `prompt.suggestion` frame of a session to
 * `trackPromptSuggestion` in wire order, then ask `offeredPromptSuggestion` what to paint. Accepting
 * (Tab, Right arrow at an empty draft, a tap) only fills the draft; nothing is ever sent for the user.
 *
 * Fork enhancements preserved over raw upstream tracking:
 * - Preserves dismissal across reconnect / duplicate delivery for the same `turnId` via `dismissedTurnId`.
 * - Supports direct late-attach hydration (`hydratePromptSuggestionSnapshot`) from `session.resume` /
 *   `session.stream.snapshot` without requiring replayed `message.start` / `message.complete` frames.
 */

export interface PromptSuggestionTrack {
  /** Esc / dismiss hid this turn's suggestion; the next NEW turn's suggestion shows again. */
  dismissed: boolean
  /** Turn id explicitly dismissed by the user; duplicate delivery for this turn stays hidden. */
  dismissedTurnId: null | string
  /** The newest `message.start` (or hydrated snapshot) turn id seen, or null. */
  turnId: null | string
  /** That turn's `message.complete` arrived (or snapshot hydrated an idle settled turn). */
  turnDone: boolean
  /** The suggestion for `turnId`, once it arrived. */
  text: null | string
}

export const EMPTY_PROMPT_SUGGESTION: PromptSuggestionTrack = {
  dismissed: false,
  dismissedTurnId: null,
  text: null,
  turnDone: false,
  turnId: null
}

export const PROMPT_SUGGESTION_FRAME_TYPES: ReadonlySet<string> = new Set([
  'message.complete',
  'message.start',
  'prompt.suggestion'
])

type SuggestionFrame =
  | { payload?: { turn_id?: null | string }; type: 'message.start' }
  | { payload?: unknown; type: 'message.complete' }
  | { payload?: { text?: unknown; turn_id?: unknown }; type: 'prompt.suggestion' }

export interface PromptSuggestionSnapshot {
  final_assistant_row_id?: unknown
  text?: unknown
  turn_id?: unknown
  user_row_id?: unknown
}

/** The track after one frame of the session's stream (frames of other types leave it unchanged). */
export function trackPromptSuggestion(
  track: PromptSuggestionTrack,
  frame: { payload?: unknown; type: string }
): PromptSuggestionTrack {
  const event = frame as SuggestionFrame

  if (event.type === 'message.start') {
    const rawTurnId = event.payload?.turn_id
    const turnId = typeof rawTurnId === 'string' && rawTurnId ? rawTurnId : null
    // Re-sent message.start for the same turn preserves dismissal; a new turn clears it.
    const dismissedTurnId = turnId !== null && turnId === track.dismissedTurnId ? track.dismissedTurnId : null

    return {
      ...EMPTY_PROMPT_SUGGESTION,
      dismissed: dismissedTurnId !== null,
      dismissedTurnId,
      turnId
    }
  }

  if (event.type === 'message.complete') {
    return track.turnDone ? track : { ...track, turnDone: true }
  }

  if (event.type === 'prompt.suggestion') {
    const { text, turn_id: turnId } = event.payload ?? {}

    if (
      typeof text !== 'string' ||
      !text.trim() ||
      track.turnId === null ||
      turnId !== track.turnId ||
      !track.turnDone
    ) {
      return track
    }

    const trimmed = text.trim()
    if (trimmed.startsWith('/')) {
      return track
    }

    // Preserve user dismissal across reconnect or duplicate frame delivery for the same turn.
    if (track.dismissedTurnId === turnId) {
      return { ...track, dismissed: true, text: trimmed }
    }

    return { ...track, dismissed: false, text: trimmed }
  }

  return track
}

/** Seed a track directly from a verified idle `session.resume` / `session.stream.snapshot` payload.
 *  Never overwrites an in-flight turn. Authoritative resume snapshots (`options.authoritative = true`)
 *  may advance past an older completed turn (e.g. after disconnect or activity on another surface);
 *  non-authoritative delayed snapshots will not replace a different completed turn. */
export function hydratePromptSuggestionSnapshot(
  track: PromptSuggestionTrack,
  snapshot: null | PromptSuggestionSnapshot | undefined,
  options?: { authoritative?: boolean }
): PromptSuggestionTrack {
  if (!snapshot || typeof snapshot !== 'object') {
    return track
  }

  const rawText = snapshot.text
  const rawTurnId = snapshot.turn_id
  if (typeof rawText !== 'string' || !rawText.trim() || typeof rawTurnId !== 'string' || !rawTurnId.trim()) {
    return track
  }

  const trimmed = rawText.trim()
  if (trimmed.startsWith('/')) {
    return track
  }

  // Never overwrite an in-flight turn; non-authoritative snapshots also cannot replace a completed turn.
  if (track.turnId !== null && track.turnId !== rawTurnId && (!track.turnDone || !options?.authoritative)) {
    return track
  }

  const wasDismissed = track.dismissedTurnId === rawTurnId
  return {
    dismissed: wasDismissed,
    dismissedTurnId: wasDismissed ? rawTurnId : null,
    text: trimmed,
    turnDone: true,
    turnId: rawTurnId
  }
}

/** Esc / dismiss: hide the current suggestion until a newer turn arrives. */
export function dismissPromptSuggestion(track: PromptSuggestionTrack): PromptSuggestionTrack {
  if (track.text === null && track.turnId === null) {
    return track
  }
  if (track.dismissed && track.dismissedTurnId === track.turnId) {
    return track
  }
  return { ...track, dismissed: true, dismissedTurnId: track.turnId }
}

export interface ComposerSuggestionContext {
  /** An approval, clarify or other blocking prompt owns the composer. */
  blocked?: boolean
  /** The agent is working (a turn, compaction, a queued send in flight). */
  busy?: boolean
  /** The draft holds text or attachments. */
  hasDraft: boolean
}

/** The ghost text to paint now, or null. */
export function offeredPromptSuggestion(
  track: PromptSuggestionTrack,
  composer: ComposerSuggestionContext
): null | string {
  if (
    track.text === null ||
    track.dismissed ||
    !track.turnDone ||
    composer.hasDraft ||
    composer.busy ||
    composer.blocked
  ) {
    return null
  }

  return track.text
}

export interface SuggestionKeyEvent {
  altKey?: boolean
  ctrlKey?: boolean
  isComposing?: boolean
  key: string
  metaKey?: boolean
  shiftKey?: boolean
}

/** Whether a key press accepts a painted suggestion: plain Tab or Right arrow, never during IME
 *  composition, and never while a completion menu or picker owns the keys. */
export function acceptsPromptSuggestion(
  event: SuggestionKeyEvent,
  { menuOpen = false }: { menuOpen?: boolean } = {}
): boolean {
  if (menuOpen || event.isComposing || event.altKey || event.ctrlKey || event.metaKey || event.shiftKey) {
    return false
  }

  return event.key === 'Tab' || event.key === 'ArrowRight'
}
