import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { composerTextEdges, createComposerStoreWriter } from '@/app/chat/composer/composer-store-writer'

import { createThreadSignatureCache } from './list'
import { createUserIdsSignatureCache } from './timeline'

describe('O(1) thread list & timeline signature caches', () => {
  it('reuses cached signatures on unchanged refs and tail streaming while detecting same-length edits and history replacement', () => {
    const cache = createThreadSignatureCache()
    const userIds = createUserIdsSignatureCache()

    const m1 = { content: [{ text: 'hello', type: 'text' }], id: 'u1', role: 'user' }
    const m2 = { content: [{ text: 'world', type: 'text' }], id: 'a1', role: 'assistant' }
    const initial = [m1, m2]

    const s0 = cache.structural(initial)
    const w0 = cache.weight(initial)
    const i0 = cache.identity(initial)
    const u0 = userIds(initial)

    expect(s0).toBe('0:u1:user\n1:a1:assistant')
    expect(u0).toBe('u1')

    // Unchanged reference (composer typing): O(1) hit
    expect(cache.structural(initial)).toBe(s0)
    expect(cache.weight(initial)).toBe(w0)
    expect(cache.identity(initial)).toBe(i0)
    expect(userIds(initial)).toBe(u0)

    // Tail-only assistant streaming delta: same structural/identity/userIds
    const m2Streamed = { content: [{ text: 'world streaming more tokens', type: 'text' }], id: 'a1', role: 'assistant' }
    const streamed = [m1, m2Streamed]
    expect(cache.structural(streamed)).toBe(s0)
    expect(cache.identity(streamed)).toBe(i0)
    expect(userIds(streamed)).toBe(u0)

    // Append a new user message
    const m3 = { content: [{ text: 'follow up', type: 'text' }], id: 'u2', role: 'user' }
    const appended = [m1, m2Streamed, m3]
    expect(cache.structural(appended)).toBe('0:u1:user\n1:a1:assistant\n2:u2:user')
    expect(userIds(appended)).toBe('u1\nu2')

    // Same-length edit in the middle (replaces m1 with a new user message id)
    const m1Edited = { content: [{ text: 'edited', type: 'text' }], id: 'u1-edited', role: 'user' }
    const sameLenEdit = [m1Edited, m2Streamed, m3]
    expect(cache.structural(sameLenEdit)).toBe('0:u1-edited:user\n1:a1:assistant\n2:u2:user')
    expect(userIds(sameLenEdit)).toBe('u1-edited\nu2')

    // Full history replacement (same length, completely different session)
    const replaced = [
      { content: [{ text: 'other 1', type: 'text' }], id: 'x1', role: 'user' },
      { content: [{ text: 'other 2', type: 'text' }], id: 'x2', role: 'assistant' },
      { content: [{ text: 'other 3', type: 'text' }], id: 'x3', role: 'user' }
    ]
    expect(cache.structural(replaced)).toBe('0:x1:user\n1:x2:assistant\n2:x3:user')
    expect(userIds(replaced)).toBe('x1\nx3')
  })

  it('updates identity() when durable metadata.custom.rowId or part.sourceRowId binds on the tail message', () => {
    const cache = createThreadSignatureCache()
    const u1 = { content: [{ text: 'prompt', type: 'text' }], id: 'u1', role: 'user' }
    const a1Live = { content: [{ text: 'streaming...', type: 'text' }], id: 'assistant-stream-1', role: 'assistant' }

    const sigLive = cache.identity([u1, a1Live])
    expect(sigLive).toBe('u1\t\nassistant-stream-1\t')

    // Live turn binds its durable rowId via metadata.custom.rowId under the same id
    const a1WithRowId = {
      content: [{ text: 'streaming done', type: 'text' }],
      id: 'assistant-stream-1',
      metadata: { custom: { rowId: 42 } },
      role: 'assistant'
    }
    const sigWithRowId = cache.identity([u1, a1WithRowId])
    expect(sigWithRowId).toBe('u1\t\nassistant-stream-1\t42')

    // Additional part sourceRowId binds on the tail message under the same id
    const a1WithPartSourceRowId = {
      content: [
        { sourceRowId: 42, text: 'part 1', type: 'text' },
        { sourceRowId: 43, text: 'part 2', type: 'text' }
      ],
      id: 'assistant-stream-1',
      metadata: { custom: { rowId: 42 } },
      role: 'assistant'
    }
    const sigWithPartRow = cache.identity([u1, a1WithPartSourceRowId])
    expect(sigWithPartRow).toBe('u1\t\nassistant-stream-1\t42,43')
  })
})

describe('isolated composer draft atom preserving flush edges', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('updates isolated draft atom on every keystroke while flushing assistant-ui store only on edge flips or idle', () => {
    const write = vi.fn()
    const writer = createComposerStoreWriter(write, 100)
    const seenDrafts: string[] = []
    const unsub = writer.draft.listen(val => seenDrafts.push(val))

    writer.typing('a') // edge: empty -> non-empty
    writer.typing('ab') // no edge flip
    writer.typing('abc') // no edge flip
    writer.typing('abc\n') // trailing newline trimmed, no hard-newline edge yet
    writer.typing('abc\nd') // edge: hard newline!

    expect(seenDrafts).toEqual(['a', 'ab', 'abc', 'abc\n', 'abc\nd'])
    expect(write.mock.calls).toEqual([['a'], ['abc\nd']])

    // `?` sigil edge
    writer.typing('?')
    expect(write.mock.calls).toEqual([['a'], ['abc\nd'], ['?']])
    expect(composerTextEdges('?')).not.toBe(composerTextEdges('a'))

    // slash command edge
    writer.typing('/help')
    expect(write.mock.calls).toEqual([['a'], ['abc\nd'], ['?'], ['/help']])

    // flush on idle
    writer.typing('/help me')
    expect(writer.pending()).toBe(true)
    vi.advanceTimersByTime(100)
    expect(writer.pending()).toBe(false)
    expect(write).toHaveBeenLastCalledWith('/help me')

    unsub()
  })
})
