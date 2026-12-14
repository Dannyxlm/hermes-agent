import { act, render } from '@testing-library/react'
import { expect, it, vi } from 'vitest'

import { useTitleRevealMask } from './portal-row-indicator'

function Title({ id, text }: { id: string; text: string }) {
  const { onTransitionStart, titleRef, titleStyle } = useTitleRevealMask()

  return (
    <span key={id} onClick={() => onTransitionStart(10)} ref={titleRef} style={titleStyle}>
      {text}
    </span>
  )
}

it('uses the most recent resize for the reveal without measuring unrelated commits and follows a replaced title', () => {
  const observed = new Set<Element>()
  let resize!: ResizeObserverCallback

  vi.stubGlobal('ResizeObserver', class {
    constructor(deliver: ResizeObserverCallback) {
      resize = deliver
    }

    observe(target: Element) {
      observed.add(target)
    }

    unobserve(target: Element) {
      observed.delete(target)
    }
  })

  const width = vi.spyOn(Element.prototype, 'clientWidth', 'get').mockReturnValue(205)
  vi.spyOn(Element.prototype, 'scrollWidth', 'get').mockReturnValue(300)
  const view = render(<Title id="a" text="Before" />)

  try {
    const first = view.getByText('Before')
    expect(observed.has(first)).toBe(true)
    const deliver = (target: Element, value: number) =>
      resize([{ target, contentRect: { width: value } } as ResizeObserverEntry], {} as ResizeObserver)

    deliver(first, 132.6)
    width.mockClear()
    view.rerender(<Title id="a" text="After" />)
    expect(width).not.toHaveBeenCalled()

    view.rerender(<Title id="b" text="Second" />)
    const second = view.getByText('Second')
    expect([...observed]).toEqual([second])
    deliver(second, 143.6)
    deliver(first, 190)
    act(() => second.click())
    expect(second.style.getPropertyValue('--rv-from')).toBe('176px')
    expect(second.style.getPropertyValue('--rv-to')).toBe('205px')
  } finally {
    view.unmount()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
  }

  expect(observed.size).toBe(0)
})
