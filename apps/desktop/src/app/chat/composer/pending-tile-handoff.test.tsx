// @vitest-environment jsdom
import { AssistantRuntimeProvider, type ThreadMessageLike, useExternalStoreRuntime } from '@assistant-ui/react'
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { getSessionMessages } from '@/api/sessions'
import { registry } from '@/contrib/registry'
import { I18nProvider } from '@/i18n'
import { noteListedSubmissions } from '@/store/admitted-submissions'
import {
  clearSessionDraft,
  createComposerAttachmentScope,
  stashSessionDraft,
  takeSessionDraft
} from '@/store/composer'
import { draftStorageKey } from '@/store/composer-draft-owner'
import { readDraftRetry } from '@/store/composer-draft-retry'
import { interruptedSendScopes } from '@/store/composer-outbox'
import { $sessionTiles } from '@/store/session-states'
import { deferred } from '@/test/deferred'
import { pageStorageKeys } from '@/test/page-storage'

import { awaitPendingSessionTile, bindPendingSessionTile, failPendingSessionTile, openPendingSessionTile } from '../pending-session-tile'

import { COMPOSER_AREAS } from './contrib'
import { RICH_INPUT_SLOT } from './rich-editor'
import { type ComposerScope, ComposerScopeProvider, MAIN_COMPOSER_SCOPE } from './scope'
import type { ChatBarProps, ChatBarState } from './types'

import { ChatBar } from './index'

vi.mock('@/api/sessions', async importOriginal => ({
  ...await importOriginal<object>(),
  getSessionMessages: vi.fn()
}))

const state: ChatBarState = {
  model: { canSwitch: false, model: '', provider: '' },
  tools: { enabled: false, label: '' },
  voice: { enabled: false, active: false }
}

const owner = { profile: 'work', connectionId: 'first' }
const binding = { runtimeId: 'rt-ready', storedSessionId: 'stored-ready' }
const saved = draftStorageKey(binding.storedSessionId, owner)
const replacement = draftStorageKey(binding.storedSessionId, { ...owner, connectionId: 'replacement' })

const journal = () => pageStorageKeys()
  .filter(key => key.startsWith('hermes:composer-outbox:v1:'))
  .map(key => JSON.parse(localStorage.getItem(key)!))

type PasteHandlers = Pick<ChatBarProps, 'onAttachImageBlob' | 'onAttachPastedText'>

function Harness({ scope, storedId, submit, ...paste }: PasteHandlers & {
  scope: ComposerScope
  storedId?: string
  submit: ChatBarProps['onSubmit']
}) {
  const runtime = useExternalStoreRuntime({
    convertMessage: (message: ThreadMessageLike) => message,
    isRunning: false,
    messages: [] as ThreadMessageLike[],
    onNew: async () => {}
  })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <MemoryRouter>
        <I18nProvider configClient={null} initialLocale="en">
          <ComposerScopeProvider value={scope}>
            <ChatBar
              {...paste}
              busy={false}
              disabled={false}
              freshDraftKey={scope.draftKey}
              gateway={null}
              onCancel={vi.fn()}
              onSubmit={submit}
              queueSessionKey={storedId}
              sessionId={storedId ? binding.runtimeId : null}
              state={state}
            />
          </ComposerScopeProvider>
        </I18nProvider>
      </MemoryRouter>
    </AssistantRuntimeProvider>
  )
}

let remove: (() => void) | undefined

afterEach(() => {
  cleanup()
  remove?.()
  remove = undefined
  $sessionTiles.set([])
  clearSessionDraft(binding.storedSessionId)
  clearSessionDraft(saved)
  clearSessionDraft(replacement)
  clearSessionDraft(draftStorageKey('different', owner))
  vi.mocked(getSessionMessages).mockReset()
  localStorage.clear()
})

