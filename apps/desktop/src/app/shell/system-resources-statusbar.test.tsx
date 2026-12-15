import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $localModelsEnabled } from '@/store/local-models-flag'
import { $connection } from '@/store/session'
import { $statusbarHiddenIds, STATUSBAR_HIDDEN_BY_DEFAULT } from '@/store/statusbar-prefs'

// The poll fires getLocalHardware() every 5s while the item is shown; the
// backend spawns nvidia-smi per poll, so a hidden window must stop polling
// entirely and resume on visibilitychange (#120262).
const { getLocalHardware } = vi.hoisted(() => ({
  getLocalHardware: vi.fn().mockResolvedValue({
    gpu_name: 'NVIDIA Test GPU',
    gpu_util_percent: 10,
    vram_total_bytes: 8 << 30,
    vram_used_bytes: 1 << 30,
    vram_usable_bytes: 6 << 30,
    ram_total_bytes: 32 << 30,
    ram_available_bytes: 16 << 30,
    uma: false
  })
}))

vi.mock('@/hermes', () => ({ getLocalHardware }))

import { useSystemResourcesStatusbarItem } from './system-resources-statusbar'

describe('system-resources statusbar polling', () => {
  beforeEach(() => {
    vi.spyOn(window.document, 'hasFocus').mockReturnValue(true)
    $connection.set({ mode: 'local' } as never)
  })

  afterEach(() => {
    vi.useRealTimers()
    getLocalHardware.mockClear()
    vi.restoreAllMocks()
    $connection.set(null)
    $statusbarHiddenIds.set([...STATUSBAR_HIDDEN_BY_DEFAULT])
    $localModelsEnabled.set(true)
  })

  async function renderShown() {
    $localModelsEnabled.set(true)
    $statusbarHiddenIds.set([])

    const { unmount } = renderHook(() => useSystemResourcesStatusbarItem())

    // Mount poll, plus nothing scheduled while the window is visible-but-idle
    // beyond the immediate one (POLL_MS is 5s; the fake timers below avoid it).
    await waitFor(() => expect(getLocalHardware).toHaveBeenCalled())

    return { unmount }
  }

  it('does not poll while the document is hidden', async () => {
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)

    // Mounted while hidden: the mount poll bails out, so no call is expected —
    // give the effect a tick and assert the spawn never happened.
    $localModelsEnabled.set(true)
    $statusbarHiddenIds.set([])
    const { unmount } = renderHook(() => useSystemResourcesStatusbarItem())
    await act(async () => {})

    expect(getLocalHardware).not.toHaveBeenCalled()

    // Even the visibilitychange resume path must stay quiet while hidden.
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })

    expect(getLocalHardware).not.toHaveBeenCalled()
    unmount()
  })

  it('resumes polling when the window becomes visible again', async () => {
    vi.spyOn(document, 'hidden', 'get').mockReturnValue(true)

    $localModelsEnabled.set(true)
    $statusbarHiddenIds.set([])
    const { unmount } = renderHook(() => useSystemResourcesStatusbarItem())
    await act(async () => {})
    expect(getLocalHardware).not.toHaveBeenCalled()

    vi.spyOn(document, 'hidden', 'get').mockReturnValue(false)
    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })

    await waitFor(() => expect(getLocalHardware).toHaveBeenCalledTimes(1))
    unmount()
  })

  it('retains a single timer when a visible window resumes mid-request', async () => {
    vi.useFakeTimers()
    $localModelsEnabled.set(true)
    $statusbarHiddenIds.set([])
    const doc = globalThis.document
    const visibility = vi.spyOn(doc, 'hidden', 'get').mockReturnValue(false)
    let resolve!: (value: null) => void
    getLocalHardware.mockReturnValueOnce(new Promise(done => {
      resolve = done
    }))
    const { unmount } = renderHook(() => useSystemResourcesStatusbarItem())
    try {
      await act(async () => {
        visibility.mockReturnValue(true)
        doc.dispatchEvent(new Event('visibilitychange'))
        visibility.mockReturnValue(false)
        doc.dispatchEvent(new Event('visibilitychange'))
        resolve(null)
      })
      expect(getLocalHardware).toHaveBeenCalledTimes(1)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(15_000)
      })
      expect(getLocalHardware).toHaveBeenCalledTimes(4)
      visibility.mockReturnValue(true)
      await act(async () => {
        await vi.advanceTimersByTimeAsync(10_000)
      })
      expect(getLocalHardware).toHaveBeenCalledTimes(4)
    } finally {
      unmount()
    }
  })

  it('stops polling and removes the listener on unmount', async () => {
    const { unmount } = await renderShown()
    getLocalHardware.mockClear()

    unmount()

    await act(async () => {
      document.dispatchEvent(new Event('visibilitychange'))
    })

    expect(getLocalHardware).not.toHaveBeenCalled()
  })

  it('returns null and runs zero timers or polls when not on a local gateway', async () => {
    vi.useFakeTimers()
    $localModelsEnabled.set(true)
    $statusbarHiddenIds.set([])
    $connection.set({ mode: 'remote', connectionId: 'cloud-1' } as never)

    const { result, unmount } = renderHook(() => useSystemResourcesStatusbarItem())
    expect(result.current).toBeNull()

    await act(async () => {
      await vi.advanceTimersByTimeAsync(15_000)
    })

    expect(getLocalHardware).not.toHaveBeenCalled()
    expect(vi.getTimerCount()).toBe(0)

    $connection.set(null)
    expect(result.current).toBeNull()
    unmount()
  })

  it('skips local polling while unfocused even when visible, and polls when focus returns', async () => {
    const focusSpy = vi.spyOn(window.document, 'hasFocus').mockReturnValue(false)
    $localModelsEnabled.set(true)
    $statusbarHiddenIds.set([])

    const { unmount } = renderHook(() => useSystemResourcesStatusbarItem())
    await act(async () => {})
    expect(getLocalHardware).not.toHaveBeenCalled()

    focusSpy.mockReturnValue(true)
    await act(async () => {
      window.dispatchEvent(new Event('focus'))
    })

    await waitFor(() => expect(getLocalHardware).toHaveBeenCalledTimes(1))
    unmount()
  })
})
