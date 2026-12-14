import { cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'

import { PortalStatusGlyph } from './portal-status-glyph'

afterEach(cleanup)

it.each(['working', 'stalled', 'delegating', 'background'] as const)(
  'aligns %s to the document clock on start and resume without touching other animations',
  state => {
    const { container } = render(<PortalStatusGlyph state={state} />)
    const icon = container.querySelector('svg')!
    const animationName = 'portal-indicator-spin'
    const motion = { animationName, startTime: 1492, effect: { getTiming: () => ({ delay: -278 }) } }
    const other = { ...motion, animationName: 'fade' }
    Object.defineProperty(icon, 'getAnimations', { value: () => [other, motion] })

    const start = (name: string) => {
      // React selects the prefixed event in JSDOM when AnimationEvent is absent.
      const type = 'AnimationEvent' in window ? 'animationstart' : 'webkitAnimationStart'
      fireEvent(icon, Object.assign(new Event(type, { bubbles: true }), { animationName: name }))
    }

    start('fade')
    expect(motion.startTime).toBe(1492)
    start(animationName)
    expect(motion.startTime + motion.effect.getTiming().delay).toBe(0)
    motion.startTime = 23781
    start(animationName)
    expect(motion.startTime + motion.effect.getTiming().delay).toBe(0)
    expect(other.startTime).toBe(1492)
  }
)