function pending(text: string, paste: PasteHandlers = {}) {
  const draft = openPendingSessionTile(
    { cwd: '/test', dir: 'center', generic: true, profile: 'work', scope: { workspaceMode: 'sessions', ownerRoute: owner } },
    vi.fn()
  )
  const attachments = createComposerAttachmentScope()
  const initial: ComposerScope = {
    ...MAIN_COMPOSER_SCOPE, ...owner, attachments, draftKey: draft.key, $draftBinding: draft.$binding, draftCreation: draft,
    target: `tile:${draft.key}`
  }
  const submit = vi.fn<ChatBarProps['onSubmit']>(async () => true)
  stashSessionDraft(draft.key, text, [])
  const mounted = render(<Harness {...paste} scope={initial} submit={submit} />)
  const editor = mounted.container.querySelector<HTMLElement>(`[data-slot="${RICH_INPUT_SLOT}"]`)!
  editor.tabIndex = 0
  editor.focus()

  function show(storedId: string, connectionId = owner.connectionId) {
    const scope: ComposerScope = { ...MAIN_COMPOSER_SCOPE, ...owner, connectionId, attachments, target: `tile:${storedId}` }
    mounted.rerender(<Harness {...paste} scope={scope} storedId={storedId} submit={submit} />)
  }

  function bind() {
    act(() => { bindPendingSessionTile(draft, binding) })
    show(binding.storedSessionId)
  }

  return { attachments, bind, draft, editor, show, submit }
}

function type(editor: HTMLElement, text: string) {
  fireEvent(editor, new InputEvent('beforeinput', { bubbles: true, inputType: 'insertText' }))
  editor.textContent = text
  fireEvent.input(editor, { inputType: 'insertText' })
}

it('moves the held send before middleware returns and restores the original identity and chips on cancellation', async () => {
  const gate = deferred<null>()
  remove = registry.register({ id: 'hold', area: COMPOSER_AREAS.middleware, data: { handler: () => gate.promise } })
  const { attachments, bind, draft, editor, submit } = pending('keep my text')
  const file = { kind: 'file' as const, id: 'file:1', occurrenceId: 'chip:1', label: 'note.txt', path: '/test/note.txt' }
  act(() => { attachments.add(file) })
  fireEvent.keyDown(editor, { key: 'Enter' })
  expect(journal()).toMatchObject([{ scope: draft.key, retry: { text: 'keep my text' } }])
  const id = journal()[0].retry.id
  bind()
  expect.soft(journal()).toMatchObject([{ scope: saved, retry: { id } }])
  await act(async () => gate.resolve(null))
  expect(submit).not.toHaveBeenCalled()
  expect(editor.textContent).toBe('keep my text')
  expect(attachments.$attachments.get()).toMatchObject([file])
  expect(readDraftRetry(saved)?.id).toBe(id)
  expect(takeSessionDraft(draft.key).text).toBe('')
  expect(journal()).toHaveLength(0)
  remove()
  remove = undefined
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  expect(submit).toHaveBeenCalledExactlyOnceWith('keep my text', expect.objectContaining({
    submission_id: id, composerScope: binding.storedSessionId, attachments: [expect.objectContaining(file)]
  }))
})

it('preserves native selection and undo at the exact tile binding, clearing history on navigation', async () => {
  const { bind, editor, show } = pending('before')
  type(editor, 'after typing')
  const node = editor.firstChild!
  window.getSelection()?.setBaseAndExtent(node, 1, node, 5)
  bind()
  expect.soft(editor.firstChild).toBe(node)
  expect.soft(window.getSelection()?.toString()).toBe('fter')
  fireEvent.keyDown(editor, { key: 'z', metaKey: true })
  expect(editor.textContent).toBe('before')
  fireEvent.keyDown(editor, { key: 'z', metaKey: true, shiftKey: true })
  expect(editor.textContent).toBe('after typing')
  stashSessionDraft(draftStorageKey('different', owner), 'next chat', [])
  show('different')
  fireEvent.keyDown(editor, { key: 'z', metaKey: true })
  expect(editor.textContent).toBe('next chat')
  await act(async () => {})
})

