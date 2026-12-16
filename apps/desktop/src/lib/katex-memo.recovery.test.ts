import { describe, expect, it, vi } from 'vitest'

import { ensureKatexLoaded, isKatexLoaded } from './katex-memo'

describe('katex lazy loader chunk-failure recovery', () => {
  it('resets the cached promise on transient chunk load failure and succeeds on retry', async () => {
    const failingLoader = vi.fn().mockRejectedValueOnce(new Error('ChunkLoadError: katex chunk missing'))

    await expect(ensureKatexLoaded(failingLoader)).rejects.toThrow('ChunkLoadError')
    expect(isKatexLoaded()).toBe(false)

    // Subsequent call retries with a fresh import and succeeds
    const loaded = await ensureKatexLoaded()
    expect(typeof loaded.renderToString).toBe('function')
    expect(isKatexLoaded()).toBe(true)
  })
})
