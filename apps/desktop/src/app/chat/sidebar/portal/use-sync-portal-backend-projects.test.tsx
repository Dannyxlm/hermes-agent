import { act, renderHook } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { STARTUP_REQUEST_TIMEOUT_MS } from '@/api/client'
import type { AgentSidebarOwner } from '@/store/agent-sidebar-preferences'
import { notifyProjectsChanged, notifySessionsChanged, resetLiveSync } from '@/store/live-sync'
import * as sync from '@/store/portal-projects-sync'
import { $projects, $projectTreeLoading } from '@/store/projects'
import { $sessionsLoading } from '@/store/session'
import { $sidebarSnapshotRefreshing } from '@/store/sidebar-snapshot'
import { deferred } from '@/test/deferred'

import { useSyncPortalBackendProjects } from './use-sync-portal-backend-projects'

const owners = (connectionId: string, count: number) =>
  Array.from({ length: count }, (_, i) => ({ connectionId, profile: `owner-${i}` }))
const key = (owner: AgentSidebarOwner) => `${owner.connectionId}:${owner.profile}`

beforeEach(() => {
  vi.useFakeTimers()
  vi.spyOn(window.document, 'hasFocus').mockReturnValue(true)
  $sessionsLoading.set(false)
  $sessionsLoading.set(true)
  $projectTreeLoading.set(true)
})

afterEach(() => {
  vi.restoreAllMocks()
  vi.useRealTimers()
  resetLiveSync()
  $projectTreeLoading.set(false)
  $sidebarSnapshotRefreshing.set(false)
})

it('queues the cursor owner before discovery while ordinary chat-only notices stay quiet', async () => {
  $sessionsLoading.set(false)
  $projectTreeLoading.set(false)
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue()
  const all = owners('vps', 2)
  const view = renderHook(() => useSyncPortalBackendProjects('open', all, new Map(), 'vps', 'owner-0'))
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  run.mockClear()
  notifySessionsChanged({ changes: [{ profile: 'owner-0', seq: 1, session_ids: ['chat'] }] }, all[0])
  notifySessionsChanged({ profile: 'owner-1', cursor: 'c1' }, all[1])
  await act(async () => { await vi.advanceTimersByTimeAsync(800) })
  expect(run.mock.calls.map(([owner]) => key(owner))).toEqual(['vps:owner-1'])
  view.unmount()
})

it('holds the queued tree while unfocused and drains it on focus', async () => {
  vi.mocked(window.document.hasFocus).mockReturnValue(false)
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue()
  const all = owners('vps', 1)
  const view = renderHook(() => useSyncPortalBackendProjects('open', all, new Map(), 'vps', 'owner-0'))
  expect(run).not.toHaveBeenCalled()
  vi.mocked(window.document.hasFocus).mockReturnValue(true)
  await act(async () => { window.dispatchEvent(new Event('focus')) })
  expect(run).toHaveBeenCalledOnce()
  view.unmount()
})

it('runs the active owner first and gives each gateway two background slots after both foreground reads', async () => {
  const local = owners('local', 8)
  const remote = owners('other', 3)
  const selected = local[7]!
  const alias = { ...selected, targetProfile: selected.profile, profile: 'alias' }
  const blocked = deferred()
  const calls: string[] = []
  vi.spyOn(sync, 'syncPortalAgentProjects').mockImplementation(async owner => {
    calls.push(key(owner))
    if (owner.connectionId === 'local' && owner.profile !== selected.profile) {
      await blocked.promise
    }
  })
  const view = renderHook(() =>
    useSyncPortalBackendProjects('open', [...local, alias, ...remote], new Map(), 'local', selected.profile)
  )
  expect(calls).toEqual([key(selected)])
  await act(async () => {
    $sessionsLoading.set(false)
  })
  expect(calls).toEqual([key(selected)])
  await act(async () => {
    $projectTreeLoading.set(false)
  })
  expect(calls).toEqual([key(selected), key(local[0]!), key(local[1]!), ...remote.map(key)])
  await act(async () => blocked.resolve())
  expect(calls.sort()).toEqual([...local, ...remote].map(key).sort())
  view.unmount()
})

it('promotes a queued selection immediately, drops removed owners and stops after unmount', async () => {
  const all = owners('vps', 8)
  const blocked = deferred()
  const calls: string[] = []
  vi.spyOn(sync, 'syncPortalAgentProjects').mockImplementation(async owner => {
    calls.push(key(owner))
    if (owner.profile !== 'owner-7') {
      await blocked.promise
    }
  })
  const view = renderHook(
    ({ agents, profile }) => useSyncPortalBackendProjects('open', agents, new Map(), 'vps', profile),
    { initialProps: { agents: all, profile: 'owner-7' } }
  )
  await act(async () => {
    $projectTreeLoading.set(false)
    $sessionsLoading.set(false)
  })
  expect(calls).toEqual(['vps:owner-7', 'vps:owner-0', 'vps:owner-1'])
  view.rerender({ agents: all, profile: 'owner-6' })
  expect(calls.at(-1)).toBe('vps:owner-6')
  view.rerender({ agents: all.slice(3), profile: 'owner-6' })
  expect(calls).toHaveLength(4)
  view.unmount()
  await act(async () => blocked.resolve())
  expect(calls).toHaveLength(4)
})

