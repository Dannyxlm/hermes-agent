import { cleanup, renderHook } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import { $queuedPromptsBySession, enqueueQueuedPrompt, updateQueuedPromptText } from '@/store/composer-queue'
import { $activeGatewayProfile } from '@/store/profile'

import { useMiddlewareSubmit } from './use-middleware-submit'

const options = { fromQueue: true, storedSessionId: 'chat', submission_id: 'shared' }
const enqueue = (text: string) => enqueueQueuedPrompt('chat', { id: 'shared', text, attachments: [] })

afterEach(() => {
  cleanup()
  $activeGatewayProfile.set('default')
  $queuedPromptsBySession.set({})
  localStorage.clear()
})

it('selects the current profile’s local send when a foreign row has the same id', async () => {
  enqueue('foreign')
  $activeGatewayProfile.set('second')
  enqueue('local')
  const submit = vi.fn(async () => true)
  const { result } = renderHook(() => useMiddlewareSubmit(submit))

  await expect(result.current.onSubmit('local', options)).resolves.toBe(true)
  expect(submit).toHaveBeenCalledExactlyOnceWith('local', expect.objectContaining(options))
})

it('rejects a queued send if only another profile owns its id', async () => {
  enqueue('foreign')
  $activeGatewayProfile.set('second')
  const submit = vi.fn(async () => true)
  const { result } = renderHook(() => useMiddlewareSubmit(submit))

  await expect(result.current.onSubmit('foreign', options)).resolves.toBe(false)
  expect(submit).not.toHaveBeenCalled()
})

it('refuses a direct canonical queue admission if the owner changes during middleware', async () => {
  const submit = vi.fn(async () => true)
  const { result } = renderHook(() => useMiddlewareSubmit(submit))

  const sending = result.current.onSubmit('first', { fromQueue: true, storedSessionId: 'chat' })
  $activeGatewayProfile.set('second')
  await expect(sending).resolves.toBe(false)
  expect(submit).not.toHaveBeenCalled()
})

it('does not submit the previous revision of a local row edited during middleware', async () => {
  enqueue('first')
  const submit = vi.fn(async () => true)
  const { result } = renderHook(() => useMiddlewareSubmit(submit))

  const sending = result.current.onSubmit('first', options)
  expect(updateQueuedPromptText('chat', 'shared', 'edited')).toBe(true)
  await expect(sending).resolves.toBe(false)
  expect(submit).not.toHaveBeenCalled()
})
