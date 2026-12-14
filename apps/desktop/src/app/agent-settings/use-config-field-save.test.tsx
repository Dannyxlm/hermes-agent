// @vitest-environment jsdom
import { QueryClientProvider } from '@tanstack/react-query'
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { afterEach, expect, it, vi } from 'vitest'

import type { HermesApiRequest } from '@/global'
import { getHermesConfigRecord, type HermesConfigRecord, peekConfigReadOrigin } from '@/hermes'
import { queryClient } from '@/lib/query-client'

import { hermesConfigKey } from '../hooks/use-config-record'

import { useConfigFieldSave } from './use-config-field-save'

const owner = { connectionId: 'workstation', profile: 'alpha' }
const original = { display: { personality: 'default', skin: 'old' }, memory: { memory_enabled: true } }

afterEach(() => {
  cleanup()
  queryClient.clear()
  vi.unstubAllGlobals()
})

function openSettings(api: (request: HermesApiRequest) => Promise<unknown>) {
  vi.stubGlobal('hermesDesktop', { api })

  return renderHook(useConfigFieldSave, {
    initialProps: owner,
    wrapper: ({ children }) => <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  })
}

it('saves only picked fields when another reader has refreshed the expanded settings', async () => {
  const refreshed = { ...original, display: { ...original.display, skin: 'new' } }
  const api = vi.fn().mockResolvedValueOnce(original).mockResolvedValueOnce(refreshed).mockResolvedValue({ ok: true })
  const { result: form } = openSettings(api)
  await waitFor(() => expect(form.current.get('display.skin')).toBe('old'))
  expect(await getHermesConfigRecord(owner)).toEqual(refreshed)

  await act(async () => {
    await form.current.saveFields([
      { key: 'display.personality', value: 'concise' },
      { key: 'memory.memory_enabled', value: false }
    ])
  })
  expect(api).toHaveBeenLastCalledWith(
    expect.objectContaining({
      ...owner,
      method: 'PUT',
      path: '/api/config',
      body: { config: { display: { personality: 'concise' }, memory: { memory_enabled: false } } }
    })
  )
  const cached = queryClient.getQueryData<HermesConfigRecord>(hermesConfigKey(owner))
  expect(peekConfigReadOrigin(cached)).toMatchObject(owner)
  expect(cached).toEqual({
    display: { personality: 'concise', skin: 'old' },
    memory: { memory_enabled: false }
  })
})

it('keeps the second switch and a refreshed sibling when the first switch fails late', async () => {
  const firstSave = Promise.withResolvers<unknown>()
  const started = Promise.withResolvers<void>()
  const api = vi.fn()
    .mockResolvedValueOnce(original)
    .mockImplementationOnce(() => {
      started.resolve()

      return firstSave.promise
    })
    .mockResolvedValue({ ok: true })
  const { result: form } = openSettings(api)
  await waitFor(() => expect(form.current.get('memory.memory_enabled')).toBe(true))

  await act(async () => {
    const failed = form.current.saveFields([{ key: 'memory.memory_enabled', value: false }])
    await started.promise
    await form.current.saveFields([{ key: 'memory.user_profile_enabled', value: false }])
    queryClient.setQueryData<HermesConfigRecord>(hermesConfigKey(owner), current => ({
      ...current,
      display: { skin: 'refreshed' }
    }))
    firstSave.reject(new Error('offline'))
    await expect(failed).rejects.toThrow('offline')
  })
  expect(queryClient.getQueryData(hermesConfigKey(owner))).toEqual({
    display: { skin: 'refreshed' },
    memory: { memory_enabled: true, user_profile_enabled: false }
  })
})

it('keeps a late rollback with the original gateway when another gateway has the same profile name', async () => {
  const nextOwner = { ...owner, connectionId: 'other' }
  const otherRecord = { display: { personality: 'friendly', skin: 'new' } }
  const failed = Promise.withResolvers<unknown>()
  const api = vi.fn(async (request: HermesApiRequest) => {
    if (request.method === 'PUT') {
      return failed.promise
    }

    return request.connectionId === owner.connectionId ? original : otherRecord
  })
  const { result, rerender } = openSettings(api)
  await waitFor(() => expect(result.current.get('display.skin')).toBe('old'))
  const save = result.current.saveFields([{ key: 'display.personality', value: 'friendly' }])
  await waitFor(() => expect(result.current.get('display.personality')).toBe('friendly'))
  rerender(nextOwner)
  await waitFor(() => expect(result.current.get('display.skin')).toBe('new'))

  await act(async () => {
    failed.reject(new Error('offline'))
    await expect(save).rejects.toThrow('offline')
  })
  const restored = queryClient.getQueryData<HermesConfigRecord>(hermesConfigKey(owner))
  expect(peekConfigReadOrigin(restored)).toMatchObject(owner)
  expect(restored).toEqual(original)
  expect(queryClient.getQueryData(hermesConfigKey(nextOwner))).toEqual(otherRecord)
  expect(api).toHaveBeenCalledWith(expect.objectContaining({ ...owner, method: 'PUT' }))
})