it('keeps in-progress IME input intact at assignment, but clears its undo point on send', async () => {
  const { bind, editor, submit } = pending('before')
  fireEvent.compositionStart(editor)
  editor.textContent = '入力'
  fireEvent.input(editor, { inputType: 'insertCompositionText', isComposing: true })
  bind()
  await act(async () => { fireEvent.submit(editor.closest('form')!) })
  expect(submit).not.toHaveBeenCalled()
  fireEvent.compositionEnd(editor, { data: '入力' })
  fireEvent.keyDown(editor, { key: 'z', metaKey: true })
  expect(editor.textContent).toBe('before')
  fireEvent.keyDown(editor, { key: 'z', metaKey: true, shiftKey: true })
  expect(editor.textContent).toBe('入力')
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  expect(submit).toHaveBeenCalledExactlyOnceWith('入力', expect.objectContaining({ composerScope: binding.storedSessionId }))
  fireEvent.keyDown(editor, { key: 'z', metaKey: true })
  expect(editor.textContent).toBe('')
})

it('keeps a late cancellation out of a replacement owner with the same stored ID', async () => {
  const gate = deferred<null>()
  remove = registry.register({ id: 'hold', area: COMPOSER_AREAS.middleware, data: { handler: () => gate.promise } })
  const { bind, draft, editor, show, submit } = pending('original owner only')
  fireEvent.keyDown(editor, { key: 'Enter' })
  bind()
  show(binding.storedSessionId, 'replacement')
  await act(async () => gate.resolve(null))
  expect(submit).not.toHaveBeenCalled()
  expect(editor.textContent).toBe('')
  expect(takeSessionDraft(binding.storedSessionId).text).toBe('')
  expect(takeSessionDraft(draft.key).text).toBe('')
  expect(takeSessionDraft(saved).text).toBe('original owner only')
  const original = readDraftRetry(saved)?.id
  expect(original).toBeTruthy()
  expect(readDraftRetry(replacement)).toBeUndefined()
  show(binding.storedSessionId)
  expect(editor.textContent).toBe('original owner only')
  remove()
  remove = undefined
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  expect(submit).toHaveBeenCalledExactlyOnceWith('original owner only', expect.objectContaining({
    composerScope: binding.storedSessionId, submission_id: original
  }))
})

function reopen(connectionId: string) {
  const scope: ComposerScope = {
    ...MAIN_COMPOSER_SCOPE, ...owner, connectionId, target: `tile:${binding.storedSessionId}`,
    attachments: createComposerAttachmentScope()
  }
  const submit = vi.fn<ChatBarProps['onSubmit']>(async () => true)
  const mounted = render(<Harness scope={scope} storedId={binding.storedSessionId} submit={submit} />)
  const editor = mounted.container.querySelector<HTMLElement>(`[data-slot="${RICH_INPUT_SLOT}"]`)!
  editor.tabIndex = 0
  editor.focus()

  return { editor, submit, attachments: scope.attachments }
}

it('keeps two same-id chats and their attachments separate across full editor remounts', async () => {
  const { attachments, bind, draft } = pending('first host only')
  const file = { kind: 'file' as const, id: 'file:1', occurrenceId: 'chip:1', label: 'note.txt', path: '/test/note.txt' }
  act(() => { attachments.add(file) })
  bind()
  cleanup()
  const other = reopen('replacement')
  expect(takeSessionDraft(draft.key).text).toBe('')
  expect(other.editor.textContent).toBe('')
  expect(other.attachments.$attachments.get()).toEqual([])
  type(other.editor, 'second host only')
  cleanup()
  const first = reopen('first')
  expect(first.editor.textContent).toBe('first host only')
  expect(first.attachments.$attachments.get()).toMatchObject([file])
  cleanup()
  expect(reopen('replacement').editor.textContent).toBe('second host only')
  await act(async () => {})
})

