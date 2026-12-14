// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $gatewayReadyAt } from '@/store/live-sync'
import { $activeGatewayProfile, $profiles, $showAllProfiles } from '@/store/profile'
import { $projectTree } from '@/store/project-tree'
import { $gatewayState } from '@/store/session'

const refreshProjectTree = vi.hoisted(() => vi.fn(async () => undefined))
const scanAndRecordRepos = vi.hoisted(() => vi.fn(async () => undefined))

vi.mock('@/store/projects', async importOriginal => {
  const actual = await importOriginal<Record<string, unknown>>()

  return {
    ...actual,
    refreshProjectTree,
    scanAndRecordRepos
  }
})

import { useEnsurePaletteProjects } from './index'

describe('useEnsurePaletteProjects', () => {
  beforeEach(() => {
    refreshProjectTree.mockClear()
    scanAndRecordRepos.mockClear()
    $projectTree.set([])
    $gatewayState.set('open')
  })

  afterEach(() => {
    cleanup()
    $projectTree.set([])
    $gatewayState.set('closed')
  })

  it('refreshes the project tree and triggers repo discovery when palette opens with an empty tree', async () => {
    renderHook(() => useEnsurePaletteProjects())

    expect(refreshProjectTree).toHaveBeenCalledTimes(1)
    await waitFor(() => expect(scanAndRecordRepos).toHaveBeenCalledTimes(1))
  })

  it('skips tree refresh but still allows one-time repo discovery when projects already exist', () => {
    $projectTree.set([{ id: 'proj-1', label: 'Manual Workspace', path: '/srv/manual', repos: [], sessionCount: 0 }])

    renderHook(() => useEnsurePaletteProjects())

    expect(refreshProjectTree).not.toHaveBeenCalled()
    expect(scanAndRecordRepos).toHaveBeenCalledTimes(1)
  })

  it('follows actual scope and socket changes only while the palette is open', async () => {
    const previous = $activeGatewayProfile.get()
    const ready = $gatewayReadyAt.get()
    const profiles = $profiles.get()
    // The persisted All setting stays hidden with only one listed profile.
    const wasAll = $showAllProfiles.get()
    $profiles.set([{ name: 'default', is_default: true } as never])
    $showAllProfiles.set(true)
    const palette = renderHook(() => useEnsurePaletteProjects())

    try {
      await act(async () => {
        $profiles.set([...$profiles.get()])
      })
      expect(refreshProjectTree).toHaveBeenCalledOnce()
      await act(async () => {
        $activeGatewayProfile.set('coder')
      })
      expect(refreshProjectTree).toHaveBeenCalledTimes(2)
      await act(async () => {
        $gatewayReadyAt.set((ready ?? 0) + 1)
      })
      expect(refreshProjectTree).toHaveBeenCalledTimes(3)
      palette.unmount()
    } finally {
      await act(async () => {
        $activeGatewayProfile.set(previous)
        $profiles.set(profiles)
        $showAllProfiles.set(wasAll)
        $gatewayReadyAt.set(ready)
      })
    }

    expect(refreshProjectTree).toHaveBeenCalledTimes(3)
  })

  it('does nothing while the gateway is not open', () => {
    $gatewayState.set('closed')

    renderHook(() => useEnsurePaletteProjects())

    expect(refreshProjectTree).not.toHaveBeenCalled()
    expect(scanAndRecordRepos).not.toHaveBeenCalled()
  })
})
