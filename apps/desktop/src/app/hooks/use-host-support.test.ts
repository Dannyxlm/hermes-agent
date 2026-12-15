// @vitest-environment jsdom
import { focusManager, QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { createElement, type ReactNode } from 'react'
import { describe, expect, it, vi } from 'vitest'

import type * as HermesApi from '@/hermes'
import { getStatus } from '@/hermes'
import type { StatusResponse } from '@/types/hermes'

import { hostSupportFromStatus, useHostSupport } from './use-host-support'

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<typeof HermesApi>()),
  getStatus: vi.fn()
}))

const statusWith = (fields: Partial<StatusResponse>) => fields as StatusResponse

describe('hostSupportFromStatus', () => {
  it('keeps every control for an older backend or a status that has not answered', () => {
    for (const status of [undefined, null, {}, { version: '0.1' }]) {
      // Except a removal: a backend that does not name `config_unset` keeps what it is asked to drop.
      expect(hostSupportFromStatus(status)).toEqual({ configFile: true, configUnset: [], realBrowserProfile: true })
    }
  })

  it('turns off only what the backend says it cannot do', () => {
    expect(hostSupportFromStatus({ config_file_tooling: false, real_browser_profile: true })).toEqual({
      configFile: false,
      configUnset: [],
      realBrowserProfile: true
    })
    expect(hostSupportFromStatus({ config_file_tooling: true, real_browser_profile: false })).toEqual({
      configFile: true,
      configUnset: [],
      realBrowserProfile: false
    })
  })
})

describe('useHostSupport', () => {
  it('sets refetchOnWindowFocus: true so focus skips fresh queries within 60s and refetches once stale', async () => {
    // The app's QueryClient sets refetchOnWindowFocus: false globally (lib/query-client);
    // host-support opts into refetchOnWindowFocus: true so focus bursts within 60s are free
    // while returning after >60s still picks up newly-installed browsers or host changes.
    let now = 1_000_000
    const nowSpy = vi.spyOn(Date, 'now').mockImplementation(() => now)
    const client = new QueryClient({ defaultOptions: { queries: { refetchOnWindowFocus: false, retry: false } } })
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children)

    try {
      vi.mocked(getStatus).mockResolvedValueOnce(
        statusWith({ real_browser_profile: false, real_browser_profile_blocker: 'no_profile' })
      )

      const { result } = renderHook(() => useHostSupport(), { wrapper })
      await waitFor(() => expect(result.current.realBrowserProfile).toBe(false))
      expect(getStatus).toHaveBeenCalledTimes(1)

      const observer = client.getQueryCache().getAll()[0]?.observers[0]
      expect(observer?.options.refetchOnWindowFocus).toBe(true)

      // Focus inside the 60s staleTime window does NOT refetch.
      vi.mocked(getStatus).mockResolvedValue(statusWith({ real_browser_profile: true }))
      act(() => {
        focusManager.setFocused(false)
        focusManager.setFocused(true)
      })

      await Promise.resolve()
      expect(getStatus).toHaveBeenCalledTimes(1)
      expect(result.current.realBrowserProfile).toBe(false)

      // Focus after the 60s staleTime window DOES refetch even though the client default is false.
      now += 61_000
      act(() => {
        focusManager.setFocused(false)
        focusManager.setFocused(true)
      })

      await waitFor(() => expect(result.current.realBrowserProfile).toBe(true))
      expect(getStatus).toHaveBeenCalledTimes(2)
    } finally {
      nowSpy.mockRestore()
      client.clear()
    }
  })

  it('says it is pending until the first status read settles, answered or failed', async () => {
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    const wrapper = ({ children }: { children: ReactNode }) => createElement(QueryClientProvider, { client }, children)
    const answer = Promise.withResolvers<StatusResponse>()
    vi.mocked(getStatus).mockReturnValueOnce(answer.promise)

    const { result } = renderHook(() => useHostSupport(), { wrapper })
    expect(result.current).toMatchObject({ configFile: true, pending: true })

    answer.reject(new Error('older backend'))
    // A failed read keeps every control, as an older backend that never answers the field does.
    await waitFor(() => expect(result.current).toMatchObject({ configFile: true, pending: false }))
    client.clear()
  })
})
