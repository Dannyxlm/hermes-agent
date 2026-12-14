// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'

import { getApiRequestConnection, setApiRequestConnection } from './client'
import { createProfile, exportProfileArchive, PROFILE_CREATE_TIMEOUT_MS } from './profiles'

describe('profile request budgets and ownership', () => {
  const originalDesktop = window.hermesDesktop

  afterEach(() => {
    window.hermesDesktop = originalDesktop
  })

  it('pins local and legacy saves across a switch and waits for a bounded archive build', async () => {
    const api = vi.fn(async () => ({ ok: true, archive: '/tmp/demo.tar.gz' }))
    const previous = getApiRequestConnection()
    window.hermesDesktop = { api } as unknown as Window['hermesDesktop']

    try {
      setApiRequestConnection('new-owner')
      await exportProfileArchive('demo', { connectionId: 'local' })
      await exportProfileArchive('demo', { connectionId: null })
      expect(api).toHaveBeenNthCalledWith(1, expect.objectContaining({
        path: '/api/profiles/demo/export', connectionId: 'local', profile: 'demo',
        method: 'POST', timeoutMs: 3_660_000
      }))
      expect(api).toHaveBeenNthCalledWith(2, expect.not.objectContaining({ connectionId: 'new-owner' }))
    } finally {
      setApiRequestConnection(previous)
    }
  })

  it('passes a timeout exceeding default-plugins preflight (120s) + skill seeding (60s)', async () => {
    const api = vi.fn(async () => ({ name: 'work', ok: true, path: '/tmp/work' }))
    window.hermesDesktop = { api } as unknown as Window['hermesDesktop']

    await createProfile({ name: 'work' })

    expect(PROFILE_CREATE_TIMEOUT_MS).toBeGreaterThanOrEqual(180_000)
    expect(api).toHaveBeenCalledWith(
      expect.objectContaining({
        path: '/api/profiles',
        method: 'POST',
        body: { name: 'work' },
        timeoutMs: PROFILE_CREATE_TIMEOUT_MS
      })
    )
  })
})
