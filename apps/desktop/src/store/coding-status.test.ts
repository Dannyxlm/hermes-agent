// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { HermesRepoStatus } from '@/global'
import { deferred } from '@/test/deferred'

import {
  $repoStatus,
  $repoStatusByCwd,
  $repoStatusLoading,
  _resetCodingStatusForTests,
  openWorktreeDialog,
  refreshAllRepoStatuses,
  refreshRepoStatus,
  registerRepoStatusCwd,
  repoChangeKindForPath,
  repoStatusForCwd,
  repoWorktreesForCwd
} from './coding-status'
import { $gatewayReadyAt } from './live-sync'
import { $activeGatewayProfile } from './profile'
import { $projectScope, ALL_PROJECTS } from './project-scope'
import * as projects from './projects'
import { $activeSessionId, $busy, $connection, $currentCwd, $gatewayState, $selectedStoredSessionId } from './session'
import { $sessionStates } from './session-states'
import { $workspaceChangeTick } from './workspace-events'

const sampleStatus: HermesRepoStatus = {
  branch: 'feature/login',
  defaultBranch: 'main',
  detached: false,
  ahead: 1,
  behind: 0,
  staged: 1,
  unstaged: 2,
  untracked: 0,
  conflicted: 0,
  changed: 3,
  added: 12,
  removed: 4,
  files: []
}

const otherStatus: HermesRepoStatus = {
  ...sampleStatus,
  branch: 'bb/other-worktree',
  added: 3,
  removed: 1,
  changed: 1,
  staged: 0,
  unstaged: 1
}

function stubProbe(impl: (cwd: string) => Promise<HermesRepoStatus | null>) {
  ;(window as unknown as { hermesDesktop?: unknown }).hermesDesktop = { git: { repoStatus: impl } }
}

