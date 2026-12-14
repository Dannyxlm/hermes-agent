/**
 * The code-split page views, declared once so every mount site (workspace routes, route tiles,
 * overlays) shares one chunk promise, and so the shell can warm them before they are clicked.
 */
import type { ReadableAtom } from 'nanostores'

import { lazyView } from '@/lib/lazy-view'
import { $portalShell } from '@/store/shell-variant'

export const AgentsView = lazyView(async () => (await import('./agents')).AgentsView)
export const ArtifactsView = lazyView(async () => (await import('./artifacts')).ArtifactsView)
export const CapabilitiesView = lazyView(async () => (await import('./capabilities')).CapabilitiesView)
export const ConnectionsView = lazyView(async () => (await import('./capabilities')).ConnectionsView)
export const CommandCenterView = lazyView(async () => (await import('./command-center')).CommandCenterView)
export const CronView = lazyView(async () => (await import('./cron')).CronView)
export const DesignSystemView = lazyView(async () => (await import('./redesign/design-system')).DesignSystemView)
export const InboxView = lazyView(async () => (await import('./inbox')).InboxView)
export const MessagingView = lazyView(async () => (await import('./messaging')).MessagingView)
export const ProfilesView = lazyView(async () => (await import('./profiles')).ProfilesView)
export const SettingsView = lazyView(async () => (await import('./agent-settings/entry')).SettingsView)
export const StarmapView = lazyView(async () => (await import('./starmap')).StarmapView)
export const WebhooksView = lazyView(async () => (await import('./webhooks')).WebhooksView)

const loadInventory = async () => (await import('./capabilities/prefetch')).prefetchCapabilitiesInventory
const RAIL_READS: Record<string, () => Promise<() => Promise<void>>> = {
  profiles: async () => (await import('./agent-settings/overview-queries')).prefetchLandingAgentOverview,
  connections: loadInventory,
  capabilities: loadInventory
}

/** Each global rail destination's chunks, keyed by rail area. */
const RAIL_PAGE_PRELOADS: Record<string, (() => Promise<unknown>)[]> = {
  profiles: [
    ProfilesView.preload,
    async () => (await import('./profiles')).preloadAgentDirectory(),
    SettingsView.preload,
    async () => (await import('./agent-settings/entry')).preloadAgentSettingsView()
  ],
  connections: [ConnectionsView.preload],
  capabilities: [CapabilitiesView.preload],
  // Only the chunk: the item index reads chat transcripts, which waits until Library opens (it paints
  // the kept index at once and refreshes it from there).
  artifacts: [ArtifactsView.preload],
  cron: [
    CronView.preload,
    // A delete a closed or crashed window was holding (Routines' Undo) is finished on the next launch.
    async () => (await import('./routines/routine-held-delete')).commitAbandonedRoutineDeletes()
  ],
  inbox: [InboxView.preload],
  messaging: [MessagingView.preload],
  settings: [SettingsView.preload]
}

/** Warm one rail destination now (the pointer is on its button, or focus is), so a click that lands
 *  before the idle warm-up reached it still paints its page at once. */
export function preloadRailPage(area: string): void {
  for (const run of RAIL_PAGE_PRELOADS[area] ?? []) {
    // A failed warm-up is not an error: the click that needs the page loads it again.
    run().catch(() => undefined)
  }
  void RAIL_READS[area]?.().then(read => read()).catch(() => undefined)
}

/**
 * Warm the rail destinations one idle slice at a time, so a click paints its page in the next
 * frame instead of waiting on a chunk fetch, its evaluation and React's Suspense reveal delay.
 * Returns a canceller.
 */
export function preloadRailPagesWhenIdle($canWarmInventory: ReadableAtom<boolean>): () => void {
  // Browser idle time can occur during a slow gateway read. Warm code and
  // finish routine recovery first. Check priority after each import, just
  // before the actual inventory request. Both Tools pages use the same read.
  const queue = Object.values(RAIL_PAGE_PRELOADS).flat()
  const reads: (() => Promise<void>)[] = []
  for (const load of new Set(Object.values(RAIL_READS))) {
    queue.push(async () => {
      reads.push(await load())
    })
  }
  let cancelled = false

  let cancelSlice = () => {}

  const next = () => {
    const pending = queue.length ? queue : reads
    const run = pending[0]

    if (!run || cancelled) {
      return
    }

    // A failed warm-up is not an error: the click that needs the page loads it again.
    cancelSlice = whenIdle(() => {
      if (cancelled) {
        return
      }
      if (pending === reads && !$canWarmInventory.get()) {
        cancelSlice = $canWarmInventory.listen(ready => {
          if (ready) {
            cancelSlice()
            next()
          }
        })

        return
      }
      pending.shift()
      void run().then(next, next)
    })
  }

  next()

  return () => {
    cancelled = true
    cancelSlice()
  }
}

/** Warms the rail destinations while this window renders the redesign, whose global rail they are.
 *  Classic has no rail and loads each page (and its reads) only when it opens, as on main. Returns
 *  a canceller. */
export function preloadRailPagesInRedesign($canWarmInventory: ReadableAtom<boolean>): () => void {
  let cancel: (() => void) | undefined

  const stop = $portalShell.subscribe(portal => {
    cancel?.()
    cancel = portal ? preloadRailPagesWhenIdle($canWarmInventory) : undefined
  })

  return () => {
    stop()
    cancel?.()
  }
}

// Safari (the Webapp) has no requestIdleCallback.
function whenIdle(task: () => void): () => void {
  if (typeof requestIdleCallback === 'function') {
    const id = requestIdleCallback(task, { timeout: 2_000 })

    return () => cancelIdleCallback(id)
  }

  const id = setTimeout(task, 200)

  return () => clearTimeout(id)
}