it('refreshes just the dirty owner after the initial batch, even with duplicate live notifications', async () => {
  const all = owners('vps', 4)
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue()
  const view = renderHook(() => useSyncPortalBackendProjects('open', all, new Map(), 'vps', 'owner-0'))
  await act(async () => {
    $projectTreeLoading.set(false)
    $sessionsLoading.set(false)
  })
  run.mockClear()
  await act(async () => {
    for (let i = 0; i < 3; i++) {
      notifyProjectsChanged({ profiles: ['owner-2'] }, { connectionId: 'vps' })
    }
    await vi.advanceTimersByTimeAsync(800)
  })
  expect(run.mock.calls).toEqual([[all[2]]])
  view.unmount()
})

it('waits for a cached sidebar refresh and progresses after a background owner fails', async () => {
  const all = owners('vps', 6)
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue()
  $sidebarSnapshotRefreshing.set(true)
  $sessionsLoading.set(false)
  $projectTreeLoading.set(false)
  const view = renderHook(() => useSyncPortalBackendProjects('open', all, new Map(), 'vps', 'owner-0'))
  expect(run.mock.calls).toEqual([[all[0]]])
  run.mockRejectedValueOnce(new Error('offline'))
  await act(async () => {
    $sidebarSnapshotRefreshing.set(false)
  })
  expect(run.mock.calls).toEqual(all.map(owner => [owner]))
  view.unmount()
})

it('reads a reconnected owner immediately and ignores completion from the disconnected queue', async () => {
  const all = owners('vps', 1)
  const previous = deferred()
  const next = deferred()
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue()
    .mockReturnValueOnce(previous.promise).mockReturnValueOnce(next.promise)
  const view = renderHook(state => useSyncPortalBackendProjects(state, all, new Map(), 'vps', 'owner-0'), {
    initialProps: 'open'
  })
  view.rerender('closed')
  view.rerender('open')
  expect(run).toHaveBeenCalledTimes(2)
  await act(async () => {
    previous.resolve()
    notifyProjectsChanged({ profiles: ['owner-0'] }, { connectionId: 'vps' })
    await vi.advanceTimersByTimeAsync(800)
  })
  expect(run).toHaveBeenCalledTimes(2)
  await act(async () => { next.resolve() })
  expect(run).toHaveBeenCalledTimes(3)
  view.unmount()
})

it('coalesces a matching active projects echo but keeps manual refreshes and other selections immediate', async () => {
  const all = owners('vps', 2)
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue()
  const view = renderHook(profile => useSyncPortalBackendProjects('open', all, new Map(), 'vps', profile), {
    initialProps: 'owner-0'
  })
  await act(async () => {})
  run.mockClear()
  await act(async () => {
    notifyProjectsChanged({ profiles: ['owner-0'] }, { connectionId: 'vps' })
    $projects.set([])
  })
  await act(async () => { await vi.advanceTimersByTimeAsync(800) })
  expect(run.mock.calls).toEqual([[all[0]]])
  await act(async () => { $projects.set([]) })
  expect(run.mock.calls).toEqual([[all[0]], [all[0]]])
  await act(async () => {
    notifyProjectsChanged({ profiles: ['owner-1'] }, { connectionId: 'vps' })
    $projects.set([])
  })
  expect(run.mock.calls).toHaveLength(3)
  view.rerender('owner-1')
  expect(run.mock.calls.at(-1)).toEqual([all[1]])
  view.unmount()
})

it('replays one dirty selected-owner read after an older in-flight read, even while background is paused', async () => {
  const all = owners('vps', 2)
  const first = deferred()
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue().mockReturnValueOnce(first.promise)
  const view = renderHook(() => useSyncPortalBackendProjects('open', all, new Map(), 'vps', 'owner-0'))
  for (let i = 0; i < 2; i++) {
    await act(async () => {
      notifyProjectsChanged({ profiles: ['owner-0'] }, { connectionId: 'vps' })
      await vi.advanceTimersByTimeAsync(800)
    })
  }
  expect(run.mock.calls).toEqual([[all[0]]])
  await act(async () => { first.resolve() })
  expect(run.mock.calls).toEqual([[all[0]], [all[0]]])
  view.unmount()
})

it('limits the wait on a stranded foreground flag, and drops removed owners before draining', async () => {
  const all = owners('vps', 5)
  const run = vi.spyOn(sync, 'syncPortalAgentProjects').mockResolvedValue()
  const view = renderHook(agents => useSyncPortalBackendProjects('open', agents, new Map(), 'vps', 'owner-0'), {
    initialProps: all
  })
  view.rerender([all[0]!, all[3]!])
  await act(async () => {
    await vi.advanceTimersByTimeAsync(STARTUP_REQUEST_TIMEOUT_MS - 1)
  })
  expect(run.mock.calls).toEqual([[all[0]]])
  await act(async () => {
    await vi.advanceTimersByTimeAsync(1)
  })
  expect(run.mock.calls).toEqual([[all[0]], [all[3]]])
  view.unmount()
})
