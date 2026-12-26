import { useAuiState } from '@assistant-ui/react'
import { acceptsPromptSuggestion, offeredPromptSuggestion } from '@hermes/shared/prompt-suggestion'
import { useStore } from '@nanostores/react'
import { type KeyboardEvent, type RefObject, useEffect, useMemo } from 'react'

import { $composerAutopredict } from '@/store/composer-autopredict'
import { $gateway } from '@/store/gateway'
import {
  dismissSessionPromptSuggestion,
  markPromptSuggestionImpressionReported,
  sessionPromptSuggestionTrack,
  unmarkPromptSuggestionImpressionReported
} from '@/store/prompt-suggestion'

import { liveComposerDraft } from '../composer-utils'

interface UsePromptSuggestionOptions {
  attachmentCount: number
  /** Any prompt, picker, dictation or disabled state that owns the composer right now. */
  blocked: boolean
  busy: boolean
  /** Live IME composition ref from the editor (guards keyCode 229 & click acceptance). */
  composingRef?: RefObject<boolean>
  draftRef: RefObject<string>
  editorRef: RefObject<HTMLDivElement | null>
  /** The draft engine's insert: on an empty draft it becomes the text, caret at its end. */
  insertText: (text: string) => void
  /** A completion menu owns Tab and the arrows. */
  menuOpen: boolean
  recordUndoPoint: () => void
  sessionId: null | string | undefined
}

export interface PromptSuggestion {
  accept: () => void
  /** Overrides for the editor's placeholder attributes while a suggestion is painted. */
  editorProps: { 'aria-placeholder'?: string; 'data-placeholder'?: string; 'data-prompt-suggestion'?: '' }
  text: null | string
  /** Runs ahead of the editor's own key handler: Tab / Right arrow accept, Esc dismisses; every
   *  other key, and every key while nothing is painted, reaches `handler` untouched. */
  withKeys: (handler: (event: KeyboardEvent<HTMLDivElement>) => void) => (event: KeyboardEvent<HTMLDivElement>) => void
}

const plainKey = (event: KeyboardEvent) =>
  !event.altKey && !event.ctrlKey && !event.metaKey && !event.shiftKey && !event.nativeEvent.isComposing

/** The gateway's next-prompt suggestion for this composer's session, painted as its placeholder.
 *  Window blur deliberately does NOT clear a valid suggestion (CE Plan R6/Desktop). */
export function usePromptSuggestion({
  attachmentCount,
  blocked,
  busy,
  composingRef,
  draftRef,
  editorRef,
  insertText,
  menuOpen,
  recordUndoPoint,
  sessionId
}: UsePromptSuggestionOptions): PromptSuggestion {
  const autopredict = useStore($composerAutopredict)
  const track = useStore(useMemo(() => sessionPromptSuggestionTrack(sessionId), [sessionId]))
  // Any character hides it, whitespace included: the ghost is for an empty composer only.
  const hasText = useAuiState(s => s.composer.text.length > 0)
  const text = autopredict
    ? offeredPromptSuggestion(track, { blocked, busy, hasDraft: hasText || attachmentCount > 0 })
    : null

  // Emit one best-effort impression receipt per shown turnId when actually visible, unmarking on
  // failure so transient disconnects do not permanently lose the receipt.
  useEffect(() => {
    if (!text || !sessionId || !track.turnId) {
      return
    }
    if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
      return
    }
    const client = $gateway.get()
    if (!client || typeof (client as { request?: unknown }).request !== 'function') {
      return
    }
    if (!markPromptSuggestionImpressionReported(sessionId, track.turnId)) {
      return
    }
    const turnId = track.turnId
    void (client as { request: (m: string, p: Record<string, unknown>) => Promise<unknown> })
      .request('prompt.suggestion.shown', { session_id: sessionId, turn_id: turnId })
      .catch(() => {
        unmarkPromptSuggestionImpressionReported(sessionId, turnId)
      })
  }, [sessionId, text, track.turnId])

  // The store's text lags a fast keystroke by a frame; recheck live editor + IME + blocking state at accept time.
  const painted = () =>
    Boolean(text) &&
    !blocked &&
    !busy &&
    attachmentCount === 0 &&
    !composingRef?.current &&
    !liveComposerDraft(editorRef.current, draftRef.current ?? '').trim()

  const accept = () => {
    if (text && painted()) {
      recordUndoPoint()
      insertText(text)
    }
  }

  const consumeKey = (event: KeyboardEvent<HTMLDivElement>): boolean => {
    if (!painted()) {
      return false
    }

    const isComposing = Boolean(composingRef?.current || event.nativeEvent.isComposing || event.keyCode === 229)
    if (isComposing) {
      return false
    }

    if (event.key === 'Escape' && plainKey(event)) {
      event.preventDefault()
      event.stopPropagation()
      dismissSessionPromptSuggestion(sessionId)

      return true
    }

    const { altKey, ctrlKey, key, metaKey, shiftKey } = event

    if (!acceptsPromptSuggestion({ altKey, ctrlKey, isComposing, key, metaKey, shiftKey }, { menuOpen })) {
      return false
    }

    event.preventDefault()
    accept()

    return true
  }

  const withKeys: PromptSuggestion['withKeys'] = handler => event => {
    if (!consumeKey(event)) {
      handler(event)
    }
  }

  const editorProps: PromptSuggestion['editorProps'] = text
    ? { 'aria-placeholder': text, 'data-placeholder': text, 'data-prompt-suggestion': '' }
    : {}

  return { accept, editorProps, text, withKeys }
}
