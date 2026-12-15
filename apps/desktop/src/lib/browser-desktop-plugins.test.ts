import { describe, expect, it, vi } from 'vitest'

import { createBrowserDesktopPluginsBridge } from './browser-desktop-plugins'

describe('createBrowserDesktopPluginsBridge', () => {
  it('caches /api/desktop-plugins/root across calls instead of re-fetching on every poll', async () => {
    const api = vi.fn(async () => ({ root: '/srv/.hermes/desktop-plugins' }))
    const bridge = createBrowserDesktopPluginsBridge({
      api: api as never,
      files: { readDir: vi.fn(), readFileText: vi.fn() } as never
    })

    const [a, b, c] = await Promise.all([
      bridge.desktopPluginsRoot!(),
      bridge.desktopPluginsRoot!(),
      bridge.desktopPluginsRoot!()
    ])
    const d = await bridge.desktopPluginsRoot!()

    expect([a, b, c, d]).toEqual([
      '/srv/.hermes/desktop-plugins',
      '/srv/.hermes/desktop-plugins',
      '/srv/.hermes/desktop-plugins',
      '/srv/.hermes/desktop-plugins'
    ])
    expect(api).toHaveBeenCalledTimes(1)
  })
})
