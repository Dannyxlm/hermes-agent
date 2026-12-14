// @vitest-environment jsdom
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { StableNavigateProvider } from '@/app/stable-navigate'
import { SidebarProvider } from '@/components/ui/sidebar'
import { RootTooltipProvider } from '@/components/ui/tooltip'
import { $activeGatewayProfile } from '@/store/profile'
import { $projectTree } from '@/store/project-tree'
import { $gatewayState, $sessionsLoading } from '@/store/session'
import { $sidebarLoading } from '@/store/sidebar-loading'
import { deferred } from '@/test/deferred'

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

vi.mock('@/plugins/hermes-bots/roster-actions', () => ({ openRosterBot: vi.fn(async () => true) }))
vi.mock('@/plugins/hermes-bots/create-dialog', () => ({ CreateGroupChatDialog: () => null }))
vi.mock('@/plugins/hermes-bots/i18n', async original => (await import('@/test/bots-screen-mocks')).botsI18nMock(original))

import { PortalSidebar } from './portal-sidebar'

describe('PortalSidebar repo discovery warm-up', () => {
  const noop = () => undefined

  beforeEach(() => {
    vi.useFakeTimers()
    refreshProjectTree.mockReset()
    scanAndRecordRepos.mockClear()
    $sessionsLoading.set(false)
    $projectTree.set([])
    $activeGatewayProfile.set('default')
    $gatewayState.set('open')
  })

  afterEach(() => {
    cleanup()
    vi.useRealTimers()
    $projectTree.set([])
    $activeGatewayProfile.set('default')
    $gatewayState.set('closed')
  })

  function mountSidebar() {
    return render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <MemoryRouter>
          <StableNavigateProvider>
            <RootTooltipProvider>
              <SidebarProvider>
                <PortalSidebar
                  currentView="chat"
                  onArchiveSession={noop}
                  onBranchSession={noop}
                  onDeleteSession={noop}
                  onLoadMoreSessions={noop}
                  onManageCronJob={noop}
                  onNavigate={noop}
                  onNewSessionInWorkspace={noop}
                  onNewSessionSplit={noop}
                  onResumeSession={noop}
                  onRetrySessions={noop}
                  onTriggerCronJob={async () => undefined}
                />
              </SidebarProvider>
            </RootTooltipProvider>
          </StableNavigateProvider>
        </MemoryRouter>
      </QueryClientProvider>
    )
  }

  it('holds optional work across the delayed tree read, even with a warm session list', async () => {
    const first = deferred()
    const next = deferred()
    refreshProjectTree.mockImplementationOnce(async () => { await first.promise })
      .mockImplementationOnce(async () => { await next.promise })
    const view = mountSidebar()
    expect($sidebarLoading.get()).toBe(true)
    expect($sessionsLoading.get()).toBe(false)
    await act(async () => { await vi.advanceTimersByTimeAsync(1_199) })
    expect(refreshProjectTree).not.toHaveBeenCalled()
    expect($sidebarLoading.get()).toBe(true)
    await act(async () => { await vi.advanceTimersByTimeAsync(1) })
    expect(refreshProjectTree).toHaveBeenCalledOnce()
    await act(async () => { $activeGatewayProfile.set('other') })
    await act(async () => { first.resolve() })
    expect($sidebarLoading.get()).toBe(true)
    expect(scanAndRecordRepos).not.toHaveBeenCalled()
    await act(async () => { await vi.advanceTimersByTimeAsync(1_200) })
    await act(async () => { next.resolve() })
    expect($sidebarLoading.get()).toBe(false)
    expect(scanAndRecordRepos).toHaveBeenCalledOnce()
    view.unmount()
  })

  it('clears a cancelled warm-up without starting a scan', async () => {
    const view = mountSidebar()
    expect($sidebarLoading.get()).toBe(true)
    view.unmount()
    await act(async () => { await vi.advanceTimersByTimeAsync(1_500) })
    expect($sidebarLoading.get()).toBe(false)
    expect(refreshProjectTree).not.toHaveBeenCalled()
  })

  it('lets the background work continue after a rejected read without waiting for repo discovery', async () => {
    const scan = deferred()
    refreshProjectTree.mockRejectedValueOnce(new Error('offline'))
    scanAndRecordRepos.mockImplementationOnce(async () => { await scan.promise })
    mountSidebar()
    await act(async () => { await vi.advanceTimersByTimeAsync(1_200) })
    expect(scanAndRecordRepos).toHaveBeenCalledOnce()
    expect($sidebarLoading.get()).toBe(false)
    scan.resolve()
  })

  it('refreshes projects and triggers repo discovery on connect and profile switch', async () => {
    mountSidebar()
    await act(async () => {
      await vi.advanceTimersByTimeAsync(1_250)
    })

    expect(refreshProjectTree).toHaveBeenCalledTimes(1)
    expect(scanAndRecordRepos).toHaveBeenCalledTimes(1)

    // Even when $projectTree already holds items from the previous profile,
    // switching profiles warms and scans the newly focused profile.
    $projectTree.set([
      { id: '/srv/old', isAuto: true, label: 'old', path: '/srv/old', repos: [], sessionCount: 0 }
    ])

    await act(async () => {
      $activeGatewayProfile.set('coder')
      await vi.advanceTimersByTimeAsync(1_250)
    })

    expect(refreshProjectTree).toHaveBeenCalledTimes(2)
    expect(scanAndRecordRepos).toHaveBeenCalledTimes(2)
  })
})
