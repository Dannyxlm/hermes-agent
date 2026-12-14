import { act, renderHook, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ComposerScope } from '@/app/chat/composer/scope'
import {
  $pendingSessionTiles,
  bindPendingSessionTile,
  closePendingSessionTile,
  failPendingSessionTile,
  openPendingSessionTile
} from '@/app/chat/pending-session-tile'
import { useSessionTileActions } from '@/app/chat/session-tile-actions'
import { createClientSessionState } from '@/lib/chat-runtime'
import {
  type ComposerAttachment,
  createComposerAttachmentOccurrenceId,
  createComposerAttachmentScope
} from '@/store/composer'
import { $connection, $sessions } from '@/store/session'
import { $sessionStates, $sessionTiles, type SessionTileDelegate, setSessionTileDelegate } from '@/store/session-states'

import { deferred } from '../../test/deferred'

const requestGateway = vi.fn()

vi.mock('@/i18n', () => ({
  useI18n: () => ({
    t: {
      desktop: {
        promptFailed: 'prompt failed',
        stopFailed: 'stop failed'
      }
    }
  })
}))

vi.mock('@/hermes', () => ({
  HermesGateway: class {},
  PROMPT_SUBMIT_REQUEST_TIMEOUT_MS: 1_000,
  setApiRequestProfile: vi.fn(),
  transcribeAudio: vi.fn()
}))

const RUNTIME_ID = 'runtime-tile'
const STORED_ID = 'stored-tile'
const HOST_PATH = 'C:\\Users\\alice\\Pictures\\photo.png'
const STAGED_PATH = '/root/.hermes/attachments/photo.png'
const THUMBNAIL = 'data:image/png;base64,dGh1bWJuYWls'
const FULL_SOURCE = 'data:image/png;base64,b3JpZ2luYWw='

function makeAttachment(occurrenceId = createComposerAttachmentOccurrenceId()): ComposerAttachment {
  return {
    detail: HOST_PATH,
    id: `image:${HOST_PATH}`,
    kind: 'image',
    label: 'photo.png',
    occurrenceId,
    path: HOST_PATH
  }
}

function makeUrlAttachment(label: string): ComposerAttachment {
  return {
    id: 'url:https://example.com',
    kind: 'url',
    label,
    refText: '@url:https://example.com'
  }
}

function makeFileAttachment(): ComposerAttachment {
  return {
    detail: 'C:\\Users\\alice\\Documents\\report.txt',
    id: 'file:report.txt',
    kind: 'file',
    label: 'report.txt',
    path: 'C:\\Users\\alice\\Documents\\report.txt',
    refText: '@file:`C:\\Users\\alice\\Documents\\report.txt`'
  }
}

function installDelegate(): void {
  const updateSession: SessionTileDelegate['updateSession'] = (runtimeId, updater) => {
    const current = $sessionStates.get()[runtimeId] ?? createClientSessionState(STORED_ID)
    const next = updater(current)
    $sessionStates.set({ ...$sessionStates.get(), [runtimeId]: next })

    return next
  }

  setSessionTileDelegate({
    archiveSession: vi.fn(async () => undefined),
    branchSession: vi.fn(async () => undefined),
    branchSessionAtMessage: vi.fn(async () => true),
    deleteSession: vi.fn(async () => undefined),
    executeSlash: vi.fn(async () => undefined),
    interruptSession: vi.fn(async () => undefined),
    resumeTile: vi.fn(async () => RUNTIME_ID),
    submitToSession: vi.fn(async () => ({
      runtimeSessionId: RUNTIME_ID,
      storedSessionId: null
    })),
    updateSession
  })
}

function createScope(): ComposerScope {
  return {
    $awaitingInput: atom(false),
    $messages: atom([]),
    attachments: createComposerAttachmentScope(),
    target: `tile:${STORED_ID}`
  }
}

