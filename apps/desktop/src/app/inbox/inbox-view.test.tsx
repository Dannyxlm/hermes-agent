import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { atom } from 'nanostores'
import { MemoryRouter, useLocation } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { I18nProvider } from '@/i18n'
import * as Gateway from '@/store/gateway'
import { $inboxItems, $inboxLoaded, _resetInboxForTests } from '@/store/inbox'
import { $notifications, clearNotifications } from '@/store/notifications'
import { providePortalPresentation } from '@/store/shell-presentation'
import { $shellChoice } from '@/store/shell-variant'

import * as CronOpen from '../cron/open-cron-run'
import * as OpenSessionMod from '../open-session'
import { CRON_ROUTE } from '../routes'

import { InboxView } from './index'

// jsdom does not implement scrollIntoView, which PageTabs invokes on tab click.
if (!HTMLElement.prototype.scrollIntoView) {
  HTMLElement.prototype.scrollIntoView = () => {}
}

// The gateway answers `inbox.list` with nothing filed by default; individual tests may override.
vi.mock('@/store/gateway', async importActual => ({
  ...(await importActual<typeof Gateway>()),
  requestGatewayForAgent: vi.fn(async () => ({ items: [], unread_count: 0 }))
}))

afterEach(() => {
  cleanup()
  clearNotifications()
  _resetInboxForTests()
  providePortalPresentation(atom(false))
  $shellChoice.set(null)
  $inboxItems.set([])
  $inboxLoaded.set(false)
  vi.mocked(Gateway.requestGatewayForAgent).mockResolvedValue({ items: [], unread_count: 0 })
})

function Where() {
  return <output aria-label="path">{useLocation().pathname}</output>
}

async function renderInbox(redesign: boolean) {
  // The shell leaf drives wording; $shellChoice drives which page (and DOM) the component renders.
  providePortalPresentation(atom(redesign))
  $shellChoice.set(redesign)
  const rendered = render(
    <MemoryRouter initialEntries={['/inbox']}>
      <I18nProvider configClient={null} initialLocale="en">
        <InboxView />
        <Where />
      </I18nProvider>
    </MemoryRouter>
  )
  await act(async () => {})

  return rendered
}

it('says which routine results land here and where to check the rest', async () => {
  await renderInbox(true)

  expect(screen.getByRole('heading', { level: 1, name: 'Inbox' })).toBeTruthy()
  expect(screen.getByText('No results yet')).toBeTruthy()
  expect(
    screen.getByText(
      "This Inbox shows results that this agent's routines send here. Check a routine's delivery settings and recent runs in Routines."
    )
  ).toBeTruthy()

  fireEvent.click(screen.getByRole('button', { name: 'Routines' }))
  expect(screen.getByLabelText('path').textContent).toBe(CRON_ROUTE)
})

it('gives the classic shell the same correction in its own words', async () => {
  await renderInbox(false)

  expect(screen.queryByRole('heading', { level: 1 })).toBeNull()
  expect(
    screen.getByText(
      "This Inbox shows results that this profile's scheduled jobs send here. Check a job's delivery settings and recent runs in Scheduled jobs."
    )
  ).toBeTruthy()
  expect(screen.getByRole('button', { name: 'Scheduled jobs' })).toBeTruthy()
})

it('renders each inbox item on the shared card surface with unread status and preview', async () => {
  vi.mocked(Gateway.requestGatewayForAgent).mockResolvedValueOnce({
    items: [
      {
        delivered_at: 1_800_000_000,
        job_id: 'job-1',
        job_name: 'Morning Release Watch',
        preview: 'Checked release assets and open PRs.',
        running: false,
        session_id: 'run-1',
        unread: true
      },
      {
        delivered_at: 1_799_990_000,
        job_id: 'job-2',
        job_name: 'Nightly CI Digest',
        preview: 'Desktop and gateway suites passed.',
        running: true,
        session_id: 'run-2',
        unread: false
      }
    ],
    unread_count: 1
  })

  await renderInbox(true)

  const rows = screen.getAllByRole('button').filter(el => el.getAttribute('data-slot') === 'row-button')
  expect(rows).toHaveLength(2)
  for (const row of rows) {
    expect(row.className).toContain('bg-(--ui-bg-card)')
    expect(row.className).toContain('rounded-(--portal-radius-settings-card,var(--radius-xl))')
  }

  expect(screen.getByRole('status', { name: 'Unread' })).toBeTruthy()
  expect(screen.getByText('Morning Release Watch')).toBeTruthy()
  expect(screen.getByText('Checked release assets and open PRs.')).toBeTruthy()
  expect(screen.getByText('Running')).toBeTruthy()
})

