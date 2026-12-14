import { act, cleanup, render } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { stubThreadEnvironment } from '@/components/assistant-ui/test-utils'
import { useTranscriptWindow } from '@/components/assistant-ui/thread/transcript-window'
import { useTimelineHistory } from '@/components/assistant-ui/thread/use-timeline-history'
import { $primaryGatewayRoute } from '@/store/gateway-primary-route'
import { $activeGatewayProfile } from '@/store/profile'
import { $sessions, _resetSessionOwnerHintsForTests, setConnection, setSessionOwnerHint } from '@/store/session'
import { makeSessionInfo } from '@/test/session-info'

import { PRIMARY_SESSION_VIEW, SessionViewProvider } from './session-view'

import { ChatRuntimeBoundary } from '.'

stubThreadEnvironment()

const api = vi.fn(async ({ path }: { path: string }) => {
  const profile = new URL(path, 'http://test').searchParams.get('profile')

  return path.includes('/timeline?')
    ? { entries: [{ row_id: 4, preview: profile }], pagination: { has_more: false } }
    : { messages: [{ id: 4, role: 'user', content: profile, timestamp: 1 }], pagination: { offset: 0, returned: 1 } }
})

beforeEach(() => {
  vi.useFakeTimers()
  api.mockClear()
  Object.defineProperty(window, 'hermesDesktop', { configurable: true, value: { api } })
  setConnection({ connectionId: 'local', mode: 'local' } as never)
  $activeGatewayProfile.set('default')
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  $sessions.set([])
  $primaryGatewayRoute.set({ connectionId: null, mode: null })
  setConnection(null)
  _resetSessionOwnerHintsForTests({ storage: true })
})

function mount(id: string) {
  const view = {
    ...PRIMARY_SESSION_VIEW,
    $storedId: atom<string | null>(id),
    $runtimeId: atom<string | null>(null),
    $messages: atom([])
  }
  let index!: ReturnType<typeof useTimelineHistory>
  let history!: ReturnType<typeof useTranscriptWindow>

  function Observe() {
    index = useTimelineHistory()
    history = useTranscriptWindow()

    return null
  }

  const callbacks = { onEdit: vi.fn(), onReload: vi.fn(), onCancel: vi.fn(), onThreadMessagesChange: vi.fn() }
  const tree = (routeOwner?: { connectionId: string; profile: string }) => (
    <SessionViewProvider value={view}>
      <ChatRuntimeBoundary busy={false} routeOwner={routeOwner} suppressMessages={false} {...callbacks}>
        <Observe />
      </ChatRuntimeBoundary>
    </SessionViewProvider>
  )
  const mounted = render(tree())

  return {
    view,
    select: (owner: { connectionId: string; profile: string }) => mounted.rerender(tree(owner)),
    load: () => act(async () => {
      await index.loadMore()
    }),
    jump: () => act(async () => {
      await history.revealRow(4, new AbortController().signal)
    }),
    get preview() {
      return index.entries?.[0]?.preview
    },
    get historical() {
      return history.isHistorical
    }
  }
}

it('keeps an untagged named row on the primary for both the timeline and its history jump', async () => {
  $primaryGatewayRoute.set({ connectionId: 'primary', mode: 'remote' })
  $sessions.set([makeSessionInfo({ id: 'named', profile: 'ops' })])
  const chat = mount('named')
  await chat.load()
  await chat.jump()

  expect(chat.preview).toBe('ops')
  expect(chat.historical).toBe(true)
  expect(api.mock.calls.map(([call]) => call)).toMatchObject([
    { connectionId: 'primary', path: expect.stringMatching(/\/timeline\?.*profile=ops/) },
    { connectionId: 'primary', path: expect.stringMatching(/\/messages\/around\?.*profile=ops/) }
  ])
  act(() => $sessions.set([makeSessionInfo({ id: 'named', profile: 'other' })]))
  expect(chat.preview).toBeUndefined()
  expect(chat.historical).toBe(false)
})

it('retargets an unnamed fallback when the displayed ID gains a backend alias before runtime binding', async () => {
  const chat = mount('unlisted')
  act(() => chat.view.$runtimeId.set('not-bound-yet'))
  await chat.load()
  expect(chat.preview).toBe('default')
  act(() => setSessionOwnerHint('unlisted', { connectionId: 'box', profile: 'dial', targetProfile: 'agent' }))
  expect(chat.preview).toBeUndefined()
  await chat.load()
  await chat.jump()
  expect(chat.preview).toBe('agent')
  expect(chat.historical).toBe(true)
  expect(api.mock.calls.slice(1).map(([call]) => call)).toMatchObject([
    { connectionId: 'box', path: expect.stringMatching(/\/timeline\?.*profile=agent/) },
    { connectionId: 'box', path: expect.stringMatching(/\/messages\/around\?.*profile=agent/) }
  ])
})

it('hides cached marks on a late collision and lets an explicit profile reopen the same ID', async () => {
  const original = { connectionId: 'local', profile: 'dial', targetProfile: 'default' }
  setSessionOwnerHint('collision', original)
  const chat = mount('collision')
  await chat.load()
  await chat.jump()
  expect(chat.preview).toBe('default')
  expect(chat.historical).toBe(true)

  act(() => setSessionOwnerHint('collision', { ...original, targetProfile: 'review' }))
  expect(chat.preview).toBeUndefined()
  expect(chat.historical).toBe(false)
  await chat.load()
  await chat.jump()
  expect(api).toHaveBeenCalledTimes(2)

  chat.select({ connectionId: 'local', profile: 'review' })
  await chat.load()
  await chat.jump()
  expect(chat.preview).toBe('review')
  expect(chat.historical).toBe(true)
  act(() => chat.view.$storedId.set('next'))
  expect(chat.preview).toBeUndefined()
  expect(chat.historical).toBe(false)
})