it.each(['bind', 'replace'])('checks the original paste owner across a late save and %s', async change => {
  const gate = deferred<boolean>()
  let current: (() => boolean) | undefined
  const onAttachImageBlob = vi.fn((_blob: Blob, isCurrent?: () => boolean) => {
    current = isCurrent

    return gate.promise
  })
  const onAttachPastedText = vi.fn(() => gate.promise)
  const { editor, bind, show } = pending('', { onAttachImageBlob, onAttachPastedText })
  if (change === 'replace') {
    bind()
  }
  Object.defineProperty(editor, 'isContentEditable', { configurable: true, value: true })
  const text = 'p'.repeat(3200)
  const files = ['a.png', 'b.png'].map(name => new File(['png'], name, { type: 'image/png' }))
  fireEvent.paste(editor, { clipboardData: {
    getData: () => text,
    items: files.map(file => ({ kind: 'file', type: file.type, getAsFile: () => file })),
    files: { length: files.length, item: (i: number) => files[i] }
  } })
  expect(onAttachImageBlob).toHaveBeenCalledOnce()
  expect(onAttachPastedText).toHaveBeenCalledOnce()
  expect(current?.()).toBe(true)
  if (change === 'replace') {
    show(binding.storedSessionId, 'replacement')
  } else {
    bind()
  }
  await act(async () => gate.resolve(false))
  expect(current?.()).toBe(change === 'bind')
  expect(onAttachImageBlob).toHaveBeenCalledTimes(change === 'bind' ? 2 : 1)
  expect(editor.textContent).toBe(change === 'bind' ? text : '')
})

it('keeps a deferred first send and the next draft on their owner until a matching reopen', async () => {
  const gate = deferred<null>()
  remove = registry.register({ id: 'hold', area: COMPOSER_AREAS.middleware, data: { handler: () => gate.promise } })
  const { bind, editor } = pending('my first message')
  fireEvent.keyDown(editor, { key: 'Enter' })
  const originalId = journal()[0].retry.id
  bind()
  type(editor, 'my next message')
  await act(async () => gate.resolve(null))
  remove()
  remove = undefined
  expect(interruptedSendScopes()).toEqual([saved])
  cleanup()
  noteListedSubmissions(replacement, [originalId])
  const foreign = reopen('replacement')
  await act(async () => {})
  expect(foreign.editor.textContent).toBe('')
  expect(getSessionMessages).not.toHaveBeenCalled()
  type(foreign.editor, 'my first message')
  await act(async () => { fireEvent.keyDown(foreign.editor, { key: 'Enter' }) })
  expect(foreign.submit).toHaveBeenCalledOnce()
  expect(foreign.submit.mock.calls[0][1]?.submission_id).not.toBe(originalId)
  expect(interruptedSendScopes()).toEqual([saved])
  expect(takeSessionDraft(saved).text).toBe('my next message')
  cleanup()
  const next = reopen('first')
  expect(next.editor.textContent).toBe('my next message')
  expect(getSessionMessages).not.toHaveBeenCalled()
  type(next.editor, '')
  cleanup()
  noteListedSubmissions(saved, [])
  vi.mocked(getSessionMessages).mockResolvedValue({ messages: [], session_id: binding.storedSessionId })
  const retry = reopen('first')
  await act(async () => {})
  expect(getSessionMessages).toHaveBeenCalledExactlyOnceWith(binding.storedSessionId, owner, expect.any(Object), { passive: true })
  expect(retry.editor.textContent).toBe('my first message')
  expect(readDraftRetry(saved)?.id).toBe(originalId)
  expect(interruptedSendScopes()).toEqual([])
  await act(async () => { fireEvent.keyDown(retry.editor, { key: 'Enter' }) })
  expect(retry.submit).toHaveBeenCalledExactlyOnceWith('my first message', expect.objectContaining({
    composerScope: binding.storedSessionId, submission_id: originalId
  }))
})

