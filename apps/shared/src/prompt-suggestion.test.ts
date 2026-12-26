import { describe, expect, it } from 'vitest'

import {
  acceptsPromptSuggestion,
  dismissPromptSuggestion,
  EMPTY_PROMPT_SUGGESTION,
  hydratePromptSuggestionSnapshot,
  offeredPromptSuggestion,
  type PromptSuggestionTrack,
  trackPromptSuggestion
} from './prompt-suggestion'

describe('prompt-suggestion shared tracker', () => {
  it('tracks start -> complete -> suggestion in wire order and rejects mismatched turn_id', () => {
    let t = EMPTY_PROMPT_SUGGESTION
    t = trackPromptSuggestion(t, { payload: { turn_id: 't1' }, type: 'message.start' })
    expect(offeredPromptSuggestion(t, { hasDraft: false })).toBeNull()

    // Early suggestion before complete is ignored
    t = trackPromptSuggestion(t, { payload: { text: 'Early', turn_id: 't1' }, type: 'prompt.suggestion' })
    expect(t.text).toBeNull()

    t = trackPromptSuggestion(t, { type: 'message.complete' })
    // Wrong turn_id ignored
    t = trackPromptSuggestion(t, { payload: { text: 'Stale', turn_id: 't0' }, type: 'prompt.suggestion' })
    expect(t.text).toBeNull()

    // Matching turn_id accepted
    t = trackPromptSuggestion(t, { payload: { text: 'Ship it now', turn_id: 't1' }, type: 'prompt.suggestion' })
    expect(offeredPromptSuggestion(t, { hasDraft: false })).toBe('Ship it now')
    expect(offeredPromptSuggestion(t, { blocked: true, hasDraft: false })).toBeNull()
    expect(offeredPromptSuggestion(t, { busy: true, hasDraft: false })).toBeNull()
    expect(offeredPromptSuggestion(t, { hasDraft: true })).toBeNull()
  })

  it('preserves dismissal across reconnect / duplicate delivery for the same turnId', () => {
    let t = EMPTY_PROMPT_SUGGESTION
    t = trackPromptSuggestion(t, { payload: { turn_id: 't1' }, type: 'message.start' })
    t = trackPromptSuggestion(t, { type: 'message.complete' })
    t = trackPromptSuggestion(t, { payload: { text: 'Ship it', turn_id: 't1' }, type: 'prompt.suggestion' })
    t = dismissPromptSuggestion(t)
    expect(offeredPromptSuggestion(t, { hasDraft: false })).toBeNull()

    // Duplicate delivery for t1 stays dismissed!
    t = trackPromptSuggestion(t, { payload: { text: 'Ship it', turn_id: 't1' }, type: 'prompt.suggestion' })
    expect(offeredPromptSuggestion(t, { hasDraft: false })).toBeNull()

    // Hydrating snapshot for same dismissed turn stays dismissed!
    t = hydratePromptSuggestionSnapshot(t, { text: 'Ship it', turn_id: 't1' })
    expect(offeredPromptSuggestion(t, { hasDraft: false })).toBeNull()

    // A NEW turn clears dismissal
    t = trackPromptSuggestion(t, { payload: { turn_id: 't2' }, type: 'message.start' })
    t = trackPromptSuggestion(t, { type: 'message.complete' })
    t = trackPromptSuggestion(t, { payload: { text: 'Next move', turn_id: 't2' }, type: 'prompt.suggestion' })
    expect(offeredPromptSuggestion(t, { hasDraft: false })).toBe('Next move')
  })

  it('hydrates directly from late-attach snapshot and rejects slash commands', () => {
    let t = hydratePromptSuggestionSnapshot(EMPTY_PROMPT_SUGGESTION, {
      final_assistant_row_id: 99,
      text: 'Run the iOS tests',
      turn_id: 't-late'
    })
    expect(offeredPromptSuggestion(t, { hasDraft: false })).toBe('Run the iOS tests')

    const slash = hydratePromptSuggestionSnapshot(EMPTY_PROMPT_SUGGESTION, {
      text: '/clear',
      turn_id: 't-slash'
    })
    expect(offeredPromptSuggestion(slash, { hasDraft: false })).toBeNull()

    // Delayed snapshot for an older turn never overwrites a newer completed turn
    let newer = trackPromptSuggestion(EMPTY_PROMPT_SUGGESTION, { payload: { turn_id: 't-new' }, type: 'message.start' })
    newer = trackPromptSuggestion(newer, { type: 'message.complete' })
    const afterStale = hydratePromptSuggestionSnapshot(newer, {
      final_assistant_row_id: 10,
      text: 'Old stale prompt',
      turn_id: 't-old'
    })
    expect(offeredPromptSuggestion(afterStale, { hasDraft: false })).toBeNull()
    expect(afterStale.turnId).toBe('t-new')

    // Authoritative resume snapshot advances past an older completed turn after disconnect
    const afterAuth = hydratePromptSuggestionSnapshot(
      newer,
      { final_assistant_row_id: 22, text: 'Run smoke test', turn_id: 't-after-reconnect' },
      { authoritative: true }
    )
    expect(offeredPromptSuggestion(afterAuth, { hasDraft: false })).toBe('Run smoke test')
    expect(afterAuth.turnId).toBe('t-after-reconnect')
  })

  it('checks key acceptance with IME and menu guards', () => {
    expect(acceptsPromptSuggestion({ key: 'Tab' })).toBe(true)
    expect(acceptsPromptSuggestion({ key: 'ArrowRight' })).toBe(true)
    expect(acceptsPromptSuggestion({ isComposing: true, key: 'Tab' })).toBe(false)
    expect(acceptsPromptSuggestion({ key: 'Tab' }, { menuOpen: true })).toBe(false)
    expect(acceptsPromptSuggestion({ key: 'Enter' })).toBe(false)
  })
})