it('toggles read and clears a row without opening it, disables Done while running, and supports Undo', async () => {
  vi.mocked(Gateway.requestGatewayForAgent).mockImplementation(async (_conn, _profile, method, params) => {
    if (method === 'inbox.list') {
      return {
        items: [
          {
            delivered_at: 1_800_000_000,
            job_id: 'job-1',
            job_name: 'Morning Digest',
            preview: 'All green.',
            running: false,
            session_id: 'run-1',
            unread: true
          },
          {
            delivered_at: 1_799_990_000,
            job_id: 'job-2',
            job_name: 'Live Sweep',
            preview: 'Working…',
            running: true,
            session_id: 'run-2',
            unread: false
          }
        ],
        unread_count: 1
      }
    }

    if (method === 'inbox.read') {
      const p = params as { read: boolean; session_id: string }

      return { session_id: p.session_id, unread: !p.read }
    }

    if (method === 'inbox.settle') {
      return { previous_unread_ids: [], settled_ids: ['run-1'], unread_count: 0 }
    }

    if (method === 'inbox.unsettle') {
      return { unread_count: 0, unsettled_ids: ['run-1'] }
    }

    return {}
  })

  await renderInbox(true)

  // Running row's Done button is disabled with the "Still running" accessible label.
  const runningDone = screen.getByRole('button', { name: 'Still running' })
  expect((runningDone as HTMLButtonElement).disabled).toBe(true)

  // Clicking Mark as read toggles read state without navigating away from /inbox.
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Mark as read' }))
  })
  expect(screen.getByLabelText('path').textContent).toBe('/inbox')
  expect(screen.queryByRole('status', { name: 'Unread' })).toBeNull()

  // Clicking Done settles the row without opening it and offers an Undo toast.
  await act(async () => {
    fireEvent.click(screen.getByRole('button', { name: 'Done' }))
  })
  expect(screen.getByLabelText('path').textContent).toBe('/inbox')
  expect(screen.queryByText('Morning Digest')).toBeNull()

  const toast = $notifications.get().find(n => n.message === 'Cleared from inbox')
  expect(toast?.action?.label).toBe('Undo')

  await act(async () => {
    toast?.action?.onClick()
  })
  expect(screen.getByText('Morning Digest')).toBeTruthy()
})

it('renders Mark all read and Clear read in both Portal and Classic headers and hides settle controls on -32601', async () => {
  vi.mocked(Gateway.requestGatewayForAgent).mockImplementation(async (_conn, _profile, method) => {
    if (method === 'inbox.list') {
      return {
        items: [
          {
            delivered_at: 1_800_000_000,
            job_id: 'job-1',
            job_name: 'Digest A',
            preview: 'A',
            running: false,
            session_id: 'run-a',
            unread: true
          },
          {
            delivered_at: 1_799_990_000,
            job_id: 'job-2',
            job_name: 'Digest B',
            preview: 'B',
            running: false,
            session_id: 'run-b',
            unread: false
          }
        ],
        unread_count: 1
      }
    }

    if (method === 'inbox.read_all') {
      return { unread_count: 0, updated_ids: ['run-a'] }
    }

    if (method === 'inbox.settle') {
      throw Object.assign(new Error('Method not found'), { code: -32601 })
    }

    return {}
  })

  // Classic shell renders both header controls.
  await renderInbox(false)
  const markAllBtn = screen.getByRole('button', { name: 'Mark all read' }) as HTMLButtonElement
  const clearReadBtn = screen.getByRole('button', { name: 'Clear read' }) as HTMLButtonElement
  expect(markAllBtn.disabled).toBe(false)
  expect(clearReadBtn.disabled).toBe(false)

  await act(async () => {
    fireEvent.click(markAllBtn)
  })
  expect(markAllBtn.disabled).toBe(true)
  expect($notifications.get().some(n => n.message === 'Marked 1 item read')).toBe(true)

  // Clicking Clear read against an older backend (-32601) hides Clear read & Done cleanly.
  await act(async () => {
    fireEvent.click(clearReadBtn)
  })
  expect(screen.queryByRole('button', { name: 'Clear read' })).toBeNull()
  expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
  expect(screen.getByText('Digest A')).toBeTruthy()
  expect(screen.getByText('Digest B')).toBeTruthy()
})