describe('refreshRepoStatus', () => {
  beforeEach(() => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true)
    vi.useFakeTimers()
    _resetCodingStatusForTests()
    $currentCwd.set('')
    $selectedStoredSessionId.set(null)
    // Drain the cwd/session subscribe side-effects the sets above kick off.
    vi.advanceTimersByTime(200)
    delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
    _resetCodingStatusForTests()
  })

  afterEach(() => {
    vi.restoreAllMocks()
    _resetCodingStatusForTests()
    vi.clearAllTimers()
    vi.useRealTimers()
    delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
  })

  it('falls back to the active session cwd when none is passed', async () => {
    const probe = vi.fn(async () => sampleStatus)
    stubProbe(probe)
    $currentCwd.set('/active/repo')
    await refreshRepoStatus()
    expect(probe).toHaveBeenCalledWith('/active/repo', { fresh: true })
    expect($repoStatus.get()).toEqual(sampleStatus)
  })

  it('leaves the cache alone (primary reads null) when there is no cwd', async () => {
    stubProbe(async () => sampleStatus)
    $currentCwd.set('/repo')
    await refreshRepoStatus('/repo')
    expect($repoStatus.get()).toEqual(sampleStatus)

    // Blank target is a no-op: other worktrees' cached truth must stay put.
    await refreshRepoStatus('   ')
    expect(repoStatusForCwd('/repo').get()).toEqual(sampleStatus)
    $currentCwd.set('')
    expect($repoStatus.get()).toBeNull()
  })

  it('clears every cached status when the probe is unavailable (remote backend)', async () => {
    $currentCwd.set('/repo')
    $repoStatusByCwd.set({ '/repo': sampleStatus, '/other': otherStatus })
    await refreshRepoStatus('/repo')
    expect($repoStatusByCwd.get()).toEqual({})
    expect($repoStatus.get()).toBeNull()
  })

  it('clears only the failing cwd when the probe throws', async () => {
    stubProbe(async cwd => {
      if (cwd === '/bad') {
        throw new Error('not a repo')
      }

      return sampleStatus
    })
    $currentCwd.set('/bad')
    $repoStatusByCwd.set({ '/bad': otherStatus, '/good': sampleStatus })
    await refreshRepoStatus('/bad')
    expect(repoStatusForCwd('/bad').get()).toBeNull()
    expect(repoStatusForCwd('/good').get()).toEqual(sampleStatus)
    expect($repoStatus.get()).toBeNull()
  })

  it('never publishes an old worktree status onto the primary after the active cwd moves', async () => {
    let resolveOld!: (status: HermesRepoStatus | null) => void
    stubProbe(
      () =>
        new Promise(resolve => {
          resolveOld = resolve
        })
    )

    // Explicit probe (not the debounced cwd edge) so the hang is fully under
    // our control — same race window the coding rail used to hit after a
    // session switch mid-probe.
    const inflight = refreshRepoStatus('/repo-a')
    $currentCwd.set('/repo-a')
    await Promise.resolve()

    $currentCwd.set('/repo-b')
    expect($repoStatus.get()).toBeNull()

    resolveOld(sampleStatus)
    await inflight

    // Primary follows the NEW cwd (empty). The old worktree may still cache the
    // late result under its own key — that's what lets a tile rail paint
    // instantly — but it must not leak onto the main rail via $repoStatus.
    expect($repoStatus.get()).toBeNull()
    expect(repoStatusForCwd('/repo-a').get()).toEqual(sampleStatus)
  })

  it('keeps independent statuses for two live worktrees', async () => {
    stubProbe(async cwd => (cwd === '/repo-a' ? sampleStatus : otherStatus))
    await refreshRepoStatus('/repo-a')
    await refreshRepoStatus('/repo-b')
    expect(repoStatusForCwd('/repo-a').get()).toEqual(sampleStatus)
    expect(repoStatusForCwd('/repo-b').get()).toEqual(otherStatus)

    $currentCwd.set('/repo-a')
    expect($repoStatus.get()).toEqual(sampleStatus)
    $currentCwd.set('/repo-b')
    expect($repoStatus.get()).toEqual(otherStatus)
  })

  it('runs one probe at a time and coalesces overlap into one trailing refresh per drain', async () => {
    const resolvers: Array<(status: HermesRepoStatus | null) => void> = []
    const calls: string[] = []
    let active = 0
    let maxActive = 0

    stubProbe(
      cwd =>
        new Promise(resolve => {
          calls.push(cwd)
          active++
          maxActive = Math.max(maxActive, active)
          resolvers.push(status => {
            active--
            resolve(status)
          })
        })
    )

    $currentCwd.set('/repo-c')
    const first = refreshRepoStatus('/repo-a')
    const second = refreshRepoStatus('/repo-b')
    const third = refreshRepoStatus('/repo-c')

    expect(calls).toEqual(['/repo-a'])
    expect(maxActive).toBe(1)
    expect($repoStatusLoading.get()).toBe(true)

    resolvers.shift()?.(sampleStatus)
    await Promise.resolve()
    await Promise.resolve()

    expect(maxActive).toBe(1)
    expect(calls.length).toBe(2)

    resolvers.shift()?.(otherStatus)
    await Promise.resolve()
    await Promise.resolve()
    resolvers.shift()?.(sampleStatus)
    await Promise.all([first, second, third])

    expect(maxActive).toBe(1)
    expect(calls).toEqual(['/repo-a', '/repo-b', '/repo-c'])
    expect(repoStatusForCwd('/repo-a').get()).toEqual(sampleStatus)
    expect(repoStatusForCwd('/repo-b').get()).toEqual(otherStatus)
    expect(repoStatusForCwd('/repo-c').get()).toEqual(sampleStatus)
    expect($repoStatus.get()).toEqual(sampleStatus)
    expect($repoStatusLoading.get()).toBe(false)
  })

  it('refreshes when the stored session id changes even if the cwd is unchanged', async () => {
    const probe = vi.fn(async () => sampleStatus)
    stubProbe(probe)

    $currentCwd.set('/repo')
    $selectedStoredSessionId.set('session-a')
    // The cwd subscription fires on the set above; drain the debounced refresh.
    vi.advanceTimersByTime(200)
    await vi.runAllTicks()

    probe.mockClear()

    // Switch to a different session in the SAME repo dir. The cwd atom value is
    // identical, so its subscription would not re-fire — but the stored-session
    // id did change, which must still trigger a probe so the branch label
    // tracks the new session's checked-out branch.
    $selectedStoredSessionId.set('session-b')
    vi.advanceTimersByTime(200)
    await vi.runAllTicks()

    expect(probe).toHaveBeenCalledWith('/repo')
  })

  it('defers automatic probes while hidden and refreshes each live worktree once on return', async () => {
    const probe = vi.fn(async (cwd: string) => (cwd === '/tile' ? otherStatus : sampleStatus))
    stubProbe(probe)
    $currentCwd.set('/old')
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')

    // Hide between scheduling and dispatch. The primary cwd and files keep changing.
    await vi.advanceTimersByTimeAsync(200)
    $currentCwd.set('/main')
    registerRepoStatusCwd('/tile')
    for (let i = 0; i < 12; i++) {
      $workspaceChangeTick.set($workspaceChangeTick.get() + 1)
      await vi.advanceTimersByTimeAsync(500)
    }
    expect(probe).not.toHaveBeenCalled()

    // Imperative reads must still settle, including when no rail owns this path.
    await refreshRepoStatus('/explicit')
    expect(probe.mock.calls).toEqual([['/explicit', { fresh: true }]])
    probe.mockClear()
    visibility.mockReturnValue('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    window.dispatchEvent(new Event('focus'))
    await vi.advanceTimersByTimeAsync(200)
    expect(probe.mock.calls.map(([cwd]) => cwd).sort()).toEqual(['/main', '/tile'])
    expect(repoStatusForCwd('/tile').get()).toEqual(otherStatus)
    expect($repoStatus.get()).toEqual(sampleStatus)
  })

  it('drops departed worktrees both before dispatch and behind a slow probe, preserving explicit reads', async () => {
    const first = Promise.withResolvers<HermesRepoStatus>()
    const probe = vi.fn(async (_cwd: string) => sampleStatus).mockImplementationOnce(() => first.promise)
    stubProbe(probe)
    const drain = refreshRepoStatus('/slow')
    $currentCwd.set('/transient')
    $currentCwd.set('/current')
    const release = registerRepoStatusCwd('/departed')
    const releaseExplicit = registerRepoStatusCwd('/explicit')
    void refreshRepoStatus('/explicit')
    await vi.advanceTimersByTimeAsync(200)
    release?.()
    releaseExplicit?.()
    first.resolve(sampleStatus)
    await drain
    expect(probe.mock.calls).toEqual([['/slow', { fresh: true }], ['/explicit', { fresh: true }], ['/current']])
    expect(repoStatusForCwd('/explicit').get()).toEqual(sampleStatus)
    expect($repoStatusLoading.get()).toBe(false)
  })

  it('stops an automatic queue when hidden mid-probe and resyncs without a focus event', async () => {
    const first = Promise.withResolvers<HermesRepoStatus>()
    const probe = vi.fn(async (_cwd: string) => sampleStatus).mockImplementationOnce(() => first.promise)
    stubProbe(probe)
    $currentCwd.set('/main')
    registerRepoStatusCwd('/tile')
    await vi.advanceTimersByTimeAsync(200)
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden')
    document.dispatchEvent(new Event('visibilitychange'))
    first.resolve(sampleStatus)
    await vi.advanceTimersByTimeAsync(200)
    expect(probe).toHaveBeenCalledTimes(1)
    expect($repoStatusLoading.get()).toBe(false)
    probe.mockClear()
    visibility.mockReturnValue('visible')
    document.dispatchEvent(new Event('visibilitychange'))
    await vi.advanceTimersByTimeAsync(200)
    expect(probe.mock.calls.map(([cwd]) => cwd).sort()).toEqual(['/main', '/tile'])
  })

  it('finishes a manual read when an automatic refresh supersedes it and its tile closes', async () => {
    const first = Promise.withResolvers<HermesRepoStatus>()
    const probe = vi.fn(async (_cwd: string) => otherStatus).mockImplementationOnce(() => first.promise)
    stubProbe(probe)
    const release = registerRepoStatusCwd('/repo')
    const manual = refreshRepoStatus('/repo')
    await vi.advanceTimersByTimeAsync(200)
    release?.()
    first.resolve(sampleStatus)
    await manual
    expect(repoStatusForCwd('/repo').get()).toEqual(otherStatus)
  })

  it('registerRepoStatusCwd keeps that worktree in unscoped refreshes', async () => {
    const probe = vi.fn(async cwd => (cwd === '/tile' ? otherStatus : sampleStatus))
    stubProbe(probe)

    $currentCwd.set('/main')
    const release = registerRepoStatusCwd('/tile')
    // Drain the register kick + cwd edge so the assert only covers the
    // unscoped fan-out.
    vi.advanceTimersByTime(200)
    await refreshAllRepoStatuses()
    probe.mockClear()

    // Unscoped fan-out: every registered worktree + primary, not main only.
    await refreshAllRepoStatuses()

    const probed = [...new Set(probe.mock.calls.map(call => call[0]))].sort()
    expect(probed).toEqual(['/main', '/tile'])
    expect(repoStatusForCwd('/tile').get()).toEqual(otherStatus)
    expect(repoStatusForCwd('/main').get()).toEqual(sampleStatus)

    release?.()
  })
})

