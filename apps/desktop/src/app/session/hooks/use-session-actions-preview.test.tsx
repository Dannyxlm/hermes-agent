import { act, cleanup, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getLatestSessionMessages, getSession, setSessionUnreadRemote } from '@/hermes'
import { createClientSessionState } from '@/lib/chat-runtime'
import { clearClarifyRequest } from '@/store/clarify'
import { requestGatewayForAgent, requestGatewayForProfile } from '@/store/gateway'
import { ensureGatewayAgent } from '@/store/profile'
import {
  $activeSessionId,
  $messages,
  $resumeFailedSessionId,
  $selectedStoredSessionId,
  $sessions,
  setActiveSessionId,
  setConnection,
  setMessages,
  setResumeFailedSessionId,
  setSelectedStoredSessionId,
  setSessions,
  setSessionStartedAt
} from '@/store/session'
import { $removedSessionIds, tombstoneSessions, untombstoneSessions } from '@/store/session-removal'
import { loadTranscriptTail } from '@/store/transcript-tail-cache'

import { deferred } from '../../../test/deferred'
import type { ClientSessionState } from '../../types'

import { ResumeHarness, storedSession } from './use-session-actions-harness'

vi.mock('@/hermes', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  deleteSession: vi.fn(),
  getSession: vi.fn(),
  getAllSessionMessages: vi.fn(),
  getLatestSessionMessages: vi.fn(),
  listAllProfileSessions: vi.fn(),
  setApiRequestProfile: vi.fn(),
  setSessionArchived: vi.fn(),
  setSessionUnreadRemote: vi.fn().mockResolvedValue({ ok: true })
}))

vi.mock('@/store/profile', async importOriginal => ({
  ...(await importOriginal<Record<string, unknown>>()),
  ensureGatewayAgent: vi.fn().mockResolvedValue(undefined),
  ensureGatewayProfile: vi.fn().mockResolvedValue(undefined)
}))

vi.mock('@/store/gateway', async importOriginal => {
  const original = await importOriginal<Record<string, unknown>>()

  return {
    ...original,
    // Default-preserving spy: tests that route by the active source override it.
    activeGatewayConnectionId: vi.fn(original.activeGatewayConnectionId as () => null | string),
    requestGatewayForAgent: vi.fn(),
    requestGatewayForProfile: vi.fn(),
    retainGatewayForAgent: vi.fn(async () => () => undefined)
  }
})

const clientState = (storedSessionId: string | null): ClientSessionState => createClientSessionState(storedSessionId)

