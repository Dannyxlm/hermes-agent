import { atom, computed, onMount } from 'nanostores'

import { STARTUP_REQUEST_TIMEOUT_MS } from '@/api/client'

import { $projectTreeLoading } from './project-tree'
import { $gatewayState, $sessionsLoading } from './session'
import { $sidebarSnapshotRefreshing } from './sidebar-snapshot'

// A reconnect keeps the old rows painted. Neither a silent refresh nor the
// scheduled project read should show a skeleton just to defer background work.
const $pending = atom(0)

export function beginSidebarRefresh(): () => void {
  $pending.set($pending.get() + 1)
  let finished = false

  return () => {
    if (!finished) {
      finished = true
      // Let disconnect cleanups and replacement effects run before draining.
      queueMicrotask(() => $pending.set($pending.get() - 1))
    }
  }
}

const $reading = computed(
  [$sessionsLoading, $projectTreeLoading, $sidebarSnapshotRefreshing, $pending],
  (sessions, projects, refreshing, pending) => sessions || projects || refreshing || pending > 0
)

/** Advisory only. A stale loading flag after an interrupted gateway switch
 *  must not strand reconciliation beyond the foreground request budget. */
export const $sidebarLoading = atom(false)

export const $canWarmInventory = computed(
  [$gatewayState, $sidebarLoading],
  (state, loading) => state === 'open' && !loading
)

onMount($sidebarLoading, () => {
  let timer: ReturnType<typeof setTimeout> | undefined
  const update = () => {
    clearTimeout(timer)
    const reading = $reading.get()
    $sidebarLoading.set(reading)

    if (reading) {
      timer = setTimeout(() => $sidebarLoading.set(false), STARTUP_REQUEST_TIMEOUT_MS)
    }
  }
  const stopGate = $gatewayState.listen(update)
  const stopReading = $reading.subscribe(update)

  return () => {
    stopGate()
    stopReading()
    clearTimeout(timer)
  }
})
