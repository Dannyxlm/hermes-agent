// @vitest-environment jsdom
import { queryClient } from '@hermes/plugin-sdk'
import { QueryClientProvider, QueryObserver } from '@tanstack/react-query'
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

import { $boardSlug, bindApi, boardKey, boardKeyPrefix } from './api'
import { useBoardActivity } from './use-board-activity'

const storage = {
  get: <T,>(key: string, fallback: T) => (key === 'boardSlug' ? ('ops' as T) : fallback),
  remove: vi.fn(),
  set: vi.fn()
}
const board = (n: number) => ({
  columns: [{ name: 'running', tasks: Array.from({ length: n }, () => ({})) }],
  latest_event_id: 32
})

let dispose: (() => void) | undefined

function connect(read: (path: string) => unknown) {
  for (const slug of ['ops', 'other']) {
    queryClient.setQueryData(boardKey('local', slug, false), board(1))
  }

  dispose = bindApi(async path => await read(path) as never, storage, () => vi.fn())
}

function mount() {
  return renderHook(() => useBoardActivity(), {
    wrapper: ({ children }: { children: ReactNode }) =>
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  })
}

afterEach(() => {
  cleanup()
  dispose?.()
  $boardSlug.set('')
  vi.restoreAllMocks()
  queryClient.clear()
})

it('uses scoped status totals without hydrating every card or disturbing the event cursor', async () => {
  const read = vi.fn(() => ({ by_status: { running: 3 } }))
  connect(read)
  const { result } = mount()
  await waitFor(() => expect(result.current).toEqual({ ready: 0, running: 3 }))
  expect(read.mock.calls).toEqual([['/stats?board=ops']])
  read.mockReturnValue({ by_status: { running: 6 } })
  await act(async () => {
    await queryClient.invalidateQueries({ queryKey: boardKeyPrefix('local') })
  })
  await waitFor(() => expect(result.current.running).toBe(6))
  expect(read).toHaveBeenCalledTimes(2)
  expect(queryClient.getQueryData(boardKey('local', 'ops', false))).toEqual(board(1))
})

it.each([false, true])('shares the mounted board, including optimistic moves, archived=%s', async archived => {
  const read = vi.fn(() => ({ by_status: { ready: 9, running: 2 } }))
  connect(read)
  const key = boardKey('local', 'ops', archived)
  queryClient.setQueryData(key, board(4))
  const page = new QueryObserver(queryClient, { queryFn: async () => board(4), queryKey: key, staleTime: Infinity })
  const unsubscribe = page.subscribe(() => undefined)
  try {
    const { result } = mount()
    expect(result.current.running).toBe(4)
    act(() => { queryClient.setQueryData(key, board(5)) })
    await waitFor(() => expect(result.current.running).toBe(5))
    expect(read).not.toHaveBeenCalled()
    act(() => unsubscribe())
    await waitFor(() => expect(result.current).toEqual({ ready: 9, running: 2 }))
    expect(read.mock.calls).toEqual([['/stats?board=ops']])
  } finally {
    unsubscribe()
  }
})

it('keeps the original count on gateways without /stats', async () => {
  const read = vi.fn((path: string) => {
    if (path.startsWith('/stats')) {
      throw new Error('404')
    }

    return board(5)
  })
  connect(read)
  const { result } = mount()
  await waitFor(() => expect(result.current.running).toBe(5))
  expect(read.mock.calls).toEqual([['/stats?board=ops'], ['/board?board=ops']])
})

it('ignores a late 404 after switching boards without replaying the old request against the new slug', async () => {
  let reject!: (reason: Error) => void
  const held = new Promise((_, fail) => { reject = fail })
  const read = vi.fn((path: string) => path.endsWith('=ops') ? held : { by_status: { ready: 4 } })
  connect(read)
  const { result } = mount()
  await waitFor(() => expect(read).toHaveBeenCalledTimes(1))
  act(() => { $boardSlug.set('other') })
  await waitFor(() => expect(result.current.ready).toBe(4))
  await act(async () => { reject(new Error('404')) })
  expect(read.mock.calls).toEqual([['/stats?board=ops'], ['/stats?board=other']])
  expect(result.current).toEqual({ ready: 4, running: 0 })
})