describe('repoChangeKindForPath', () => {
  it('does not notify a row when only another path changes', () => {
    $currentCwd.set('/repo')
    $repoStatusByCwd.set({ '/repo': { ...sampleStatus, files: [] } })
    const row = repoChangeKindForPath('/repo/a.ts')
    const listener = vi.fn()
    const unsubscribe = row.subscribe(listener)

    $repoStatusByCwd.set({
      '/repo': {
        ...sampleStatus,
        files: [{ path: 'b.ts', untracked: true } as HermesRepoStatus['files'][number]]
      }
    })
    expect(listener).toHaveBeenCalledTimes(1)

    $repoStatusByCwd.set({
      '/repo': {
        ...sampleStatus,
        files: [{ path: 'a.ts', untracked: true } as HermesRepoStatus['files'][number]]
      }
    })
    expect(listener).toHaveBeenCalledTimes(2)
    expect(listener.mock.calls.at(-1)?.[0]).toBe('added')

    unsubscribe()
  })

  it('maps changes across multiple probed CWDs independently of active session ownership', () => {
    $repoStatusByCwd.set({
      '/repo-a': {
        ...sampleStatus,
        files: [{ path: 'src/file1.ts', untracked: false, conflicted: false } as HermesRepoStatus['files'][number]]
      },
      '/repo-b': {
        ...otherStatus,
        files: [{ path: 'src/file2.ts', untracked: true, conflicted: false } as HermesRepoStatus['files'][number]]
      }
    })

    expect(repoChangeKindForPath('/repo-a/src/file1.ts').get()).toBe('modified')
    expect(repoChangeKindForPath('/repo-b/src/file2.ts').get()).toBe('added')
    expect(repoChangeKindForPath('/repo-a/src/clean.ts').get()).toBeUndefined()
  })

  it('inherits added kind for nested files inside untracked directories', () => {
    $repoStatusByCwd.set({
      '/repo': {
        ...sampleStatus,
        files: [{ path: 'brand_new_dir', untracked: true, conflicted: false } as HermesRepoStatus['files'][number]]
      }
    })

    expect(repoChangeKindForPath('/repo/brand_new_dir').get()).toBe('added')
    expect(repoChangeKindForPath('/repo/brand_new_dir/nested.ts').get()).toBe('added')
    expect(repoChangeKindForPath('/repo/brand_new_dir/deep/nested/sub.ts').get()).toBe('added')
    expect(repoChangeKindForPath('/repo/other_dir/file.ts').get()).toBeUndefined()
  })
})

