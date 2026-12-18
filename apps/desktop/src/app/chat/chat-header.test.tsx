import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import type * as React from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { registry } from '@/contrib'
import { CHAT_HEADER_IDENTITY_AREA, type ChatHeaderIdentityContribution } from '@/lib/chat-header-identity'
import { createClientSessionState } from '@/lib/chat-runtime'
import { $pinnedSessionIds } from '@/store/layout'
import { $profiles } from '@/store/profile'
import { $sessions } from '@/store/session'
import { clearAllSessionStates, publishSessionState } from '@/store/session-states'
import { $settledSessions } from '@/store/sidebar-settled'
import type * as SidebarSettledStore from '@/store/sidebar-settled'

import { ChatHeader } from './chat-header'

const sessionActionsMenuProps = vi.hoisted(() => ({ current: null as null | Record<string, unknown> }))
const settleSessionMock = vi.hoisted(() => vi.fn((..._args: unknown[]) => Promise.resolve({ ok: true })))
const unsettleSessionMock = vi.hoisted(() => vi.fn((..._args: unknown[]) => Promise.resolve(true)))
const cancelSettleWhenDoneMock = vi.hoisted(() => vi.fn((..._args: unknown[]) => Promise.resolve(true)))

vi.mock('@/store/sidebar-settled', async importOriginal => {
  const actual = await importOriginal<typeof SidebarSettledStore>()

  return {
    ...actual,
    cancelSettleWhenDone: (...args: unknown[]) => cancelSettleWhenDoneMock(...args),
    settleSession: (...args: unknown[]) => settleSessionMock(...args),
    unsettleSession: (...args: unknown[]) => unsettleSessionMock(...args)
  }
})

vi.mock('./sidebar/session-actions-menu', async () => {
  const React = await import('react')

  return {
    SessionActionsMenu: ({ children, ...props }: { children: React.ReactNode } & Record<string, unknown>) => {
      sessionActionsMenuProps.current = props

      return React.createElement('div', { 'data-testid': 'session-actions-menu' }, children)
    }
  }
})

const BOT_SESSION = { id: 'bot-session', message_count: 9, title: 'Bot Chat' } as never
const PLAIN_SESSION = { id: 'plain-session', message_count: 4, title: 'Quarterly planning notes' } as never

function renderHeader(selectedSessionId: null | string, activeSessionId: null | string = 'runtime-1') {
  return render(
    <ChatHeader
      activeSessionId={activeSessionId}
      isRoutedSessionView={false}
      onDeleteSelectedSession={vi.fn()}
      onToggleSelectedPin={vi.fn()}
      selectedSessionId={selectedSessionId}
    />
  )
}

