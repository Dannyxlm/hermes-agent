// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { ITEM_INDEX_VERSION } from '@/app/artifacts/item-index-snapshot'
import type { HermesConnection } from '@/global'
import type { SessionInfo } from '@/types/hermes'

import {
  $itemIndex,
  _resetItemIndexForTests,
  activeItemIndexOwner,
  ensureChatIndexed,
  forgetItemIndexOwner,
  ownerIndex,
  ownerItems,
  persistOwner,
  recordChatMessages,
  refreshItemIndex
} from './item-index'
import { $connection } from './session'
import { $removedSessionIds } from './session-removal'

const listAllProfileSessions = vi.fn()
const getSessionMessages = vi.fn()

vi.mock('@/hermes', async () => ({
  ...(await vi.importActual('@/hermes')),
  listAllProfileSessions: (...args: unknown[]) => listAllProfileSessions(...args),
  getSessionMessages: (...args: unknown[]) => getSessionMessages(...args)
}))

const machine = (connectionId: string) =>
  ({ baseUrl: 'http://127.0.0.1:1', connectionId, isFullscreen: false, mode: 'remote' }) as HermesConnection

const row = (id: string, lastActive = 100, overrides: Partial<SessionInfo> = {}): SessionInfo =>
  ({
    id,
    title: `Chat ${id}`,
    profile: 'default',
    last_active: lastActive,
    message_count: 2,
    started_at: 1,
    ...overrides
  }) as SessionInfo

/** Every chat's transcript names one file after its id. */
function serveTranscripts() {
  getSessionMessages.mockImplementation(async (id: string) => ({
    session_id: id,
    messages: [{ role: 'assistant', timestamp: 500, content: `MEDIA:/work/${id}.md` }]
  }))
}

function serveList(rows: SessionInfo[]) {
  listAllProfileSessions.mockResolvedValue({ sessions: rows, limit: 30, offset: 0, total: rows.length })
}

const values = () => ownerItems(ownerIndex(activeItemIndexOwner()).snapshot).map(item => item.value)

/** A fresh window: memory gone, storage kept. */
function reopen() {
  Object.keys($itemIndex.get()).forEach(persistOwner)
  _resetItemIndexForTests()
}

beforeEach(() => {
  window.localStorage.clear()
  _resetItemIndexForTests()
  $connection.set(null)
  serveTranscripts()
})

afterEach(() => {
  vi.clearAllMocks()
  $removedSessionIds.set(new Set())
})

