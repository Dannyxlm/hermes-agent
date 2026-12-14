import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, expect, it, vi } from 'vitest'

import { PaneVisibleContext } from '@/components/pane-shell/pane-visibility'
import { _resetItemIndexForTests } from '@/store/item-index'

import { useItemIndex } from './use-item-index'

const list = vi.hoisted(() => vi.fn(async () => ({ sessions: [], total: 0 })))
vi.mock('@/hermes', async () => ({ ...(await vi.importActual('@/hermes')), listAllProfileSessions: list }))

afterEach(() => {
  cleanup()
  _resetItemIndexForTests()
  window.localStorage.clear()
  vi.restoreAllMocks()
  vi.clearAllMocks()
})

it('leaves an inactive Library tab alone on mount and focus but preserves Refresh', async () => {
  const { result } = renderHook(() => useItemIndex(), {
    wrapper: ({ children }: { children: ReactNode }) => (
      <PaneVisibleContext.Provider value={false}>{children}</PaneVisibleContext.Provider>
    )
  })

  await act(async () => {
    window.dispatchEvent(new Event('focus'))
  })
  expect(list).not.toHaveBeenCalled()
  await act(() => result.current.refresh())
  expect(list).toHaveBeenCalledTimes(1)
})

it('checks once on return to a visible tab even without a separate focus event', async () => {
  const visibility = vi.spyOn(window.document, 'visibilityState', 'get').mockReturnValue('hidden')

  const { result } = renderHook(() => useItemIndex())

  await act(async () => {
    window.dispatchEvent(new Event('focus'))
  })
  expect(list).not.toHaveBeenCalled()
  visibility.mockReturnValue('visible')
  await act(async () => {
    window.document.dispatchEvent(new Event('visibilitychange'))
  })
  await waitFor(() => expect(result.current.checkedAt).toBeTypeOf('number'))
  await act(async () => {
    window.dispatchEvent(new Event('focus'))
  })
  expect(list).toHaveBeenCalledTimes(1)
})
