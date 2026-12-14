import { JsonRpcGatewayClient } from '@hermes/shared'
import { act, cleanup, renderHook } from '@testing-library/react'
import { useRef } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { HermesGateway } from '@/api/client'
import { PRIMARY_SESSION_VIEW } from '@/app/chat/session-view'
import { en } from '@/i18n/en'
import { chatMessageText, textPart } from '@/lib/chat-messages'
import {
  $connection,
  $messages,
  setActiveSessionId,
  setAwaitingResponse,
  setBusy,
  setMessages,
  setSelectedStoredSessionId,
  setSessions
} from '@/store/session'
import { clearAllSessionStates } from '@/store/session-states'
import { makeSessionInfo } from '@/test/session-info'

import { useSessionStateCache } from '../use-session-state-cache'

import { storedJournal } from './prepared-submissions-test-utils'
import { useSubmitPrompt } from './submit'

const SID = 'local-first-input'
const INPUT = 'Prepare the weekly report'

function mount(startBeforeReceipt = false, gateway?: HermesGateway) {
  let start = () => undefined

  const request = vi.fn(async (_method: string, params: Record<string, unknown>) => {
    if (startBeforeReceipt) {
      start()
    }

    return { admission_id: 'admission-1', submission_id: params.submission_id, session_id: SID, status: 'queued' }
  })

  const hook = renderHook(() => {
    const busyRef = useRef(false)

    const cache = useSessionStateCache({
      activeSessionId: SID,
      selectedStoredSessionId: SID,
      busyRef,
      setMessages,
      setBusy,
      setAwaitingResponse
    })

    const submit = useSubmitPrompt({
      ...cache,
      busyRef,
      copy: en.desktop,
      createBackendSessionForSend: async () => null,
      getRoutedStoredSessionId: () => SID,
      getRouteToken: () => `/${SID}`,
      requestGateway: gateway?.request.bind(gateway) ?? request as Parameters<typeof useSubmitPrompt>[0]['requestGateway'],
      resumeStoredSession: async () => undefined,
      syncAttachmentsForSubmit: async (sessionId, attachments) => ({ sessionId, attachments })
    })

    return { cache, submit }
  })

  act(() => {
    hook.result.current.cache.updateSessionState(SID, state => state, SID)
  })

  start = () => {
    hook.result.current.cache.updateSessionState(
      SID,
      state => ({
        ...state,
        busy: true,
        awaitingResponse: true,
        turnLive: true,
        turnStartedAt: 1234
      }),
      SID
    )
  }

  return { hook, request }
}

beforeEach(() => {
  window.localStorage.clear()
  clearAllSessionStates()
  setMessages([])
  setBusy(false)
  setAwaitingResponse(false)
  setActiveSessionId(SID)
  setSelectedStoredSessionId(SID)
  setSessions([makeSessionInfo({ id: SID, source: 'gui', message_count: 0 })])
  $connection.set({
    mode: 'local',
    connectionId: 'local',
    profile: 'default',
    baseUrl: 'http://127.0.0.1:1',
    wsUrl: 'ws://127.0.0.1:1/api/ws?native_dial=1',
    token: '',
    logs: [],
    isFullscreen: false,
    nativeOverlayWidth: 0,
    windowButtonPosition: null
  })
})

afterEach(() => {
  cleanup()
  clearAllSessionStates()
  setMessages([])
  setBusy(false)
  setAwaitingResponse(false)
  setActiveSessionId(null)
  setSelectedStoredSessionId(null)
  setSessions([])
  $connection.set(null)
  vi.restoreAllMocks()
})

it.each([false, true])('keeps first input visible when a queued receipt races start=%s', async startBeforeReceipt => {
  const { hook, request } = mount(startBeforeReceipt)
  await act(async () => {
    expect(await hook.result.current.submit(INPUT)).toBe(true)
  })
  expect(request).toHaveBeenCalledTimes(1)
  expect(PRIMARY_SESSION_VIEW.$messages.get().map(chatMessageText)).toEqual([INPUT])
  expect(PRIMARY_SESSION_VIEW.$messagesEmpty.get()).toBe(false)
  expect(PRIMARY_SESSION_VIEW.$busy.get()).toBe(true)

  if (startBeforeReceipt) {
    expect(hook.result.current.cache.sessionStateByRuntimeIdRef.current.get(SID)).toMatchObject({
      turnLive: true,
      turnStartedAt: 1234
    })
  }
})

it('does not graft explicitly queued input onto the active turn', async () => {
  const { hook } = mount()
  act(() => {
    hook.result.current.cache.updateSessionState(
      SID,
      state => ({
        ...state,
        busy: true,
        turnLive: true,
        messages: [{ id: 'current-answer', role: 'assistant', parts: [textPart('Still working')] }]
      }),
      SID
    )
  })
  await act(async () => {
    expect(await hook.result.current.submit(INPUT, { fromQueue: true })).toBe(true)
  })
  expect(PRIMARY_SESSION_VIEW.$messages.get().map(chatMessageText)).toEqual(['Still working'])
  expect(PRIMARY_SESSION_VIEW.$busy.get()).toBe(true)
  expect($messages.get().some(message => chatMessageText(message) === INPUT)).toBe(false)
})

