import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ProfileRoute, RosterRow } from './types'

const state = {
  connectionId: atom('local'),
  gateway: atom('open'),
  profile: atom('default'),
  sidebarLoading: atom(false)
}
const roster = atom<RosterRow[]>([])
const rooms = atom({})
const list = vi.fn()
const hide = vi.fn()

vi.mock('@hermes/plugin-sdk', () => ({
  host: { listPersistedSessions: list, setPersistedSessionHidden: hide, state }
}))
vi.mock('./data', () => ({ $lastRoster: roster }))
vi.mock('./canonical-chat', () => ({ PROFILE_SESSION_LIST_LIMIT: 200 }))
vi.mock('./group-chat', () => ({ $groupChats: rooms }))

const { startHideSweepScheduler } = await import('./session-sweep')

const bots = (connectionId: string, count: number) =>
  Array.from({ length: count }, (_, i) => ({ connectionId, name: `agent-${i}`, sourceScoped: true }))
const nextTurn = () => vi.advanceTimersByTimeAsync(0)
const owner = (route: ProfileRoute) => `${route.connectionId}:${route.targetProfile}`
let dispose: () => void

function start() {
  startHideSweepScheduler({ onDispose: stop => (dispose = stop) })
}

function blocker() {
  let release!: () => void
  const promise = new Promise<void>(resolve => (release = resolve))

  return { promise, release }
}

beforeEach(() => {
  vi.useFakeTimers()
  state.gateway.set('open')
  state.sidebarLoading.set(false)
  state.connectionId.set('local')
  state.profile.set('default')
  roster.set(bots('local', 8))
  rooms.set({})
  list.mockReset().mockResolvedValue({ sessions: [] })
  hide.mockReset().mockResolvedValue({ ok: true })
})

afterEach(() => {
  dispose()
  vi.useRealTimers()
})

describe('background visibility sweep', () => {
  it('coalesces cold startup and open, keeps room hides urgent, and waits for the foreground lists', async () => {
    rooms.set({ core: { sessions: { mentor: 'room-id' } } })
    state.gateway.set('closed')
    state.sidebarLoading.set(true)
    start()
    await nextTurn()
    expect(list).not.toHaveBeenCalled()

    state.gateway.set('open')
    await nextTurn()
    expect(hide).toHaveBeenCalledWith(expect.objectContaining({ connectionId: 'local' }), {
      hidden: true,
      profile: 'mentor',
      sessionId: 'room-id'
    })
    expect(list).not.toHaveBeenCalled()
    state.sidebarLoading.set(false)
    await nextTurn()
    expect(list).toHaveBeenCalledTimes(8)
    expect(hide).toHaveBeenCalledTimes(1)
    state.sidebarLoading.set(true)
    state.sidebarLoading.set(false)
    await nextTurn()
    expect(list).toHaveBeenCalledTimes(8)
  })

  it('limits each gateway to two reads, progresses independently and survives a failed profile', async () => {
    const slow = blocker()
    const others = blocker()
    roster.set([...bots('a', 8), ...bots('b', 4)])
    list.mockImplementation(async (route: ProfileRoute) => {
      await (route.connectionId === 'a' ? slow : others).promise
      if (owner(route) === 'a:agent-3') {
        throw new Error('offline')
      }

      return {
        sessions: [
          { id: 'same', started_at: 1, title: 'Bot Chat' },
          { id: 'mine', started_at: 1, title: 'My notes' },
          { id: 'draft', started_at: Date.now() / 1000, title: 'Agent Inbox' }
        ]
      }
    })
    start()
    await nextTurn()
    expect(list.mock.calls.map(([route]) => owner(route))).toEqual(['a:agent-0', 'a:agent-1', 'b:agent-0', 'b:agent-1'])
    others.release()
    await nextTurn()
    expect(hide.mock.calls.map(([route]) => owner(route))).toEqual(bots('b', 4).map(bot => `b:${bot.name}`))
    slow.release()
    await nextTurn()
    const expected = roster.get().map(bot => `${bot.connectionId}:${bot.name}`)
    expect(list.mock.calls.map(([route]) => owner(route)).sort()).toEqual(expected)
    expect(
      list.mock.calls.every(
        ([route, options]) => options.titlesOnly && options.limit === 200 && options.profile === route.targetProfile
      )
    ).toBe(true)
    expect(hide.mock.calls.map(([route]) => owner(route)).sort()).toEqual(expected.filter(key => key !== 'a:agent-3'))
    expect(
      hide.mock.calls.every(
        ([route, body]) => body.sessionId === 'same' && body.profile === route.targetProfile && body.hidden
      )
    ).toBe(true)
  })

  it('uses one trailing pass with the latest owner after repeated opens', async () => {
    const gate = blocker()
    list.mockImplementationOnce(async () => {
      await gate.promise

      return { sessions: [{ id: 'same', started_at: 1, title: 'Bot Chat' }] }
    })
    roster.set(bots('a', 1))
    start()
    await nextTurn()
    for (const connection of ['b', 'a', 'c']) {
      state.gateway.set('closed')
      state.connectionId.set(connection)
      state.profile.set(connection)
      roster.set(bots(connection, 1))
      state.gateway.set('open')
      await nextTurn()
    }
    expect(list).toHaveBeenCalledTimes(1)
    gate.release()
    await vi.advanceTimersByTimeAsync(1)
    expect(list.mock.calls.map(([route]) => owner(route))).toEqual(['a:agent-0', 'c:agent-0'])
    expect(hide.mock.calls.map(([route]) => owner(route))).toEqual(['a:agent-0'])
  })

  it('stops queued reads and late mutations when the plugin is disposed', async () => {
    const gate = blocker()
    list.mockImplementation(async () => {
      await gate.promise

      return { sessions: [{ id: 'late', started_at: 1, title: 'Bot Chat' }] }
    })
    start()
    await nextTurn()
    dispose()
    state.gateway.set('closed')
    state.gateway.set('open')
    gate.release()
    await vi.advanceTimersByTimeAsync(1)
    expect(list).toHaveBeenCalledTimes(2)
    expect(hide).not.toHaveBeenCalled()
  })
})