describe('detached new-worktree shortcut', () => {
  const row = { id: 'p_one', label: 'One', path: '/one', repos: [], sessionCount: 0 }
  const previous = $activeGatewayProfile.get()
  const ready = $gatewayReadyAt.get()

  beforeEach(() => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true)
    $gatewayState.set('open')
    $projectScope.set(row.id)
    projects.$projectTree.set([])
    $repoStatusByCwd.set({ '/one': sampleStatus })
  })

  afterEach(() => {
    vi.restoreAllMocks()
    $projectScope.set(ALL_PROJECTS)
    $activeGatewayProfile.set(previous)
    $gatewayReadyAt.set(ready)
    $gatewayState.set('closed')
    $selectedStoredSessionId.set(null)
    projects.$worktreeDialog.set(null)
    projects.$projectTree.set([])
    _resetCodingStatusForTests()
  })

  it.each(['tree', 'scan'])('resolves the remembered repo from the %s only on explicit action', async step => {
    const read = vi.spyOn(projects, 'refreshProjectTree').mockImplementation(async () => {
      if (step === 'tree') {
        projects.$projectTree.set([row])
      }
    })
    const scan = vi.spyOn(projects, 'scanAndRecordRepos').mockImplementation(async () => {
      projects.$projectTree.set([row])
    })
    await openWorktreeDialog()
    expect(read).toHaveBeenCalledOnce()
    expect(scan).toHaveBeenCalledTimes(step === 'tree' ? 0 : 1)
    expect(projects.$worktreeDialog.get()?.repoPath).toBe('/one')
  })

  it.each(['profile', 'socket', 'scope', 'session'])('never opens a late lookup across a %s switch', async change => {
    const late = deferred()
    vi.spyOn(projects, 'refreshProjectTree').mockImplementation(async () => {
      await late.promise
      projects.$projectTree.set([row])
    })
    const scan = vi.spyOn(projects, 'scanAndRecordRepos').mockResolvedValue()
    const open = openWorktreeDialog()

    if (change === 'profile') {
      $activeGatewayProfile.set('other')
    } else if (change === 'socket') {
      $gatewayReadyAt.set((ready ?? 0) + 1)
    } else if (change === 'scope') {
      $projectScope.set('p_two')
    } else {
      $selectedStoredSessionId.set('different')
    }

    late.resolve()
    await open
    expect(projects.$worktreeDialog.get()).toBeNull()
    expect(scan).not.toHaveBeenCalled()
  })

  it('uses a valid focused cwd immediately instead of looking up the remembered scope', async () => {
    const read = vi.spyOn(projects, 'refreshProjectTree').mockResolvedValue()
    const states = $sessionStates.get()
    $sessionStates.set({ rt: { cwd: '/focused' } as never })
    $activeSessionId.set('rt')
    $repoStatusByCwd.set({ '/focused': sampleStatus })
    try {
      await openWorktreeDialog()
      expect(projects.$worktreeDialog.get()?.repoPath).toBe('/focused')
      expect(read).not.toHaveBeenCalled()
    } finally {
      $activeSessionId.set(null)
      $sessionStates.set(states)
    }
  })

  it('does not read the tree for a detached home or an explicit repo path', async () => {
    const read = vi.spyOn(projects, 'refreshProjectTree').mockResolvedValue()
    $projectScope.set(ALL_PROJECTS)
    await openWorktreeDialog()
    expect(projects.$worktreeDialog.get()).toBeNull()
    await openWorktreeDialog({ repoPath: '/chosen' })
    expect(projects.$worktreeDialog.get()?.repoPath).toBe('/chosen')
    expect(read).not.toHaveBeenCalled()
  })
})