async function coldAttach(ref: { session_id: string; profile_id: string }, beforeReply?: () => void, owner = 'owner', status = 'queued') {
  vi.spyOn(JsonRpcGatewayClient.prototype, 'connect').mockResolvedValue()
  const wire: string[] = []
  vi.spyOn(JsonRpcGatewayClient.prototype, 'request').mockImplementation(async (method, params) => {
    if (method === 'session.resume') {
      return { session_id: owner, stored_session_id: owner, revision: 3, execution_generation: 8, messages: [],
        info: { profile_name: 'default', profile_id: '/profiles/main' } } as never
    }
    if (method !== 'prompt.submit') { return {} as never }
    wire.push(String(params?.session_id))
    beforeReply?.()

    return { admission_id: 'server-admission', ref, status } as never
  })
  const gateway = new HermesGateway()
  await gateway.connect('ws://localhost/api/ws?native_dial=browser')

  return { wire, gateway }
}

const expectedOwner = { session_id: 'owner', profile_id: '/profiles/main' }

it.each([false, true])('accepts the canonical owner of a segment even when start beats receipt=%s', async early => {
  const beforeReply = vi.fn()
  const { gateway, wire } = await coldAttach(expectedOwner, beforeReply)
  const accepted = vi.fn()
  const { hook } = mount(false, gateway)
  if (early) {
    beforeReply.mockImplementation(() => hook.result.current.cache.updateSessionState('owner', state => ({
      ...state, busy: true, awaitingResponse: true, turnLive: true, turnStartedAt: 125, turnAdmissionId: 'server-admission'
    }), SID))
  }
  try {
    await act(async () => {
      expect(await hook.result.current.submit(INPUT, { onAccepted: accepted })).toBe(true)
    })
    expect(wire).toEqual(['owner'])
    expect(accepted).toHaveBeenCalledWith({ runtimeSessionId: 'owner', storedSessionId: SID })
    expect(storedJournal()).toEqual({})
    expect(hook.result.current.cache.activeSessionIdRef.current).toBe('owner')
    const rows = hook.result.current.cache.sessionStateByRuntimeIdRef.current
    expect(rows.get(SID)?.busy).toBe(false)
    expect(rows.get('owner')?.busy).toBe(true)
    expect(rows.get('owner')?.messages.map(chatMessageText)).toEqual([INPUT])
    if (early) { expect(rows.get('owner')).toMatchObject({ turnLive: true, turnStartedAt: 125 }) }
  } finally { gateway.close() }
})

it.each(['unknown', 'terminal'])('settles the aliased input for a %s receipt without waiting for a turn', async status => {
  const { gateway, wire } = await coldAttach(expectedOwner, undefined, 'owner', status)
  const { hook } = mount(false, gateway)
  try {
    await act(async () => {
      expect(await hook.result.current.submit(INPUT)).toBe(true)
    })
    expect(wire).toEqual(['owner'])
    expect(storedJournal()).toEqual({})
    const rows = hook.result.current.cache.sessionStateByRuntimeIdRef.current
    expect(rows.get(SID)?.busy).toBe(false)
    expect(rows.get('owner')).toMatchObject({ busy: false, awaitingResponse: false })
    expect(rows.get('owner')?.messages.map(chatMessageText)).toEqual(status === 'unknown' ? [INPUT] : [])
  } finally { gateway.close() }
})

it.each([
  ['owner', { ...expectedOwner, session_id: SID }], ['owner', { ...expectedOwner, profile_id: '/profiles/other' }],
  [SID, { session_id: SID, profile_id: '/profiles/other' }]
] as const)('preserves input when %s conflicts with receipt %j', async (owner, ref) => {
  const { gateway, wire } = await coldAttach(ref, undefined, owner)
  const accepted = vi.fn()
  const { hook } = mount(false, gateway)
  try {
    await act(async () => {
      expect(await hook.result.current.submit(INPUT, { onAccepted: accepted })).toBe(false)
    })
    expect(wire).toEqual([owner])
    expect(accepted).not.toHaveBeenCalled()
    expect(Object.values(storedJournal())).toHaveLength(1)
    expect(hook.result.current.cache.activeSessionIdRef.current).toBe(SID)
  } finally { gateway.close() }
})

it('does not switch the pane back after another chat took focus during admission', async () => {
  const beforeReply = vi.fn()
  const { gateway, wire } = await coldAttach(expectedOwner, beforeReply)
  const { hook } = mount(false, gateway)
  beforeReply.mockImplementation(() => {
    hook.result.current.cache.activeSessionIdRef.current = 'elsewhere'
    hook.result.current.cache.selectedStoredSessionIdRef.current = 'elsewhere'
  })
  try {
    await act(async () => {
      expect(await hook.result.current.submit(INPUT)).toBe(true)
    })
    expect(wire).toEqual(['owner'])
    expect(hook.result.current.cache.activeSessionIdRef.current).toBe('elsewhere')
    expect(storedJournal()).toEqual({})
  } finally { gateway.close() }
})
