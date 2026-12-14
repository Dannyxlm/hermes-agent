import { atom, computed, onMount } from 'nanostores'

import { STARTUP_REQUEST_TIMEOUT_MS } from '@/api/client'

import { $projectTreeLoading } from './projects'
import { $gatewayState, $sessionsLoading } from './session'
import { $sidebarSnapshotRefreshing } from './sidebar-snapshot'

const $reading = computed(
  [$sessionsLoading, $projectTreeLoading, $sidebarSnapshotRefreshing],
  (sessions, projects, refreshing) => sessions || projects || refreshing
)

/** Advisory only. A stale loading flag after an interrupted gateway switch
 *  must not strand reconciliation beyond the foreground request budget. */
export const $sidebarLoading = atom(false)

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