describe('ChatHeader identity slot', () => {
  let dispose: (() => void) | undefined

  beforeEach(() => {
    sessionActionsMenuProps.current = null
    $pinnedSessionIds.set([])
    $profiles.set([])
    $sessions.set([])
    $settledSessions.set([])
    clearAllSessionStates()
    settleSessionMock.mockClear()
    unsettleSessionMock.mockClear()
    cancelSettleWhenDoneMock.mockClear()
  })

  afterEach(() => {
    dispose?.()
    dispose = undefined
    cleanup()
    $sessions.set([])
    $settledSessions.set([])
    clearAllSessionStates()
    $profiles.set([])
  })

  it('opens the titlebar menu as a tab surface, so it never offers Open in new tab', () => {
    $sessions.set([PLAIN_SESSION])

    renderHeader('plain-session')

    // The active chat IS a tab: the shared menu omits "Open in new tab" for this surface.
    expect(sessionActionsMenuProps.current?.surface).toBe('tab')
  })

  it('replaces a claimed generic title with the contributed name and badge', () => {
    const contribution: ChatHeaderIdentityContribution = {
      resolve: ({ sessionId }) =>
        sessionId === 'bot-session'
          ? {
              badge: <span data-testid="bot-badge">A</span>,
              title: 'Ada Lovelace'
            }
          : null
    }

    dispose = registry.register({ area: CHAT_HEADER_IDENTITY_AREA, data: contribution, id: 'test:bot-identity' })
    $sessions.set([BOT_SESSION])

    renderHeader('bot-session')

    expect(screen.getByText('Ada Lovelace')).toBeTruthy()
    expect(screen.getByTestId('bot-badge')).toBeTruthy()
    expect(screen.queryByText('Bot Chat')).toBeNull()
  })

  it('leaves a non-bot chat title untouched when every contribution declines', () => {
    dispose = registry.register({
      area: CHAT_HEADER_IDENTITY_AREA,
      data: { resolve: () => null } satisfies ChatHeaderIdentityContribution,
      id: 'test:declining-identity'
    })
    $sessions.set([PLAIN_SESSION])

    renderHeader('plain-session')

    expect(screen.getByText('Quarterly planning notes')).toBeTruthy()
    expect(screen.queryByTestId('bot-badge')).toBeNull()
  })

  it('keeps the label truncated and the badge rigid at narrow widths', () => {
    dispose = registry.register({
      area: CHAT_HEADER_IDENTITY_AREA,
      data: {
        resolve: () => ({
          badge: <span data-testid="bot-badge">A</span>,
          title: 'A very long bot name that must ellipsize without pushing the header controls'
        })
      } satisfies ChatHeaderIdentityContribution,
      id: 'test:long-identity'
    })
    $sessions.set([BOT_SESSION])

    renderHeader('bot-session')

    const label = screen.getByText(/A very long bot name/)
    expect(label.className).toContain('truncate')
    expect(screen.getByTestId('bot-badge').parentElement?.className).toContain('shrink-0')
  })

  it('keeps other plugin subscriptions alive when one disposer throws', () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => undefined)
    const disposedCleanly = vi.fn()
    const disposeThrowing = registry.register({
      area: CHAT_HEADER_IDENTITY_AREA,
      data: {
        resolve: () => null,
        subscribe: () => () => {
          throw new Error('broken plugin cleanup')
        }
      } satisfies ChatHeaderIdentityContribution,
      id: 'test:throwing-identity'
    })
    const disposeClean = registry.register({
      area: CHAT_HEADER_IDENTITY_AREA,
      data: {
        resolve: () => null,
        subscribe: () => disposedCleanly
      } satisfies ChatHeaderIdentityContribution,
      id: 'test:clean-identity'
    })

    $sessions.set([PLAIN_SESSION])
    const { unmount } = renderHeader('plain-session')

    unmount()

    expect(disposedCleanly).toHaveBeenCalledTimes(1)
    expect(warn).toHaveBeenCalled()

    disposeThrowing()
    disposeClean()
    warn.mockRestore()
  })

  it('follows the selected session when switching between owned chats', () => {
    const names: Record<string, string> = { 'first-chat': 'First Bot', 'second-chat': 'Second Bot' }
    dispose = registry.register({
      area: CHAT_HEADER_IDENTITY_AREA,
      data: {
        resolve: ({ sessionId }) => (names[sessionId] ? { title: names[sessionId] } : null)
      } satisfies ChatHeaderIdentityContribution,
      id: 'test:switching-identity'
    })
    $sessions.set([
      { id: 'first-chat', message_count: 2, title: 'Bot Chat' } as never,
      { id: 'second-chat', message_count: 7, title: 'Bot Chat' } as never
    ])

    const { rerender } = renderHeader('first-chat')

    expect(screen.getByText('First Bot')).toBeTruthy()

    act(() => {
      rerender(
        <ChatHeader
          activeSessionId="runtime-2"
          isRoutedSessionView={false}
          onDeleteSelectedSession={vi.fn()}
          onToggleSelectedPin={vi.fn()}
          selectedSessionId="second-chat"
        />
      )
    })

    expect(screen.getByText('Second Bot')).toBeTruthy()
    expect(screen.queryByText('First Bot')).toBeNull()
  })

  it('renders Settle, Settle when done, and Move back to active header actions for idle, running, and settled chats', () => {
    $sessions.set([PLAIN_SESSION])
    const { rerender } = renderHeader('plain-session')

    const settleBtn = screen.getByRole('button', { name: 'Settle' })
    fireEvent.click(settleBtn)
    expect(settleSessionMock).toHaveBeenCalledWith(PLAIN_SESSION, { advanceIfOpen: true })

    act(() => {
      publishSessionState('runtime-1', { ...createClientSessionState('plain-session'), busy: true })
    })
    expect(screen.getByRole('button', { name: 'Settle when done' })).toBeTruthy()

    act(() => {
      clearAllSessionStates()
      $sessions.set([])
      $settledSessions.set([{ ...(PLAIN_SESSION as object), settled: true, settled_at: 1000 } as never])
      rerender(
        <ChatHeader
          activeSessionId="runtime-1"
          isRoutedSessionView={false}
          onDeleteSelectedSession={vi.fn()}
          onToggleSelectedPin={vi.fn()}
          selectedSessionId="plain-session"
        />
      )
    })

    const unsettleBtn = screen.getByRole('button', { name: 'Unsettle' })
    fireEvent.click(unsettleBtn)
    expect(unsettleSessionMock).toHaveBeenCalledTimes(1)
  })
})