describe('coding-status throttling and busy deferral', () => {
  beforeEach(() => {
    vi.spyOn(document, 'hasFocus').mockReturnValue(true)
    vi.useFakeTimers()
    _resetCodingStatusForTests()
    $busy.set(false)
    $currentCwd.set('')
    $selectedStoredSessionId.set(null)
    vi.advanceTimersByTime(200)
  })

  afterEach(() => {
    $busy.set(false)
    _resetCodingStatusForTests()
    Reflect.deleteProperty(window as unknown as Record<string, unknown>, 'hermesDesktop')
    vi.useRealTimers()
  })

  it('defers $workspaceChangeTick probes while $busy is true and runs one trailing probe on settle', async () => {
    const probe = vi.fn(async () => sampleStatus)
    stubProbe(probe)
    $currentCwd.set('/repo')
    await vi.advanceTimersByTimeAsync(200)
    expect(probe).toHaveBeenCalledTimes(1)
    probe.mockClear()

    $busy.set(true)
    $workspaceChangeTick.set($workspaceChangeTick.get() + 1)
    $workspaceChangeTick.set($workspaceChangeTick.get() + 1)
    await vi.advanceTimersByTimeAsync(500)
    expect(probe).not.toHaveBeenCalled()

    $busy.set(false)
    await vi.advanceTimersByTimeAsync(200)
    expect(probe).toHaveBeenCalledTimes(1)
  })

  it('applies a 5s per-cwd TTL and 5s focus cooldown on automatic probes while explicit refreshRepoStatus bypasses TTL', async () => {
    const probe = vi.fn(async () => sampleStatus)
    stubProbe(probe)
    $currentCwd.set('/repo')
    await vi.advanceTimersByTimeAsync(200)
    expect(probe).toHaveBeenCalledTimes(1)
    probe.mockClear()

    // Within 5s TTL: repeated worktree/workspace/focus edges do not re-probe.
    window.dispatchEvent(new Event('focus'))
    $workspaceChangeTick.set($workspaceChangeTick.get() + 1)
    await vi.advanceTimersByTimeAsync(200)
    expect(probe).not.toHaveBeenCalled()

    // Explicit refreshRepoStatus bypasses the 5s TTL immediately.
    await refreshRepoStatus('/repo')
    expect(probe).toHaveBeenCalledTimes(1)
  })

  it('passes fresh=1 on explicit and turn-settle probes while omitting it on routine ambient probes', async () => {
    const api = vi.fn(async ({ path }: { path: string }) =>
      path.startsWith('/api/git/status') ? sampleStatus : { worktrees: [] }
    )
    const statusPaths = () =>
      api.mock.calls
        .map(([req]) => req.path)
        .filter((path: string) => path.startsWith('/api/git/status'))

    ;(window as unknown as { hermesDesktop?: unknown }).hermesDesktop = { api }
    $connection.set({ mode: 'remote' } as never)

    try {
      // Routine ambient probe (cwd change) omits fresh=1.
      $currentCwd.set('/srv/repo')
      await vi.advanceTimersByTimeAsync(200)
      expect(statusPaths()).toEqual(['/api/git/status?path=%2Fsrv%2Frepo'])
      api.mockClear()

      // Routine ambient probe (focus after TTL + cooldown) omits fresh=1.
      await vi.advanceTimersByTimeAsync(6_000)
      window.dispatchEvent(new Event('focus'))
      await vi.advanceTimersByTimeAsync(200)
      expect(statusPaths()).toEqual(['/api/git/status?path=%2Fsrv%2Frepo'])
      api.mockClear()

      // Routine ambient probe ($workspaceChangeTick after TTL) omits fresh=1.
      await vi.advanceTimersByTimeAsync(6_000)
      $workspaceChangeTick.set($workspaceChangeTick.get() + 1)
      await vi.advanceTimersByTimeAsync(200)
      expect(statusPaths()).toEqual(['/api/git/status?path=%2Fsrv%2Frepo'])
      api.mockClear()

      // Turn-settle probe ($busy true -> false) passes fresh=1 to bypass the server 3s cache.
      $busy.set(true)
      $busy.set(false)
      await vi.advanceTimersByTimeAsync(200)
      expect(statusPaths()).toEqual(['/api/git/status?path=%2Fsrv%2Frepo&fresh=1'])
      api.mockClear()

      // Explicit refreshRepoStatus passes fresh=1.
      await refreshRepoStatus('/srv/repo')
      expect(statusPaths()).toEqual(['/api/git/status?path=%2Fsrv%2Frepo&fresh=1'])
    } finally {
      $connection.set(null)
    }
  })
})

describe('per-cwd slice caches', () => {
  it('release a worktree slice once its last rail unmounts', () => {
    const cwds = Array.from({ length: 50 }, (_, index) => `/repo/wt-${index}`)
    const mounted = cwds.flatMap(cwd => [
      { atom: repoStatusForCwd(cwd) as unknown, read: () => repoStatusForCwd(cwd) as unknown },
      { atom: repoWorktreesForCwd(cwd) as unknown, read: () => repoWorktreesForCwd(cwd) as unknown }
    ])

    for (const entry of mounted) {
      ;(entry.atom as { subscribe: (listener: () => void) => () => void }).subscribe(() => undefined)()
    }

    expect(mounted.filter(entry => entry.read() === entry.atom)).toHaveLength(0)
  })
})