it('preserves the deferred send when creation fails before binding and the next draft occupies the editor', async () => {
  const { bind, draft, editor, submit } = pending('first message')
  submit.mockImplementationOnce(async text => Boolean(await awaitPendingSessionTile(draft, text)))
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  const first = journal()[0]
  type(editor, 'next draft')
  await act(async () => { failPendingSessionTile(draft) })
  expect(editor.textContent).toBe('next draft')
  expect(interruptedSendScopes()).toEqual([draft.key])

  act(() => draft.retry())
  bind()
  expect(editor.textContent).toBe('next draft')
  expect(submit).toHaveBeenCalledOnce()
  expect(journal()).toEqual([{ ...first, scope: saved }])

  // After clearing the newer draft, only the original owner can recover the
  // earlier intent. Recovery never submits a message by itself.
  type(editor, '')
  cleanup()
  noteListedSubmissions(saved, [])
  vi.mocked(getSessionMessages).mockResolvedValue({ messages: [], session_id: binding.storedSessionId })
  const retry = reopen('first')
  await act(async () => {})
  expect(retry.editor.textContent).toBe('first message')
  expect(readDraftRetry(saved)?.id).toBe(first.retry.id)
  expect(retry.submit).not.toHaveBeenCalled()
})

it.each(['failed', 'rebound'])('requires another Enter after create fails during mention lookup (%s)', async timing => {
  const gate = deferred<void>()
  remove = registry.register({
    id: 'held-mention',
    area: COMPOSER_AREAS.middleware,
    data: {
      handler: async (next: { text: string }) => {
        await gate.promise

        return next
      }
    }
  })
  const { attachments, bind, draft, editor, submit } = pending('@work first')
  const file = { kind: 'file' as const, id: 'file:1', occurrenceId: 'chip:1', label: 'note.txt', path: '/test/note.txt' }
  act(() => { attachments.add(file) })
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  const id = journal()[0].retry.id
  act(() => { failPendingSessionTile(draft) })
  if (timing === 'rebound') {
    act(() => draft.retry())
    bind()
  }
  await act(async () => gate.resolve())
  expect(submit).not.toHaveBeenCalled()
  expect(editor.textContent).toBe('@work first')
  expect(attachments.$attachments.get()).toMatchObject([file])
  expect(readDraftRetry(timing === 'rebound' ? saved : draft.key)?.id).toBe(id)
  expect(journal()).toHaveLength(0)

  if (timing === 'failed') {
    submit.mockImplementationOnce(async text => Boolean(await awaitPendingSessionTile(draft, text)))
  }
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  if (timing === 'failed') {
    expect(draft.$phase.get()).toEqual({ preview: '@work first' })
    bind()
    await act(async () => {})
  }
  expect(submit).toHaveBeenCalledExactlyOnceWith('@work first', expect.objectContaining({
    submission_id: id, attachments: [expect.objectContaining(file)]
  }))
})

it.each(['before', 'after'])('keeps Enter from overtaking a held mention %s binding', async timing => {
  const gate = deferred<void>()
  remove = registry.register({
    id: 'held-mention',
    area: COMPOSER_AREAS.middleware,
    data: {
      handler: async (next: { text: string }) => {
        if (next.text.startsWith('@')) {
          await gate.promise
        }

        return next
      }
    }
  })
  const { bind, draft, editor, submit } = pending('@work first')
  const accepted: string[] = []
  submit.mockImplementation(async text => {
    if (!(await awaitPendingSessionTile(draft, text))) {
      return false
    }

    accepted.push(text)
    return true
  })

  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  expect(submit).not.toHaveBeenCalled()
  if (timing === 'after') {
    bind()
  }

  type(editor, 'second')
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  const beforeRelease = draft.$phase.get()
  await act(async () => gate.resolve())
  if (timing === 'before') {
    bind()
  }
  await act(async () => {})

  expect.soft(beforeRelease).not.toEqual({ preview: 'second' })
  expect(accepted).toEqual(['@work first'])
  expect(editor.textContent).toBe('second')

  // Once the first send settles, the next Enter can submit the untouched draft.
  submit.mockResolvedValueOnce(true)
  await act(async () => { fireEvent.keyDown(editor, { key: 'Enter' }) })
  expect(submit.mock.calls.map(call => call[0])).toEqual(['@work first', 'second'])
  expect(editor.textContent).toBe('')
})