describe('session tile attachment occurrence ownership', () => {
  beforeEach(() => {
    requestGateway.mockReset()
    $connection.set({ mode: 'local' } as never)
    $sessions.set([])
    $sessionStates.set({
      [RUNTIME_ID]: {
        ...createClientSessionState(STORED_ID),
        cwd: '/root'
      }
    })
    installDelegate()
    Object.defineProperty(window, 'hermesDesktop', {
      configurable: true,
      value: { readFileDataUrl: vi.fn(async () => FULL_SOURCE) }
    })
  })

  afterEach(() => {
    Reflect.deleteProperty(window, 'hermesDesktop')
    $connection.set(null)
    $sessions.set([])
    $sessionStates.set({})
    $sessionTiles.set([])
    for (const tile of $pendingSessionTiles.get()) {
      closePendingSessionTile(tile.key)
    }
  })

  function draftTile() {
    const draft = openPendingSessionTile(
      { cwd: '/root', dir: 'center', generic: true, profile: 'default', scope: { workspaceMode: 'sessions' } },
      vi.fn()
    )
    const scope = createScope()
    const { result } = renderHook(() =>
      useSessionTileActions({ draft, requestGateway, runtimeId: '', scope, storedSessionId: '' })
    )

    return { draft, scope, submit: result.current.submitText }
  }

  const binding = { runtimeId: RUNTIME_ID, storedSessionId: STORED_ID }

  it('shows only the display text in its own pending tile and never shows a hidden instruction', async () => {
    const first = draftTile()
    const second = draftTile()
    const visible = first.submit('machine context', { displayText: 'my words', attachments: [makeFileAttachment()] })
    const hidden = second.submit('setup', { displayKind: 'hidden' })

    expect(first.draft.$phase.get()).toEqual({ preview: 'my words\n' + makeFileAttachment().label })
    expect(second.draft.$phase.get()).toEqual({ preview: '' })
    expect(requestGateway).not.toHaveBeenCalled()
    expect($sessionStates.get()[RUNTIME_ID]?.messages).toEqual([])
    failPendingSessionTile(first.draft)
    closePendingSessionTile(second.draft.key)
    await expect(visible).resolves.toBe(false)
    await expect(hidden).resolves.toBe(false)
    expect(first.draft.$phase.get()).toBe('failed')
  })

  it('holds Enter through create, then stages once and sends once on that binding, with the journal identity', async () => {
    const { draft, submit } = draftTile()
    const assigned = vi.fn()

    requestGateway.mockImplementation(async (method: string, params: Record<string, unknown>) =>
      method === 'file.attach'
        ? { attached: true, ref_text: '@file:report.txt', uploaded: true }
        : { admission_id: params.submission_id, status: 'started' }
    )
    const pending = submit('read this', {
      attachments: [makeFileAttachment()],
      onComposerScopeAssigned: assigned,
      submission_id: 'held-first-send'
    })
    await expect(submit('read this')).resolves.toBe(false)
    expect(requestGateway).not.toHaveBeenCalled()
    act(() => {
      bindPendingSessionTile(draft, binding)
    })

    await expect(pending).resolves.toBe(true)
    expect(assigned).toHaveBeenCalledExactlyOnceWith(STORED_ID)
    expect(requestGateway.mock.calls.map(([method, params]) => [method, params.session_id])).toEqual([
      ['file.attach', RUNTIME_ID],
      ['prompt.submit', RUNTIME_ID]
    ])
    expect(requestGateway.mock.calls[1][1]).toMatchObject({
      submission_id: 'held-first-send',
      text: expect.stringContaining('read this')
    })
  })

  it.each(['close', 'failure'])(
    'does not send on %s before create, including after another chat opens',
    async outcome => {
      const { draft, submit } = draftTile()
      const pending = submit('never transfer this')
      if (outcome === 'close') {
        closePendingSessionTile(draft.key)
      } else {
        failPendingSessionTile(draft)
      }
      const other = draftTile()
      bindPendingSessionTile(other.draft, binding)
      await expect(pending).resolves.toBe(false)
      expect(requestGateway).not.toHaveBeenCalled()
    }
  )

  it('rejects a binding retired by reconnect before its first pending send', async () => {
    const { draft, submit } = draftTile()
    const assigned = vi.fn()
    const pending = submit('never cross runtimes', { onComposerScopeAssigned: assigned })
    bindPendingSessionTile(draft, binding)
    $sessionTiles.set($sessionTiles.get().map(tile => ({ ...tile, runtimeId: 'replacement' })))
    await expect(pending).resolves.toBe(false)
    expect(assigned).toHaveBeenCalledExactlyOnceWith(STORED_ID)
    expect(requestGateway).not.toHaveBeenCalled()
  })

  it('refuses a held prompt after the same runtime and tile are reassigned to another owner', async () => {
    const { draft, submit } = draftTile()
    const pending = submit('belongs to original owner')
    bindPendingSessionTile(draft, binding)
    $sessionTiles.set(
      $sessionTiles.get().map(tile => ({
        ...tile,
        ownerRoute: { connectionId: 'replacement', profile: 'default' }
      }))
    )
    await expect(pending).resolves.toBe(false)
    expect(requestGateway).not.toHaveBeenCalled()
  })

  it('accepts a submit whose composer middleware resolved just after create', async () => {
    const { draft, submit } = draftTile()
    requestGateway.mockImplementation(async (_method: string, params: Record<string, unknown>) => ({
      admission_id: params.submission_id,
      status: 'started'
    }))
    bindPendingSessionTile(draft, binding)
    await expect(submit('after middleware')).resolves.toBe(true)
    expect(requestGateway.mock.calls.map(([method, params]) => [method, params.session_id])).toEqual([
      ['prompt.submit', RUNTIME_ID]
    ])
  })

  it('preserves a thumbnail that resolves before tile submit staging', async () => {
    const scope = createScope()
    const original = makeAttachment()
    const attach = deferred<{ attached: boolean; path: string }>()

    requestGateway.mockImplementation(async (method: string, params: Record<string, unknown>) => {
      if (method === 'image.attach_bytes') {
        return attach.promise
      }

      if (method === 'prompt.submit') {
        throw new Error('submit failed after staging')
      }

      return method === 'prompt.submit' ? { admission_id: params.submission_id, status: 'started' } : {}
    })

    scope.attachments.add(original)

    const { result } = renderHook(() =>
      useSessionTileActions({ requestGateway, runtimeId: RUNTIME_ID, scope, storedSessionId: STORED_ID })
    )

    let submitted!: Promise<boolean>
    act(() => {
      submitted = result.current.submitText('describe this')
    })

    await waitFor(() => expect(requestGateway).toHaveBeenCalledWith('image.attach_bytes', expect.anything()))
    expect(scope.attachments.updateIfCurrent(original, { thumbnailUrl: THUMBNAIL })).toBe(true)

    attach.resolve({ attached: true, path: STAGED_PATH })

    await act(async () => {
      await expect(submitted).resolves.toBe(false)
    })

    expect(scope.attachments.$attachments.get()[0]).toMatchObject({
      attachedSessionId: RUNTIME_ID,
      occurrenceId: original.occurrenceId,
      path: STAGED_PATH,
      thumbnailUrl: THUMBNAIL
    })
  })

  it('rejects stale tile staging after remove and reattach of the same path', async () => {
    const scope = createScope()
    const original = makeAttachment()
    const replacement = makeAttachment()
    const attach = deferred<{ attached: boolean; path: string }>()

    requestGateway.mockImplementation(async (method: string, params: Record<string, unknown>) => {
      if (method === 'image.attach_bytes') {
        return attach.promise
      }

      if (method === 'prompt.submit') {
        throw new Error('submit failed after staging')
      }

      return method === 'prompt.submit' ? { admission_id: params.submission_id, status: 'started' } : {}
    })

    scope.attachments.add(original)

    const { result } = renderHook(() =>
      useSessionTileActions({ requestGateway, runtimeId: RUNTIME_ID, scope, storedSessionId: STORED_ID })
    )

    let submitted!: Promise<boolean>
    act(() => {
      submitted = result.current.submitText('describe this')
    })

    await waitFor(() => expect(requestGateway).toHaveBeenCalledWith('image.attach_bytes', expect.anything()))
    scope.attachments.remove(original.id)
    scope.attachments.add(replacement)

    attach.resolve({ attached: true, path: STAGED_PATH })

    await act(async () => {
      await expect(submitted).resolves.toBe(false)
    })

    expect(scope.attachments.$attachments.get()).toEqual([replacement])
  })

  it('preserves a same-path replacement added while a successful tile submit is in flight', async () => {
    const scope = createScope()
    const original = makeAttachment()
    const replacement = makeAttachment()
    const attach = deferred<{ attached: boolean; path: string }>()

    requestGateway.mockImplementation(async (method: string, params: Record<string, unknown>) => {
      if (method === 'image.attach_bytes') {
        return attach.promise
      }

      return method === 'prompt.submit' ? { admission_id: params.submission_id, status: 'started' } : {}
    })

    scope.attachments.add(original)

    const { result } = renderHook(() =>
      useSessionTileActions({ requestGateway, runtimeId: RUNTIME_ID, scope, storedSessionId: STORED_ID })
    )

    let submitted!: Promise<boolean>
    act(() => {
      submitted = result.current.submitText('describe this')
    })

    await waitFor(() => expect(requestGateway).toHaveBeenCalledWith('image.attach_bytes', expect.anything()))
    scope.attachments.remove(original.id)
    scope.attachments.add(replacement)
    attach.resolve({ attached: true, path: STAGED_PATH })

    await act(async () => {
      await expect(submitted).resolves.toBe(true)
    })

    expect(scope.attachments.$attachments.get()).toEqual([replacement])
  })

  it('preserves a newer same-id URL added while a successful tile submit is in flight', async () => {
    const scope = createScope()
    const original = makeUrlAttachment('old')
    const replacement = makeUrlAttachment('new')
    const submit = deferred<Record<string, never>>()

    requestGateway.mockImplementation(async (method: string, params: Record<string, unknown>) => {
      if (method === 'prompt.submit') {
        await submit.promise

        return { admission_id: params.submission_id, status: 'started' }
      }

      return method === 'prompt.submit' ? { admission_id: params.submission_id, status: 'started' } : {}
    })

    scope.attachments.add(original)

    const { result } = renderHook(() =>
      useSessionTileActions({ requestGateway, runtimeId: RUNTIME_ID, scope, storedSessionId: STORED_ID })
    )

    let submitted!: Promise<boolean>
    act(() => {
      submitted = result.current.submitText('read this')
    })

    await waitFor(() =>
      expect(requestGateway).toHaveBeenCalledWith('prompt.submit', expect.anything(), expect.anything())
    )
    scope.attachments.remove(original.id)
    scope.attachments.add(replacement)
    submit.resolve({})

    await act(async () => {
      await expect(submitted).resolves.toBe(true)
    })

    expect(scope.attachments.$attachments.get()).toEqual([replacement])
  })

  it('removes a successfully staged legacy file from the tile composer', async () => {
    const scope = createScope()
    const original = makeFileAttachment()

    requestGateway.mockImplementation(async (method: string, params: Record<string, unknown>) => {
      if (method === 'file.attach') {
        return {
          attached: true,
          ref_text: '@file:.hermes/desktop-attachments/report.txt',
          uploaded: true
        }
      }

      return method === 'prompt.submit' ? { admission_id: params.submission_id, status: 'started' } : {}
    })

    scope.attachments.add(original)

    const { result } = renderHook(() =>
      useSessionTileActions({ requestGateway, runtimeId: RUNTIME_ID, scope, storedSessionId: STORED_ID })
    )

    await act(async () => {
      await expect(result.current.submitText('read this')).resolves.toBe(true)
    })

    expect(scope.attachments.$attachments.get()).toEqual([])
  })
})
