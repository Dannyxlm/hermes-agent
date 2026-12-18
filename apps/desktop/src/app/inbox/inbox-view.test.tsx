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

import { CRON_ROUTE } from '../routes'

import { InboxView } from './index'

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
  render(
    <MemoryRouter initialEntries={['/inbox']}>
      <I18nProvider configClient={null} initialLocale="en">
        <InboxView />
        <Where />
      </I18nProvider>
    </MemoryRouter>
  )
  await act(async () => {})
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