it('renders All | Chats | Scheduled tabs in Portal and Classic, protects pending asks, and routes chat vs cron clicks', async () => {
  const openCronSpy = vi.spyOn(CronOpen, 'openCronRun').mockImplementation(() => {})
  const openSessionSpy = vi.spyOn(OpenSessionMod, 'openSession').mockImplementation(() => {})

  vi.mocked(Gateway.requestGatewayForAgent).mockImplementation(async (_conn, _profile, method, params) => {
    if (method === 'inbox.list') {
      return {
        counts: { all: 3, chats: 2, scheduled: 1 },
        items: [
          {
            attention: { count: 1, kind: 'approval' as const },
            delivered_at: 1_800_000_200,
            job_id: '',
            job_name: 'Deploy Prod',
            kind: 'chat' as const,
            preview: 'Approve kubectl apply?',
            running: false,
            session_id: 'chat-ask',
            title: 'Deploy Prod',
            unread: false
          },
          {
            delivered_at: 1_800_000_100,
            job_id: '',
            job_name: 'API Debug',
            kind: 'chat' as const,
            preview: 'Fixed the timeout bug.',
            running: false,
            session_id: 'chat-unread',
            title: 'API Debug',
            unread: true
          },
          {
            delivered_at: 1_800_000_050,
            job_id: 'job-1',
            job_name: 'Morning Digest',
            kind: 'scheduled' as const,
            preview: 'All suites green.',
            running: false,
            session_id: 'run-1',
            unread: false
          }
        ],
        unread_count: 1
      }
    }

    if (method === 'inbox.read') {
      const p = params as { read: boolean; session_id: string }

      return { session_id: p.session_id, unread: !p.read }
    }

    return {}
  })

  try {
    await renderInbox(true)

    // Segmented tabs rendered with live counts.
    const allTab = screen.getByRole('tab', { name: 'All, 3' })
    const chatsTab = screen.getByRole('tab', { name: 'Chats, 2' })
    const scheduledTab = screen.getByRole('tab', { name: 'Scheduled, 1' })
    expect(allTab.getAttribute('aria-selected')).toBe('true')
    expect(chatsTab.getAttribute('aria-selected')).toBe('false')
    expect(scheduledTab.getAttribute('aria-selected')).toBe('false')

    // Pending-ask row displays Approval badge and disables Done with pending-ask reason.
    expect(screen.getByText('Approval')).toBeTruthy()
    const askDone = screen.getByRole('button', { name: 'Answer the pending request first' }) as HTMLButtonElement
    expect(askDone.disabled).toBe(true)

    // Switch to Chats tab -> hides scheduled item.
    fireEvent.click(chatsTab)
    expect(screen.getByText('Deploy Prod')).toBeTruthy()
    expect(screen.getByText('API Debug')).toBeTruthy()
    expect(screen.queryByText('Morning Digest')).toBeNull()

    // Clicking a Chat row calls openSession directly (NOT openCronRun) and marks it read.
    await act(async () => {
      fireEvent.click(screen.getByText('API Debug'))
    })
    expect(openSessionSpy).toHaveBeenCalledWith('chat-unread', expect.any(Function))
    expect(openCronSpy).not.toHaveBeenCalled()

    // Switch to Scheduled tab -> shows only scheduled item; clicking it uses openCronRun.
    fireEvent.click(scheduledTab)
    expect(screen.queryByText('API Debug')).toBeNull()
    expect(screen.getByText('Morning Digest')).toBeTruthy()
    fireEvent.click(screen.getByText('Morning Digest'))
    expect(openCronSpy).toHaveBeenCalledTimes(1)

    // Classic shell also renders All | Chats | Scheduled tabs with live badge counts.
    cleanup()
    _resetInboxForTests()
    const classic = await renderInbox(false)
    expect(classic.container.querySelector('[data-tour="tab-all"]')?.textContent).toContain('All')
    expect(classic.container.querySelector('[data-tour="tab-all"]')?.textContent).toContain('3')
    expect(classic.container.querySelector('[data-tour="tab-chats"]')?.textContent).toContain('Chats')
    expect(classic.container.querySelector('[data-tour="tab-chats"]')?.textContent).toContain('2')
    expect(classic.container.querySelector('[data-tour="tab-scheduled"]')?.textContent).toContain('Scheduled')
    expect(classic.container.querySelector('[data-tour="tab-scheduled"]')?.textContent).toContain('1')
  } finally {
    openCronSpy.mockRestore()
    openSessionSpy.mockRestore()
  }
})

it('falls back to scheduled-only UI when an older backend answers 4001 invalid_params on scope', async () => {
  let listCalls = 0
  vi.mocked(Gateway.requestGatewayForAgent).mockImplementation(async (_conn, _profile, method, params) => {
    if (method === 'inbox.list') {
      listCalls += 1
      if ((params as { scope?: string })?.scope) {
        throw Object.assign(new Error('invalid_params'), { code: 4001, data: { reason: 'invalid_params' } })
      }

      return {
        items: [
          {
            delivered_at: 1_800_000_000,
            job_id: 'job-legacy',
            job_name: 'Legacy Cron Digest',
            preview: 'Older backend run.',
            running: false,
            session_id: 'legacy-1',
            unread: true
          }
        ],
        unread_count: 1
      }
    }

    return {}
  })

  await renderInbox(true)
  expect(listCalls).toBe(2)
  expect(screen.getByText('Legacy Cron Digest')).toBeTruthy()
  expect(screen.queryByRole('tab', { name: /Chats/ })).toBeNull()
})