const start = (turnId?: string) => ({ payload: turnId === undefined ? {} : { turn_id: turnId }, type: 'message.start' })
const complete = { payload: { text: 'done' }, type: 'message.complete' }
const suggestion = (text: string, turnId: string) => ({ payload: { text, turn_id: turnId }, type: 'prompt.suggestion' })

const feed = (...frames: { payload?: unknown; type: string }[]): PromptSuggestionTrack =>
  frames.reduce(trackPromptSuggestion, EMPTY_PROMPT_SUGGESTION)

const idle = { hasDraft: false }

describe('prompt suggestion track', () => {
  it('offers the suggestion for the newest finished turn', () => {
    expect(offeredPromptSuggestion(feed(start('t1'), complete, suggestion('run the tests', 't1')), idle)).toBe('run the tests')
  })

  it('drops a suggestion for an older turn, even one arriving late', () => {
    const track = feed(start('t1'), complete, start('t2'), complete, suggestion('stale', 't1'))

    expect(offeredPromptSuggestion(track, idle)).toBeNull()
  })

  it('drops a suggestion that arrives before its turn finished', () => {
    expect(offeredPromptSuggestion(feed(start('t1'), suggestion('early', 't1'), complete), idle)).toBeNull()
  })

  it('clears on the next turn start', () => {
    const track = feed(start('t1'), complete, suggestion('run it', 't1'), start('t2'))

    expect(offeredPromptSuggestion(track, idle)).toBeNull()
  })

  it('never accepts a suggestion when the turn carried no id', () => {
    expect(offeredPromptSuggestion(feed(start(), complete, suggestion('x', '')), idle)).toBeNull()
  })

  it('hides while there is a draft, the agent works or a prompt blocks, and comes back after', () => {
    const track = feed(start('t1'), complete, suggestion('ship it', 't1'))

    expect(offeredPromptSuggestion(track, { hasDraft: true })).toBeNull()
    expect(offeredPromptSuggestion(track, { busy: true, hasDraft: false })).toBeNull()
    expect(offeredPromptSuggestion(track, { blocked: true, hasDraft: false })).toBeNull()
    expect(offeredPromptSuggestion(track, idle)).toBe('ship it')
  })

  it('stays dismissed until the next turn brings a new one', () => {
    const dismissed = dismissPromptSuggestion(feed(start('t1'), complete, suggestion('a', 't1')))

    expect(offeredPromptSuggestion(dismissed, idle)).toBeNull()
    const next = [start('t2'), complete, suggestion('b', 't2')].reduce(trackPromptSuggestion, dismissed)

    expect(offeredPromptSuggestion(next, idle)).toBe('b')
  })

  it('ignores frames of other types and malformed payloads', () => {
    const track = feed(start('t1'), complete, { payload: {}, type: 'session.info' }, { payload: { text: 3, turn_id: 't1' }, type: 'prompt.suggestion' })

    expect(offeredPromptSuggestion(track, idle)).toBeNull()
  })
})

describe('accept keys', () => {
  it('accepts plain Tab and Right arrow', () => {
    expect(acceptsPromptSuggestion({ key: 'Tab' })).toBe(true)
    expect(acceptsPromptSuggestion({ key: 'ArrowRight' })).toBe(true)
  })

  it('leaves modified keys, IME composition and open menus alone', () => {
    expect(acceptsPromptSuggestion({ key: 'Tab', shiftKey: true })).toBe(false)
    expect(acceptsPromptSuggestion({ ctrlKey: true, key: 'ArrowRight' })).toBe(false)
    expect(acceptsPromptSuggestion({ isComposing: true, key: 'Tab' })).toBe(false)
    expect(acceptsPromptSuggestion({ key: 'Tab' }, { menuOpen: true })).toBe(false)
    expect(acceptsPromptSuggestion({ key: 'Enter' })).toBe(false)
  })
})
