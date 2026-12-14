import { type CSSProperties, useCallback, useEffect, useLayoutEffect, useRef, useState } from 'react'

import { observeElementResize } from '@/hooks/use-resize-observer'
import type { Translations } from '@/i18n'
import type { InterfaceMode } from '@/store/interface-mode'
import type { SessionDotState } from '@/store/session-dot-state'

import type { TypeLabelSegment } from './portal-type-label'

type RowCopy = Translations['sidebar']['row']

const TITLE_REVEAL_DURATION_MS = 650

function reducedMotionActive(): boolean {
  if (typeof document !== 'undefined' && document.documentElement.hasAttribute('data-renderer-animations-paused')) {
    return true
  }

  if (typeof window !== 'undefined' && typeof window.matchMedia === 'function') {
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
  }

  return false
}

/** What a running row (working, stalled, delegating, background) says about itself, in the copy its
 *  status label shows and its accessible name repeats; null for the states that show something else. */
export function rowRunningStatusText(
  state: SessionDotState,
  activeSubagents: number,
  mode: InterfaceMode,
  r: RowCopy
): null | string {
  if (state === 'working' || state === 'stalled') {
    return r.statusWorking
  }

  if (state === 'delegating' && activeSubagents > 0) {
    return mode === 'simple' ? r.statusDelegatingSimple(activeSubagents) : r.statusDelegatingAdvanced(activeSubagents)
  }

  if (state === 'delegating' || state === 'background') {
    return mode === 'simple' ? r.statusBackgroundSimple : r.statusBackgroundAdvanced
  }

  return null
}

/** Build the right-hand label segments for a Portal sidebar chat row (HADESK-284 § 1 & § 5). */
export function buildRowStatusSegments(
  state: SessionDotState,
  activeSubagents: number,
  mode: InterfaceMode,
  ageText: string,
  r: RowCopy
): TypeLabelSegment[] {
  const running = rowRunningStatusText(state, activeSubagents, mode, r)

  if (running !== null) {
    return [{ text: running, tone: 'brand' }]
  }

  if (state === 'needs-input') {
    return [{ text: mode === 'simple' ? r.statusNeedsYou : r.statusNeedsInput, tone: 'attention' }]
  }

  return [{ text: ageText, tone: 'muted' }]
}

interface RevealState {
  delayMs: number
  fromPx: number
  toPx: number
}

interface PendingReveal {
  delayMs: number
  prevWidth: number
  seq: number
}

/** Smoothly reveals newly uncovered title text with a 32px soft mask edge over 650ms
 *  when the trailing status label shrinks (HADESK-284 § 2). */
export function useTitleRevealMask() {
  const titleRef = useRef<HTMLSpanElement | null>(null)
  // A status change needs the width before the label shrank. ResizeObserver delivers
  // after layout, so the child's transition reads the preceding width, even on resize.
  const committedWidthRef = useRef(0)
  const attachTitle = useCallback((title: HTMLSpanElement | null) => {
    titleRef.current = title

    if (!title) {
      return
    }

    const stop = observeElementResize(title, ([entry]) => {
      if (entry?.target === titleRef.current) {
        committedWidthRef.current = Math.round(entry.contentRect.width)
      }
    })

    return () => {
      stop?.()
      titleRef.current = null
    }
  }, [])
  const [pending, setPending] = useState<PendingReveal | null>(null)
  const [reveal, setReveal] = useState<RevealState | null>(null)

  const onTransitionStart = useCallback((revealAtMs: number) => {
    const prevWidth = committedWidthRef.current

    if (prevWidth > 0 && !reducedMotionActive()) {
      setPending(cur => ({ delayMs: revealAtMs, prevWidth, seq: (cur?.seq ?? 0) + 1 }))
    }
  }, [])

  useLayoutEffect(() => {
    if (!pending) {
      return
    }

    const el = titleRef.current

    if (!el) {
      return
    }

    const nextWidth = el.clientWidth

    if (nextWidth > pending.prevWidth + 4 && el.scrollWidth > pending.prevWidth) {
      setReveal({ delayMs: pending.delayMs, fromPx: pending.prevWidth + 32, toPx: nextWidth })
    }
  }, [pending])

  // Only older environments need to measure the title on every commit.
  useLayoutEffect(() => {
    if (typeof ResizeObserver === 'undefined') {
      committedWidthRef.current = titleRef.current?.clientWidth ?? 0
    }
  })

  useEffect(() => {
    if (!reveal) {
      return
    }

    const timer = window.setTimeout(() => setReveal(null), reveal.delayMs + TITLE_REVEAL_DURATION_MS + 32)

    return () => window.clearTimeout(timer)
  }, [reveal])

  const titleStyle: CSSProperties | undefined = reveal
    ? ({
        '--rv-from': `${reveal.fromPx}px`,
        '--rv-to': `${reveal.toPx}px`,
        animationDelay: `${reveal.delayMs}ms`
      } as CSSProperties)
    : undefined

  return {
    onTransitionStart,
    revealing: reveal !== null,
    titleRef: attachTitle,
    titleStyle
  }
}
