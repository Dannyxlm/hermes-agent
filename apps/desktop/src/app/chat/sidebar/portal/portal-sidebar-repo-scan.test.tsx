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

  it.each([false, true])('leaves the foreground gate to actual sidebar reads (pending %s)', async pending => {
    $sessionsLoading.set(pending)
    mountSidebar()
    expect($sidebarLoading.get()).toBe(pending)
    await act(async () => {
      await vi.advanceTimersByTimeAsync(5_000)
    })
    expect($sidebarLoading.get()).toBe(pending)
    await act(async () => {
      $sessionsLoading.set(false)
    })
    expect($sidebarLoading.get()).toBe(false)
    expect(refreshProjectTree).not.toHaveBeenCalled()
    expect(scanAndRecordRepos).not.toHaveBeenCalled()
  })

  it('keeps the workspace picker cold on profile switches and reconnects', async () => {
    mountSidebar()
    await act(async () => {
      $activeGatewayProfile.set('coder')
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(2_000)
      $gatewayState.set('closed')
    })
    await act(async () => {
      $gatewayState.set('open')
    })
    await act(async () => {
      await vi.advanceTimersByTimeAsync(30_000)
    })
    expect(refreshProjectTree).not.toHaveBeenCalled()
    expect(scanAndRecordRepos).not.toHaveBeenCalled()
    expect($sidebarLoading.get()).toBe(false)
  })
})
