/** Legacy polling and bounded startup recovery for a silently seeded pet watcher. */
export const PET_POLL_MS = 3_000
export const PET_ACTIVE_REFRESH_MS = 15_000
/** Cold-start retries after the first connect pull (fail-open recovery). */
export const PET_STARTUP_RETRY_MS = [1_000, 3_000, 8_000, 15_000, 30_000] as const

export function petInfoPollIntervalMs(changeEventsAvailable: boolean, active: boolean): number | null {
  if (changeEventsAvailable) {
    return null
  }

  return active ? PET_ACTIVE_REFRESH_MS : PET_POLL_MS
}
