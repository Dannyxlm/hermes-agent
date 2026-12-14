import { jsonRpcErrorFromFrame } from '@hermes/shared'
import { cleanup } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { en } from '@/i18n/en'
import { $queuedPromptsBySession, enqueueQueuedPrompt, isQueueParked, MAX_AUTO_DRAIN_ATTEMPTS, unparkQueuedPrompts } from '@/store/composer-queue'
import { $confirmRequest, settleConfirm } from '@/store/confirm'
import { $notifications, clearNotifications } from '@/store/notifications'
import * as sessionStates from '@/store/session-states'

import { actRender, Harness, type HarnessHandle, RUNTIME_SESSION_ID } from './index-test-utils'
import { clearStoredJournal } from './prepared-submissions-test-utils'
import { clearSingleFlightSessionResumeState } from './single-flight-resume'

vi.mock('@/hermes', async original => ({
  ...(await original<Record<string, unknown>>()),
  getLatestSessionMessages: vi.fn(async () => ({ messages: [], session_id: 'session' })),
  getProfiles: vi.fn(async () => ({ profiles: [] })),
  getSession: vi.fn()
}))

describe('legacy submission acknowledgement', () => {
  beforeEach(() => {
    clearSingleFlightSessionResumeState()
    clearStoredJournal()
    window.localStorage.removeItem('hermes.desktop.composerQueue.v1')
  })

  afterEach(() => {
    cleanup()
    clearNotifications()
    clearStoredJournal()
    window.localStorage.removeItem('hermes.desktop.composerQueue.v1')
  })

  it.each([
    jsonRpcErrorFromFrame({ code: 5019, message: 'dispatch failed', data: { dispatch_refused: false, delivery_uncertain: true } }),
    jsonRpcErrorFromFrame({ code: 4090, message: 'forward unconfirmed', data: { reason: 'SESSION_OWNER_UNCONFIRMED' } }),
    new Error('transport closed')
  ])('automatic queue retries cannot consume the legacy warning after %s', async failure => {
    let writes = 0
    clearNotifications()
    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      if (method !== 'prompt.submit') { return {} as never }
      if (params?.submission_id) { throw jsonRpcErrorFromFrame({ code: 4094, message: 'capability refused' }) }
      if (++writes === 1) { throw failure }

      return { status: 'streaming' } as never
    })
    let handle: HarnessHandle | null = null
    let route = 'initial'
    await actRender(
      <Harness
        getRouteToken={() => route}
        onReady={h => (handle = h)}
        rawAdmissionReceipts
        refreshSessions={async () => undefined}
        requestGateway={requestGateway}
      />
    )
    const entry = enqueueQueuedPrompt(RUNTIME_SESSION_ID, { text: 'queued fixture', attachments: [] })!
    const options = { fromQueue: true, submission_id: entry.id, storedSessionId: RUNTIME_SESSION_ID, sessionId: RUNTIME_SESSION_ID }
    const owner = vi.spyOn(sessionStates, 'knownOwnerForSession')
    let confirmed = false
    const asked: unknown[] = []
    const stop = $confirmRequest.listen(request => {
      if (request) {
        asked.push(request.description)
        if (asked.length === 2) { route = 'changed' }
        if (asked.length === 3) { owner.mockReturnValue('different-profile') }
        settleConfirm(confirmed)
      }
    })

    try {
      for (let round = 0; round < MAX_AUTO_DRAIN_ATTEMPTS; round++) {
        expect(await handle!.submitText(entry.text, options)).toBe(false)
      }
      expect(writes).toBe(1)
      expect(asked).toHaveLength(0)
      expect(isQueueParked(RUNTIME_SESSION_ID)).toBe(true)
      expect($notifications.get().map(n => n.message)).toContain(en.promptNotices.legacySendUnconfirmed)
      const manual = { ...options, manualQueueSend: true }
      expect(await handle!.submitText(entry.text, manual)).toBe(false)
      expect(await handle!.submitText(entry.text, options)).toBe(false)
      expect(writes).toBe(1)
      confirmed = true
      expect(await handle!.submitText(entry.text, manual)).toBe(false)
      expect(writes).toBe(1)
      expect(await handle!.submitText(entry.text, manual)).toBe(false)
      expect(writes).toBe(1)
      owner.mockRestore()
      expect(await handle!.submitText(entry.text, manual)).toBe(true)
      expect(asked).toEqual(Array(4).fill(en.promptNotices.legacySendUnconfirmed))
      expect(writes).toBe(2)
    } finally {
      stop()
      owner.mockRestore()
      unparkQueuedPrompts(RUNTIME_SESSION_ID)
      $queuedPromptsBySession.set({})
    }
  })

  it('does not replay an ambiguously accepted identityless send after timeout recovery', async () => {
    const submits: Record<string, unknown>[] = []

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      if (method === 'session.resume') {return { session_id: RUNTIME_SESSION_ID } as never}

      if (method !== 'prompt.submit') {return {} as never}
      submits.push(params!)

      if (submits.length === 1) {throw Object.assign(new Error('capability refused'), { code: 4094 })}

      if (submits.length === 2) {throw new Error('request timed out: prompt.submit')}

      return { admission_id: params?.submission_id, status: 'started' } as never
    })

    let handle: HarnessHandle | null = null
    await actRender(<Harness onReady={h => (handle = h)} rawAdmissionReceipts refreshSessions={async () => undefined} requestGateway={requestGateway} />)
    const accepted = await handle!.submitText('legacy accepted before ACK loss', { submission_id: 'legacy-timeout' })
    expect(submits.map(p => p.submission_id)).toEqual(['legacy-timeout', undefined])
    expect(accepted).toBe(false)
    expect(await handle!.submitText('legacy accepted before ACK loss', { submission_id: 'legacy-timeout' })).toBe(false)
    expect(submits).toHaveLength(2)
  })

  // Adolanium 6055121721: after a lost identityless (legacy) ACK, Enter on that exact text did
  // nothing forever. The explicit retry is refused once, visibly; a new send of the words is the
  // user's informed new turn and goes out.
  it('a lost legacy acknowledgement is surfaced once and never blocks sending the same text again', async () => {
    const submits: Record<string, unknown>[] = []
    clearNotifications()

    const requestGateway = vi.fn(async (method: string, params?: Record<string, unknown>) => {
      if (method === 'session.resume') {return { session_id: RUNTIME_SESSION_ID } as never}

      if (method !== 'prompt.submit') {return {} as never}
      submits.push(params!)

      // A legacy serve refuses every submission_id before admission.
      if (params?.submission_id) {throw Object.assign(new Error('capability refused'), { code: 4094 })}

      if (submits.length === 2) {throw new Error('request timed out: prompt.submit')}

      return { ok: true } as never
    })

    let handle: HarnessHandle | null = null
    await actRender(<Harness onReady={h => (handle = h)} rawAdmissionReceipts refreshSessions={async () => undefined} requestGateway={requestGateway} />)
    expect(await handle!.submitText('hello there', { submission_id: 'legacy-lost' })).toBe(false)
    expect(await handle!.submitText('hello there', { submission_id: 'legacy-lost' })).toBe(false)
    expect(submits).toHaveLength(2)
    const shown = $notifications.get().map(n => n.message)
    // The restored draft keeps its identity; pressing Enter again after the notice sends it.
    expect(await handle!.submitText('hello there', { submission_id: 'legacy-lost' })).toBe(true)
    expect(submits).toHaveLength(4)
    expect(shown).toContain(en.promptNotices.legacySendUnconfirmed)
  })
})