describe('resumeSession early display while dialing', () => {
  beforeEach(() => {
    vi.mocked(requestGatewayForProfile).mockReset()
    vi.mocked(requestGatewayForAgent).mockReset()
  })

  afterEach(() => {
    cleanup()
    setActiveSessionId(null)
    setResumeFailedSessionId(null)
    setSessionStartedAt(null)
    setMessages([])
    setSessions([])
    vi.mocked(getSession).mockReset()
    vi.mocked(getLatestSessionMessages)
      .mockReset()
      .mockResolvedValue({ messages: [] } as never)
    vi.mocked(requestGatewayForAgent).mockReset()
    clearClarifyRequest()
    vi.mocked(requestGatewayForProfile).mockReset()
    setConnection(null)
    vi.restoreAllMocks()
  })

  it.each([
    'current',
    'default',
    'navigation',
    'retargeted',
    'hidden',
    'removed',
    'undo',
    'rebound',
    'wrong page',
    'wrong profile',
    'legacy',
    'malformed',
    'superseded'
  ])('can show confirmed cold REST rows before gateway readiness without binding a runtime (%s)', async scenario => {
    const gatewayReady = deferred<void>()
    const persisted = deferred<Awaited<ReturnType<typeof getLatestSessionMessages>>>()
    const owner = { connectionId: 'remote-display', profile: scenario === 'default' ? 'default' : 'work' }
    const row = storedSession({
      id: 'display-root',
      profile: scenario === 'default' ? undefined : 'work',
      connection_id: owner.connectionId,
      message_count: 1
    })
    const other = { ...row, connection_id: 'other-display', _lineage_root_id: 'other-root' }
    const key = row.id
    const runtimeMap = { current: new Map<string, string>() }
    const stateMap = { current: new Map<string, ClientSessionState>() }
    const later = [{ id: 'later', role: 'assistant' as const, parts: [{ type: 'text' as const, text: 'newer view' }] }]
    let route = 'first'
    window.localStorage.clear()
    setSessions([other, row])
    vi.mocked(ensureGatewayAgent).mockClear().mockReturnValueOnce(gatewayReady.promise)
    vi.mocked(getLatestSessionMessages).mockClear().mockReturnValueOnce(persisted.promise)
    vi.mocked(requestGatewayForAgent).mockResolvedValue({
      session_id: 'rt-display',
      resumed: key,
      session_key: key,
      messages: [],
      messages_omitted: true,
      message_count: 1,
      running: false,
      info: {}
    } as never)
    let resume!: Parameters<Parameters<typeof ResumeHarness>[0]['onReady']>[0]
    render(
      <ResumeHarness
        getRouteToken={() => route}
        onReady={ready => (resume = ready)}
        requestGateway={vi.fn()}
        runtimeIdByStoredSessionIdRef={runtimeMap}
        sessionStateByRuntimeIdRef={stateMap}
      />
    )
    let opening!: Promise<unknown>
    await act(async () => {
      opening = resume(key, true, owner)
    })
    try {
      expect(ensureGatewayAgent).toHaveBeenCalledWith(owner.connectionId, owner.profile)
      expect(getLatestSessionMessages).toHaveBeenCalledWith(key, owner, { handoff: 'consume' })
      if (scenario === 'navigation') {
        route = 'next'
        setMessages(later)
      } else if (scenario === 'retargeted' || scenario === 'hidden') {
        act(() =>
          setSessions([
            other,
            scenario === 'hidden' ? { ...row, hidden: true } : { ...row, _lineage_root_id: 'another-root' }
          ])
        )
      } else if (scenario === 'removed') {
        $removedSessionIds.set(new Set([key]))
      } else if (scenario === 'undo') {
        tombstoneSessions([key])
        untombstoneSessions([key])
      } else if (scenario === 'rebound') {
        runtimeMap.current.set(key, 'newer-runtime')
        stateMap.current.set('newer-runtime', { ...clientState(key), owner, transcriptAuthorityEpoch: 1 })
      } else if (scenario === 'superseded') {
        setMessages(later)
      }

      await act(async () => {
        persisted.resolve({
          messages:
            scenario === 'malformed' ? [null as never] : [{ role: 'assistant', content: 'cold display', timestamp: 1 }],
          session_id: scenario === 'wrong page' ? 'other-tip' : key,
          profile: scenario === 'wrong profile' ? 'other' : scenario === 'legacy' ? undefined : owner.profile
        })
      })
      expect(requestGatewayForAgent).not.toHaveBeenCalled()
      expect($activeSessionId.get()).toBeNull()
      expect(loadTranscriptTail(key, owner)).toBeNull()
      const display = $messages.get()
      if (scenario === 'current' || scenario === 'default') {
        expect(JSON.stringify(display)).toContain('cold display')
        await act(async () => {
          gatewayReady.resolve()
          await opening
        })
        expect($activeSessionId.get()).toBe('rt-display')
        expect($messages.get()).toBe(display)
        expect(getLatestSessionMessages).toHaveBeenCalledOnce()
      } else if (scenario === 'wrong profile' || scenario === 'legacy') {
        expect(display).toEqual([])
        vi.mocked(getLatestSessionMessages).mockResolvedValueOnce({
          messages: [{ role: 'assistant', content: 'another wrong page', timestamp: 2 }],
          session_id: key,
          profile: 'other'
        })
        await act(async () => {
          gatewayReady.resolve()
          await opening
        })
        if (scenario === 'wrong profile') {
          // The RPC omitted history, so a second wrong page leaves retry armed.
          expect($activeSessionId.get()).toBeNull()
          expect($resumeFailedSessionId.get()).toBe(key)
          expect($messages.get()).toEqual([])
          expect(loadTranscriptTail(key, owner)).toBeNull()
          expect(getLatestSessionMessages).toHaveBeenCalledTimes(2)
          expect(getLatestSessionMessages).toHaveBeenLastCalledWith(key, owner)
        } else {
          expect($activeSessionId.get()).toBe('rt-display')
          expect(JSON.stringify($messages.get())).toContain('cold display')
          expect(getLatestSessionMessages).toHaveBeenCalledOnce()
        }
      } else {
        expect(display).toEqual(scenario === 'superseded' || scenario === 'navigation' ? later : [])
      }
    } finally {
      route = 'leave'
      $removedSessionIds.set(new Set())
      persisted.resolve({ messages: [], session_id: key })
      gatewayReady.resolve()
      await opening
      window.localStorage.clear()
    }
  })

  it.each(['wrong chat', 'new tip', 'offline'])(
    'holds an unknown REST session until the gateway confirms the compression target (%s)',
    async scenario => {
      const id = 'requested-root'
      const owner = { connectionId: 'remote-tip', profile: 'work' }
      const rpc = deferred<never>()
      const tip = 'candidate-tip'
      const target = scenario === 'new tip' ? tip : id
      const row = storedSession({ id, connection_id: owner.connectionId, profile: owner.profile, message_count: 1 })
      setSessions([row])
      vi.mocked(getLatestSessionMessages).mockResolvedValue({
        session_id: tip,
        profile: owner.profile,
        messages: [{ role: 'assistant', content: 'candidate history', timestamp: 1 }]
      })
      vi.mocked(requestGatewayForAgent).mockReturnValueOnce(rpc.promise)
      let resume!: Parameters<Parameters<typeof ResumeHarness>[0]['onReady']>[0]
      render(<ResumeHarness onReady={ready => (resume = ready)} requestGateway={vi.fn()} />)
      window.localStorage.clear()
      let opening!: Promise<unknown>
      await act(async () => {
        opening = resume(id, true, owner)
      })
      try {
        expect(requestGatewayForAgent).toHaveBeenCalledOnce()
        expect($messages.get()).toEqual([])
        expect(loadTranscriptTail(id, owner)).toBeNull()
        await act(async () => {
          if (scenario === 'offline') {
            rpc.reject(new Error('offline'))
          } else {
            rpc.resolve({
              session_id: 'rt-tip',
              resumed: target,
              session_key: target,
              info: {},
              messages: [],
              messages_omitted: true,
              message_count: 1,
              running: false
            } as never)
          }
          await opening
        })
        if (scenario === 'new tip') {
          expect($activeSessionId.get()).toBe('rt-tip')
          expect(JSON.stringify($messages.get())).toContain('candidate history')
        } else {
          expect($activeSessionId.get()).toBeNull()
          expect($resumeFailedSessionId.get()).toBe(id)
          expect($messages.get()).toEqual([])
          expect(loadTranscriptTail(id, owner)).toBeNull()
        }
      } finally {
        rpc.reject(new Error('cleanup'))
        await opening.catch(() => undefined)
        window.localStorage.clear()
      }
    }
  )

  it('starts a cold read when only the detail response supplies a tagged owner', async () => {
    const gateway = deferred<void>()
    const id = 'unlisted-cold'
    const owner = { connectionId: 'remote-resolved', profile: 'work' }
    window.localStorage.clear()
    vi.mocked(getSession).mockResolvedValueOnce(
      storedSession({ id, connection_id: owner.connectionId, profile: owner.profile })
    )
    vi.mocked(ensureGatewayAgent).mockClear().mockReturnValueOnce(gateway.promise)
    vi.mocked(getLatestSessionMessages)
      .mockClear()
      .mockResolvedValueOnce({
        session_id: id,
        profile: owner.profile,
        messages: [{ role: 'assistant', content: 'from detail', timestamp: 1 }]
      })
    vi.mocked(requestGatewayForAgent).mockResolvedValue({
      session_id: 'live-detail',
      session_key: id,
      resumed: id,
      messages: [],
      messages_omitted: true,
      running: false,
      info: {}
    } as never)
    let resume!: Parameters<Parameters<typeof ResumeHarness>[0]['onReady']>[0]
    render(<ResumeHarness onReady={ready => (resume = ready)} requestGateway={vi.fn()} />)
    let opening!: Promise<unknown>
    await act(async () => {
      opening = resume(id, true)
    })
    try {
      expect(ensureGatewayAgent).toHaveBeenCalledWith(owner.connectionId, owner.profile)
      expect(getLatestSessionMessages).toHaveBeenCalledWith(id, owner, { handoff: 'consume' })
      expect(JSON.stringify($messages.get())).toContain('from detail')
      expect(requestGatewayForAgent).not.toHaveBeenCalled()
      await act(async () => {
        gateway.resolve()
        await opening
      })
      expect($activeSessionId.get()).toBe('live-detail')
      expect(getLatestSessionMessages).toHaveBeenCalledOnce()
    } finally {
      gateway.resolve()
      await opening
      window.localStorage.clear()
    }
  })

  it.each(['dial error', 'removed', 'resume error'])(
    'keeps aliased cold reads display-only across %s',
    async reason => {
      const gateway = deferred<void>()
      const owner = { connectionId: 'rig-alias', profile: 'desktop', targetProfile: 'work' }
      const scope = { connectionId: owner.connectionId, profile: owner.targetProfile }
      const id = 'alias-cold'
      window.localStorage.clear()
      vi.mocked(getSession).mockResolvedValueOnce(
        storedSession({ id, _lineage_root_id: 'alias-parent', profile: 'work', message_count: 1 })
      )
      vi.mocked(ensureGatewayAgent).mockReturnValueOnce(gateway.promise)
      vi.mocked(getLatestSessionMessages)
        .mockResolvedValueOnce({
          session_id: id,
          profile: 'work',
          messages: [{ role: 'assistant', content: 'confirmed', timestamp: 1 }]
        })
        .mockRejectedValue(new Error('detached'))
      vi.mocked(requestGatewayForAgent).mockRejectedValue(new Error('detached'))
      let resume!: Parameters<Parameters<typeof ResumeHarness>[0]['onReady']>[0]
      render(<ResumeHarness onReady={ready => (resume = ready)} requestGateway={vi.fn()} />)
      let opening!: Promise<unknown>
      await act(async () => {
        opening = resume(id, true, owner)
      })
      try {
        expect(JSON.stringify($messages.get())).toContain('confirmed')
        expect(getSession).toHaveBeenCalledWith(id, scope)
        expect(requestGatewayForAgent).not.toHaveBeenCalled()
        expect($activeSessionId.get()).toBeNull()
        expect(loadTranscriptTail(id, scope)).toBeNull()
        if (reason === 'dial error') {
          await act(async () => {
            gateway.reject(new Error('dial failed'))
            await expect(opening).rejects.toThrow('dial failed')
          })
          expect($resumeFailedSessionId.get()).toBe(id)
        } else {
          if (reason === 'removed') {
            tombstoneSessions(['alias-parent'])
          }
          await act(async () => {
            gateway.resolve()
            await opening
          })
        }
        expect($activeSessionId.get()).toBeNull()
        if (reason === 'resume error') {
          expect(JSON.stringify($messages.get())).toContain('confirmed')
          expect($resumeFailedSessionId.get()).toBeNull()
          expect(requestGatewayForAgent).toHaveBeenCalledOnce()
        } else {
          expect($messages.get()).toEqual([])
          expect(loadTranscriptTail(id, scope)).toBeNull()
          expect(requestGatewayForAgent).not.toHaveBeenCalled()
        }
      } finally {
        untombstoneSessions(['alias-parent'])
        gateway.resolve()
        await opening.catch(() => undefined)
        window.localStorage.clear()
      }
    }
  )

  it.each(['denied', 'pending'])('opens a twin chat with one optional resolved read mark (%s)', async outcome => {
    const id = 'unread-twin'
    const owner = { connectionId: 'selected', profile: 'alias', targetProfile: 'worker' }
    const write = deferred<{ ok: boolean }>()
    const dial = deferred<void>()
    const original = storedSession({ id, connection_id: 'other', profile: 'alias', unread: true })
    setSessions([original, { ...original, connection_id: owner.connectionId }])
    vi.mocked(setSessionUnreadRemote).mockClear().mockReturnValueOnce(write.promise)
    vi.mocked(ensureGatewayAgent).mockReturnValueOnce(dial.promise)
    vi.mocked(getLatestSessionMessages).mockResolvedValue({ session_id: id, profile: 'worker', messages: [] })
    vi.mocked(requestGatewayForAgent).mockResolvedValue({
      session_id: 'rt-read-mark',
      resumed: id,
      session_key: id,
      message_count: 0,
      messages: [],
      info: {}
    } as never)
    let resume!: Parameters<Parameters<typeof ResumeHarness>[0]['onReady']>[0]
    render(<ResumeHarness onReady={ready => (resume = ready)} requestGateway={vi.fn()} />)
    let opening!: Promise<unknown>
    await act(async () => {
      opening = resume(id, true, owner)
      expect($selectedStoredSessionId.get()).toBe(id)
      expect(setSessionUnreadRemote).not.toHaveBeenCalled()
    })
    try {
      expect(setSessionUnreadRemote).toHaveBeenCalledWith(id, false, { connectionId: 'selected', profile: 'worker' })
      expect($sessions.get().map(row => row.unread)).toEqual([true, false])
      if (outcome === 'denied') {
        await act(async () => write.resolve({ ok: false }))
        expect($sessions.get()[1]?.unread).toBe(true)
      }
      await act(async () => {
        dial.resolve()
        await opening
      })
      expect($activeSessionId.get()).toBe('rt-read-mark')
      expect(setSessionUnreadRemote).toHaveBeenCalledOnce()
    } finally {
      await act(async () => {
        dial.resolve()
        write.resolve({ ok: true })
        await opening
        setSelectedStoredSessionId(null)
      })
    }
  })

  it('publishes only the last read across A → B → A with the same stored id on both connections', async () => {
    const id = 'twin-socket'
    const a = { connectionId: 'a', profile: 'work' }
    const b = { connectionId: 'b', profile: 'work' }
    const dial = deferred<void>()
    const reads = [0, 1, 2].map(() => deferred<Awaited<ReturnType<typeof getLatestSessionMessages>>>())
    const jobs: Promise<unknown>[] = []
    window.localStorage.clear()
    setSessions([a, b].map(owner => storedSession({ id, profile: owner.profile, connection_id: owner.connectionId })))
    vi.mocked(ensureGatewayAgent).mockClear()
    vi.mocked(getLatestSessionMessages).mockClear()
    vi.mocked(requestGatewayForAgent).mockResolvedValue({
      session_id: 'live-a',
      session_key: id,
      resumed: id,
      messages: [],
      messages_omitted: true,
      running: false,
      info: {}
    } as never)
    let resume!: Parameters<Parameters<typeof ResumeHarness>[0]['onReady']>[0]
    render(<ResumeHarness onReady={ready => (resume = ready)} requestGateway={vi.fn()} />)
    try {
      for (const [index, owner] of [a, b, a].entries()) {
        vi.mocked(ensureGatewayAgent).mockReturnValueOnce(dial.promise)
        vi.mocked(getLatestSessionMessages).mockReturnValueOnce(reads[index]!.promise)
        await act(async () => {
          jobs.push(resume(id, true, owner))
        })
      }
      expect(ensureGatewayAgent).toHaveBeenCalledTimes(3)
      for (const index of [2, 1, 0]) {
        await act(async () => {
          reads[index]!.resolve({
            session_id: id,
            profile: 'work',
            messages: [{ role: 'assistant', content: 'visit ' + index, timestamp: 1 }]
          })
        })
        expect(JSON.stringify($messages.get())).toContain('visit 2')
      }
      expect(requestGatewayForAgent).not.toHaveBeenCalled()
      expect(loadTranscriptTail(id, a)).toBeNull()
      await act(async () => {
        dial.resolve()
        await Promise.all(jobs)
      })
      expect(requestGatewayForAgent).toHaveBeenCalledOnce()
      expect($activeSessionId.get()).toBe('live-a')
      expect(JSON.stringify(loadTranscriptTail(id, a))).toContain('visit 2')
      expect(loadTranscriptTail(id, b)).toBeNull()
    } finally {
      dial.resolve()
      for (const read of reads) {
        read.resolve({ messages: [], session_id: id })
      }
      await Promise.all(jobs)
      window.localStorage.clear()
    }
  })
})
