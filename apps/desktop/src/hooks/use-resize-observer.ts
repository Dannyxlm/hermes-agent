import { type RefObject, useLayoutEffect, useRef } from 'react'

/**
 * Observe element resizes. The callback receives the ResizeObserver entries
 * (empty only in non-RO environments) so callers can read the observed size
 * off the entry instead of forcing a fresh layout read.
 *
 * The initial measurement rides the observer's spec-guaranteed first delivery
 * (same frame, after layout, before paint) instead of a synchronous call from
 * the layout effect. A sync call here runs while the commit's layout is still
 * dirty, so any size read in the callback forces a full reflow — and with many
 * instances mounting at once (every user bubble on a session switch), the
 * interleaved read→write→read pattern cascades into seconds of layout thrash.
 * Inside RO timing, layout is already clean and the same reads are ~free.
 *
 * ONE observer is shared by every caller. A private `new ResizeObserver` per
 * hook instance means the browser delivers one callback PER CONSUMER when a
 * common ancestor resizes, and each of those is a separate trip through the
 * observer machinery. A single shared observer batches the same work into one
 * delivery carrying many entries.
 *
 * Measured on a sash drag with five mounted session tiles (~100 user bubbles):
 * 2,600 callbacks across 40 pointermoves — 65 separate callbacks per frame,
 * each carrying exactly one entry — and 977ms of script time attributed to
 * this file. Batching collapses that to one callback per frame.
 */

type Handler = (entries: readonly ResizeObserverEntry[]) => void

/** Live target → handler routing for the shared observer. */
const handlers = new WeakMap<Element, Set<Handler>>()

let shared: null | ResizeObserver = null

function sharedObserver(): null | ResizeObserver {
  if (typeof ResizeObserver === 'undefined') {
    return null
  }

  if (!shared) {
    shared = new ResizeObserver(entries => {
      // Group this delivery's entries by handler so a caller observing several
      // elements is still invoked once, with all of its entries — the same
      // contract a private observer gave it.
      const byHandler = new Map<Handler, ResizeObserverEntry[]>()

      for (const entry of entries) {
        const targets = handlers.get(entry.target)

        if (!targets) {
          continue
        }

        for (const handler of targets) {
          const list = byHandler.get(handler)

          if (list) {
            list.push(entry)
          } else {
            byHandler.set(handler, [entry])
          }
        }
      }

      for (const [handler, group] of byHandler) {
        handler(group)
      }
    })
  }

  return shared
}

// Callback refs use this subscription when the DOM node can change while
// its component stays mounted. Every consumer still shares the one observer.
export function observeElementResize(element: Element, onResize: Handler) {
  const observer = sharedObserver()

  if (!observer) {
    return
  }

  const existing = handlers.get(element)

  if (existing) {
    existing.add(onResize)
  } else {
    handlers.set(element, new Set([onResize]))
    observer.observe(element)
  }

  return () => {
    const set = handlers.get(element)

    if (set?.delete(onResize) && set.size === 0) {
      handlers.delete(element)
      observer.unobserve(element)
    }
  }
}

export function useResizeObserver(
  onResize: (entries: readonly ResizeObserverEntry[]) => void,
  ...refs: readonly RefObject<Element | null>[]
) {
  const refsRef = useRef(refs)
  refsRef.current = refs

  useLayoutEffect(() => {
    if (typeof ResizeObserver === 'undefined') {
      onResize([])

      return
    }

    const disposers: Array<() => void> = []

    for (const ref of refsRef.current) {
      const stop = ref.current && observeElementResize(ref.current, onResize)

      if (stop) {
        disposers.push(stop)
      }
    }

    return () => {
      for (const stop of disposers) {
        stop()
      }
    }
  }, [onResize])
}
