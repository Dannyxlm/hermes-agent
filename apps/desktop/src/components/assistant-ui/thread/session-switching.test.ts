// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  holdLoadingSwitch,
  holdSessionSwitching,
  SESSION_SWITCHING_ATTRIBUTE,
  SESSION_SWITCHING_SAFETY_MS
} from './session-switching'

function surfaceWithChild() {
  const surface = document.createElement('div')
  surface.setAttribute('data-chat-surface', '')
  const child = document.createElement('div')
  surface.append(child)

  return { surface, child }
}

describe('holdSessionSwitching', () => {
  beforeEach(() => {
    vi.useFakeTimers()
  })

  afterEach(() => {
    vi.useRealTimers()
  })

  it('masks a pending load after the focus work and before the next frame', async () => {
    const { surface, child } = surfaceWithChild()
    const release = holdLoadingSwitch(child)

    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(false)
    await Promise.resolve()
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(true)
    const settled = holdSessionSwitching(child)
    release()
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(true)
    settled()
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(false)
  })

  it('never masks a replacement when a load finished or unmounted in the same commit', async () => {
    const { surface, child } = surfaceWithChild()
    const release = holdLoadingSwitch(child)
    release()
    await Promise.resolve()
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(false)
    expect(vi.getTimerCount()).toBe(0)
  })

  it('reveals the transcript via the safety timer when a holder never releases', () => {
    const { surface, child } = surfaceWithChild()

    holdSessionSwitching(child)
    expect(surface.getAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe('true')

    vi.advanceTimersByTime(SESSION_SWITCHING_SAFETY_MS)

    // No release ran: the CSS mask must not be able to strand the transcript.
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(false)
  })

  it('does not let an earlier holder’s safety timer clear a later phase still holding', () => {
    const { surface, child } = surfaceWithChild()

    holdSessionSwitching(child)
    vi.advanceTimersByTime(300)
    holdSessionSwitching(child)

    // The first holder's timer fires at 500 ms, while the second (acquired at
    // 300 ms) is still within its own window.
    vi.advanceTimersByTime(200)
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(true)

    // Only the later holder's own timer ends the mask.
    vi.advanceTimersByTime(300)
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(false)
  })

  it('keeps the marker until the last hold releases, then clears it immediately', () => {
    const { surface, child } = surfaceWithChild()

    const releaseFirst = holdSessionSwitching(child)
    const releaseSecond = holdSessionSwitching(child)

    releaseFirst()
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(true)

    releaseSecond()
    expect(surface.hasAttribute(SESSION_SWITCHING_ATTRIBUTE)).toBe(false)
  })
})