describe('item index', () => {
  it('stops before page two when the last automatic reader disappears and never stores a partial chat', async () => {
    const reader = new AbortController()

    getSessionMessages.mockImplementationOnce(async () => {
      reader.abort()

      return { messages: [{ role: 'assistant', content: 'MEDIA:/work/partial.md' }], pagination: { limit: 1 } }
    })
    await ensureChatIndexed(row('last-reader'), 'local', reader.signal)
    expect(getSessionMessages).toHaveBeenCalledTimes(1)
    expect(values()).toEqual([])
    await ensureChatIndexed(row('last-reader'))
    expect(values()).toEqual(['/work/last-reader.md'])
  })

  it('leaves no scan behind when a reader disappears before the first microtask', async () => {
    const reader = new AbortController()
    const first = ensureChatIndexed(row('fast-switch'), 'local', reader.signal)

    reader.abort()
    await first
    expect(getSessionMessages).not.toHaveBeenCalled()
    await ensureChatIndexed(row('fast-switch'))
    expect(values()).toEqual(['/work/fast-switch.md'])
  })

  it.each(['library', 'pane', 'remount'])('finishes a scan shared with a %s after one pane leaves', async kind => {
    const reader = new AbortController()
    const replacement = new AbortController()
    const firstPage = Promise.withResolvers<unknown>()
    const started = Promise.withResolvers<void>()

    getSessionMessages.mockImplementationOnce(() => {
      started.resolve()

      return firstPage.promise
    })
    const first = ensureChatIndexed(row('shared'), 'local', reader.signal)

    await started.promise
    if (kind === 'remount') {
      reader.abort()
    }

    const second = ensureChatIndexed(row('shared'), 'local', kind === 'library' ? undefined : replacement.signal)

    reader.abort()
    firstPage.resolve({ messages: [{ role: 'assistant', content: 'First' }], pagination: { limit: 1 } })
    await Promise.all([first, second])
    expect(getSessionMessages.mock.calls.map(call => call[2].offset)).toEqual([0, 1])
    expect(values()).toEqual(['/work/shared.md'])
  })

  it('shares a complete transcript with a Library refresh starting several pages into the pane scan', async () => {
    const chat = row('long', 100, { message_count: 1201 })
    const original = window.hermesDesktop
    const paused = Promise.withResolvers<void>()
    const resume = Promise.withResolvers<void>()
    const api = vi.fn(async ({ path }: { path: string }) => {
      const query = new URL(path, 'http://localhost').searchParams
      const offset = Number(query.get('offset'))
      const limit = Number(query.get('limit'))

      if (offset === 900) {
        paused.resolve()
        await resume.promise
      }

      return {
        session_id: chat.id,
        profile: chat.profile,
        messages: Array.from({ length: Math.min(limit, 1201 - offset) }, (_, i) => ({
          role: 'assistant',
          timestamp: offset + i + 1,
          content: i ? 'text' : `MEDIA:/work/${offset}.md`
        })),
        pagination: { limit, offset }
      }
    })

    serveList([chat])
    // Use the real GET coalescer. It can share an identical pending offset, but it cannot
    // recover already-settled pages for another caller starting at offset zero.
    getSessionMessages.mockImplementation((await import('@/api/sessions')).getSessionMessages)
    Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api }, writable: true })

    try {
      const panes = Promise.all([ensureChatIndexed(chat), ensureChatIndexed({ ...chat })])

      await Promise.race([paused.promise, panes])
      const library = refreshItemIndex()

      await Promise.resolve()
      resume.resolve()
      await Promise.all([panes, library])
    } finally {
      resume.resolve()
      Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: original, writable: true })
    }

    const offsets = Array.from({ length: 13 }, (_, i) => i * 100)

    expect(api).toHaveBeenCalledTimes(13)
    expect(getSessionMessages.mock.calls).toEqual(
      offsets.map(offset => ['long', 'default', { limit: 100, offset, order: 'oldest', includeCompacted: true }])
    )
    expect(values()).toEqual(offsets.reverse().map(offset => `/work/${offset}.md`))
  })

  it('collapses a burst of changed rows into one trailing read and never publishes the superseded page', async () => {
    const pending = Promise.withResolvers<unknown>()
    const started = Promise.withResolvers<void>()

    getSessionMessages.mockImplementationOnce(() => {
      started.resolve()

      return pending.promise
    })
    const first = ensureChatIndexed(row('changed'))

    await started.promise
    const newer = [200, 300, 400].map(activity => ensureChatIndexed(row('changed', activity)))

    const callsWhileWaiting = getSessionMessages.mock.calls.length

    pending.resolve({
      messages: [{ role: 'assistant', content: 'MEDIA:/work/superseded.md', timestamp: 1 }],
      pagination: { limit: 1 }
    })
    await Promise.all([first, ...newer])
    await ensureChatIndexed(row('changed', 400))

    expect(callsWhileWaiting).toBe(1)
    expect(getSessionMessages).toHaveBeenCalledTimes(2)
    expect(getSessionMessages.mock.calls.map(call => call[2].offset)).toEqual([0, 0])
    expect(values()).toEqual(['/work/changed.md'])
    expect(Object.values(ownerIndex('local').snapshot.chats)[0]?.marker).toBe('400:2')
  })

  it('keeps equivalent chat ids separate across owning indexes, connection pins and profiles', async () => {
    const a = row('same', 100, { connection_id: 'one' })
    const b = { ...a, connection_id: 'two' }
    const c = { ...a, profile: 'ops' }

    await Promise.all([ensureChatIndexed(a), ensureChatIndexed(b), ensureChatIndexed(c), ensureChatIndexed(a, 'one')])

    expect(getSessionMessages.mock.calls.map(call => call[1])).toEqual([
      { connectionId: 'one', profile: 'default' },
      { connectionId: 'two', profile: 'default' },
      { connectionId: 'one', profile: 'ops' },
      { connectionId: 'one', profile: 'default' }
    ])
    expect(Object.keys(ownerIndex('local').snapshot.chats)).toHaveLength(3)
    expect(Object.keys(ownerIndex('one').snapshot.chats)).toHaveLength(1)
  })

  it('does not merge a live artifact into a namesake on a different profile', async () => {
    await Promise.all([ensureChatIndexed(row('twin')), ensureChatIndexed(row('twin', 100, { profile: 'ops' }))])
    recordChatMessages({ connectionId: 'local', profile: 'ops', sessionId: 'twin' }, [
      { role: 'assistant', content: 'MEDIA:/work/ops.md', timestamp: 1000 }
    ])

    const chats = Object.values(ownerIndex('local').snapshot.chats)

    expect(chats.find(chat => chat.profile === 'ops')?.items.map(item => item.value)).toContain('/work/ops.md')
    expect(chats.find(chat => chat.profile === 'default')?.items.map(item => item.value)).toEqual(['/work/twin.md'])
  })

  it('does not let a slower list undo a newer pane scan', async () => {
    const list = Promise.withResolvers<unknown>()

    listAllProfileSessions.mockReturnValueOnce(list.promise)
    const refresh = refreshItemIndex()

    await Promise.resolve()
    await ensureChatIndexed(row('scanned', 200))
    list.resolve({ sessions: [row('scanned', 100)] })
    await refresh

    expect(getSessionMessages).toHaveBeenCalledTimes(1)
    expect(Object.values(ownerIndex('local').snapshot.chats)[0]?.marker).toBe('200:2')
  })

  it('reports a shared failure to Library without marking the chat read and permits a retry', async () => {
    serveList([row('broken')])
    getSessionMessages.mockRejectedValueOnce(new Error('temporarily unavailable'))
    await Promise.all([refreshItemIndex(), ensureChatIndexed(row('broken'))])

    expect(getSessionMessages).toHaveBeenCalledTimes(1)
    expect(ownerIndex('local').failures).toHaveLength(1)
    expect(values()).toEqual([])
    await ensureChatIndexed(row('broken'))
    expect(values()).toEqual(['/work/broken.md'])
  })

  it('drops the unpinned scan before another page can dial a different machine', async () => {
    getSessionMessages.mockImplementationOnce(async () => {
      $connection.set(machine('elsewhere'))

      return { messages: [{ role: 'assistant', content: 'MEDIA:/work/a.md', timestamp: 1 }], pagination: { limit: 1 } }
    })
    await ensureChatIndexed(row('a'))

    expect(getSessionMessages).toHaveBeenCalledTimes(1)
    expect(Object.keys(ownerIndex('local').snapshot.chats)).toHaveLength(0)
    expect(values()).toEqual([])
  })

  it('does not restore removed rows or forgotten indexes when an old page finishes', async () => {
    const pending = Promise.withResolvers<unknown>()

    getSessionMessages.mockReturnValue(pending.promise)
    const chat = ensureChatIndexed(row('gone'))
    const other = ensureChatIndexed(row('remote', 100, { connection_id: 'one' }), 'one')

    await Promise.resolve()
    $removedSessionIds.set(new Set(['gone']))
    forgetItemIndexOwner('one')
    pending.resolve({ messages: [{ role: 'assistant', content: 'MEDIA:/work/old.md', timestamp: 1 }] })
    await Promise.all([chat, other])

    expect($itemIndex.get().one).toBeUndefined()
    expect(values()).toEqual([])
  })

  it('keeps streamed items when the first history page arrives late', async () => {
    const pending = Promise.withResolvers<unknown>()

    getSessionMessages.mockReturnValueOnce(pending.promise)
    const first = ensureChatIndexed(row('live'))

    await Promise.resolve()
    recordChatMessages({ connectionId: 'local', profile: 'default', sessionId: 'live' }, [
      { role: 'assistant', content: 'MEDIA:/work/new.md', timestamp: 1000 }
    ])
    pending.resolve({ messages: [{ role: 'assistant', content: 'MEDIA:/work/first.md', timestamp: 1 }] })
    await first

    expect(values()).toEqual(['/work/new.md', '/work/first.md'])
  })

  it('paints the stored list on a cold open before any request', async () => {
    serveList([row('a'), row('b')])
    await refreshItemIndex()
    reopen()
    listAllProfileSessions.mockClear()
    getSessionMessages.mockClear()

    expect(values().sort()).toEqual(['/work/a.md', '/work/b.md'])
    expect(listAllProfileSessions).not.toHaveBeenCalled()
    expect(getSessionMessages).not.toHaveBeenCalled()
  })

  it('reads only the chats whose activity changed since the last check', async () => {
    const rows = Array.from({ length: 10 }, (_, index) => row(`c${index}`))

    serveList(rows)
    await refreshItemIndex()
    expect(getSessionMessages).toHaveBeenCalledTimes(10)

    getSessionMessages.mockClear()
    serveList(rows.map(entry => (entry.id === 'c4' ? { ...entry, last_active: 200, message_count: 4 } : entry)))
    await refreshItemIndex()

    expect(getSessionMessages.mock.calls.map(call => call[0])).toEqual(['c4'])
  })

  it('records a streamed item without reading the transcript again', async () => {
    serveList([row('live')])
    await refreshItemIndex()
    getSessionMessages.mockClear()

    recordChatMessages({ connectionId: 'local', profile: 'default', sessionId: 'live' }, [
      { role: 'assistant', content: 'Saved MEDIA:/work/report.pdf', timestamp: 900 }
    ])

    expect(values()).toContain('/work/report.pdf')
    expect(getSessionMessages).not.toHaveBeenCalled()
  })

  it('lists a file the agent made once, however many chats and spellings name it (#164214)', async () => {
    getSessionMessages.mockImplementation(async (id: string) => ({
      session_id: id,
      messages: [
        {
          role: 'tool',
          tool_name: 'write_file',
          timestamp: id === 'made' ? 500 : 600,
          content: JSON.stringify({ files_modified: [id === 'made' ? '/work/poem.md' : '/work/drafts/../poem.md'] })
        },
        { role: 'assistant', timestamp: 700, content: 'Saved it to /work//poem.md' }
      ]
    }))
    serveList([row('made'), row('again')])
    await refreshItemIndex()

    expect(values()).toEqual([expect.stringMatching(/^\/work\/.*poem\.md$/)])

    // A reopened window decodes the stored spelling to the same record a live mention makes.
    reopen()
    recordChatMessages({ connectionId: 'local', profile: 'default', sessionId: 'again' }, [
      {
        role: 'tool',
        tool_name: 'write_file',
        timestamp: 800,
        content: JSON.stringify({ files_modified: ['/work/poem.md'] })
      }
    ])

    const again = Object.values(ownerIndex(activeItemIndexOwner()).snapshot.chats).find(
      chat => chat.sessionId === 'again'
    )

    expect(again?.items).toHaveLength(1)
  })

  it('drops a deleted chat, and another window cannot write it back', async () => {
    serveList([row('keep'), row('gone')])
    await refreshItemIndex()
    persistOwner('local')

    const staleOtherWindow = window.localStorage.getItem('hermes:item-index:v1:local')

    $removedSessionIds.set(new Set(['gone']))
    expect(values()).toEqual(['/work/keep.md'])

    persistOwner('local')
    window.localStorage.setItem('hermes:item-index:v1:local', staleOtherWindow!)
    persistOwner('local')
    _resetItemIndexForTests()

    expect(values()).toEqual(['/work/keep.md'])
  })

  it('keeps two machines apart', async () => {
    $connection.set(machine('homelab'))
    serveList([row('remote-chat')])
    await refreshItemIndex()

    $connection.set(machine('laptop'))
    serveList([row('laptop-chat')])
    await refreshItemIndex()
    reopen()

    expect(values()).toEqual(['/work/laptop-chat.md'])
    $connection.set(machine('homelab'))
    expect(values()).toEqual(['/work/remote-chat.md'])
  })

  it('stops reading when the machine changes mid-refresh, writing nothing into the new one', async () => {
    serveList([row('first'), row('second')])
    getSessionMessages.mockImplementationOnce(async (id: string) => {
      $connection.set(machine('elsewhere'))

      return { session_id: id, messages: [{ role: 'assistant', content: 'MEDIA:/work/first.md', timestamp: 1 }] }
    })

    await refreshItemIndex()

    expect(getSessionMessages).toHaveBeenCalledTimes(1)
    expect(values()).toEqual([])
  })

  it('ignores a stored snapshot of another version, a corrupt one, and a malformed chat', () => {
    const key = 'hermes:item-index:v1:local'

    window.localStorage.setItem(key, '{not json')
    expect(values()).toEqual([])

    _resetItemIndexForTests()
    window.localStorage.setItem(key, JSON.stringify({ v: 99, chats: [], checkedAt: 1, removed: {} }))
    expect(values()).toEqual([])

    _resetItemIndexForTests()
    window.localStorage.setItem(
      key,
      JSON.stringify({
        v: ITEM_INDEX_VERSION,
        checkedAt: 1,
        removed: {},
        chats: [
          {
            s: 'ok',
            p: 'default',
            c: 'local',
            ti: 'Ok',
            a: 1,
            u: 1,
            m: '1:1',
            i: [{ k: 'file', v: '/a.md', h: 'file:///a.md', l: 'a.md', t: 1 }]
          },
          { s: 'bad', p: 'default', c: 'local', ti: 'Bad', a: 'yesterday', u: 1, m: null, i: [] },
          { s: 'mixed', p: 'default', c: 'local', ti: 'Mixed', a: 1, u: 1, m: null, i: [{ k: 'video', v: '/x' }, null] }
        ]
      })
    )

    expect(values()).toEqual(['/a.md'])
    expect(Object.keys($itemIndex.get().local!.snapshot.chats)).toHaveLength(2)
  })

  it('discards a v1 snapshot, which may list read paths, and rebuilds from the transcripts', async () => {
    window.localStorage.setItem(
      'hermes:item-index:v1:local',
      JSON.stringify({
        v: 1,
        checkedAt: 1,
        removed: {},
        chats: [
          {
            s: 'a',
            p: 'default',
            c: 'local',
            ti: 'Chat a',
            a: 100,
            u: 1,
            m: '100:2',
            i: [{ k: 'file', v: '/etc/read-only.md', h: 'file:///etc/read-only.md', l: 'read-only.md', t: 1 }]
          }
        ]
      })
    )

    expect(values()).toEqual([])

    serveList([row('a')])
    await refreshItemIndex()

    expect(getSessionMessages.mock.calls.map(call => call[0])).toEqual(['a'])
    expect(values()).toEqual(['/work/a.md'])
  })

  it('keeps a chat that left the list window out of the index across writes', async () => {
    serveList([row('a'), row('b')])
    await refreshItemIndex()
    persistOwner('local')

    serveList([row('a')])
    await refreshItemIndex()
    persistOwner('local')

    expect(values()).toEqual(['/work/a.md'])
    reopen()
    expect(values()).toEqual(['/work/a.md'])
  })

  it('does not rewrite a chat on every refresh when its row carries no activity', async () => {
    serveList([row('quiet', 100, { last_active: undefined })])
    await refreshItemIndex()

    const before = ownerIndex('local').snapshot.chats

    await refreshItemIndex()

    expect(ownerIndex('local').snapshot.chats).toEqual(before)
    expect(Object.values(ownerIndex('local').snapshot.chats)[0]!.lastActive).toBe(0)
  })

  it('keeps a chat whose profile could not be listed this time', async () => {
    serveList([row('a', 100, { profile: 'work' })])
    await refreshItemIndex()

    listAllProfileSessions.mockResolvedValue({ sessions: [], errors: [{ profile: 'work', error: 'locked' }] })
    await refreshItemIndex()

    expect(values()).toEqual(['/work/a.md'])
  })
})
