import { beforeEach, describe, expect, it } from 'vitest'

import { $composerAutopredict, setComposerAutopredict } from '@/store/composer-autopredict'
import {
  $promptSuggestionTracks,
  dismissSessionPromptSuggestion,
  hydrateSessionPromptSuggestion,
  notePromptSuggestionFrame,
  sessionPromptSuggestionTrack
} from '@/store/prompt-suggestion'

describe('desktop prompt-suggestion store', () => {
  beforeEach(() => {
    $promptSuggestionTracks.set({})
    setComposerAutopredict(true)
  })

  it('tracks live frames, late-attach hydration, and preserves dismissal per session', () => {
    notePromptSuggestionFrame('s1', { payload: { turn_id: 't1' }, type: 'message.start' })
    notePromptSuggestionFrame('s1', { type: 'message.complete' })
    notePromptSuggestionFrame('s1', { payload: { text: 'Run tests next', turn_id: 't1' }, type: 'prompt.suggestion' })

    expect(sessionPromptSuggestionTrack('s1').get().text).toBe('Run tests next')
    expect(sessionPromptSuggestionTrack('s2').get().text).toBeNull()

    dismissSessionPromptSuggestion('s1')
    expect(sessionPromptSuggestionTrack('s1').get().dismissed).toBe(true)

    // Duplicate delivery keeps it dismissed
    notePromptSuggestionFrame('s1', { payload: { text: 'Run tests next', turn_id: 't1' }, type: 'prompt.suggestion' })
    expect(sessionPromptSuggestionTrack('s1').get().dismissed).toBe(true)

    // Hydrate separate session directly
    hydrateSessionPromptSuggestion('s2', { text: 'Check logs', turn_id: 't2' })
    expect(sessionPromptSuggestionTrack('s2').get()).toMatchObject({
      dismissed: false,
      text: 'Check logs',
      turnDone: true,
      turnId: 't2'
    })
  })

  it('toggles composer autopredict preference cleanly', () => {
    expect($composerAutopredict.get()).toBe(true)
    setComposerAutopredict(false)
    expect($composerAutopredict.get()).toBe(false)
  })
})
