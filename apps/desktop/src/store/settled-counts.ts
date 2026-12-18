import { atom } from 'nanostores'

import { changeNoticeOwnerKey } from './change-notice-keys'

/** Piggybacked settled counts keyed by `changeNoticeOwnerKey(connectionId, profile)`. */
export const $settledCountsByOwner = atom<Record<string, number>>({})

/** Piggybacked per-project settled counts keyed by `projectSettledKey(connectionId, profile, projectId)`. */
export const $projectSettledCounts = atom<Record<string, number>>({})

export function ownerSettledKey(connectionId: null | string | undefined, profile: null | string | undefined): string {
  return changeNoticeOwnerKey(connectionId ?? null, profile || 'default')
}

export function projectSettledKey(
  connectionId: null | string | undefined,
  profile: null | string | undefined,
  projectId: string
): string {
  return `${ownerSettledKey(connectionId, profile)}\u0000${projectId}`
}

/** Record piggybacked settled counts carried on active list/sidebar responses (0 extra fetches). */
export function recordSettledCountsFromList(input: {
  connectionId?: null | string
  profile?: null | string
  settledCount?: number
  settledCountsByProfile?: Record<string, number>
}): void {
  const next = { ...$settledCountsByOwner.get() }
  let changed = false

  if (input.settledCountsByProfile) {
    for (const [profile, count] of Object.entries(input.settledCountsByProfile)) {
      if (typeof count === 'number' && Number.isFinite(count) && count >= 0) {
        const key = ownerSettledKey(input.connectionId, profile)

        if (next[key] !== count) {
          next[key] = count
          changed = true
        }
      }
    }
  } else if (typeof input.settledCount === 'number' && Number.isFinite(input.settledCount) && input.settledCount >= 0) {
    const key = ownerSettledKey(input.connectionId, input.profile)

    if (next[key] !== input.settledCount) {
      next[key] = input.settledCount
      changed = true
    }
  }

  if (changed) {
    $settledCountsByOwner.set(next)
  }
}

/** Record piggybacked per-project `settledCount` from `projects.tree` / `/api/profiles/projects/tree`. */
export function recordProjectSettledCount(
  owner: { connectionId?: null | string; profile?: null | string },
  projectId: string,
  count: number
): void {
  if (!projectId || !Number.isFinite(count) || count < 0) {
    return
  }

  const key = projectSettledKey(owner.connectionId, owner.profile, projectId)
  const current = $projectSettledCounts.get()

  if (current[key] === count) {
    return
  }

  $projectSettledCounts.set({ ...current, [key]: count })
}

export function adjustOwnerSettledCount(
  owner: { connectionId?: null | string; profile?: null | string },
  delta: number
): void {
  if (!delta) {
    return
  }

  const key = ownerSettledKey(owner.connectionId, owner.profile)
  const current = $settledCountsByOwner.get()
  const nextCount = Math.max(0, (current[key] ?? 0) + delta)

  if (current[key] === nextCount) {
    return
  }

  $settledCountsByOwner.set({ ...current, [key]: nextCount })
}

export function adjustProjectSettledCount(
  owner: { connectionId?: null | string; profile?: null | string },
  projectId: null | string | undefined,
  delta: number
): void {
  if (!projectId || !delta) {
    return
  }

  const key = projectSettledKey(owner.connectionId, owner.profile, projectId)
  const current = $projectSettledCounts.get()
  const nextCount = Math.max(0, (current[key] ?? 0) + delta)

  if (current[key] === nextCount) {
    return
  }

  $projectSettledCounts.set({ ...current, [key]: nextCount })
}

export function recordProjectNodeSettledCount(
  owner: { connectionId?: null | string; profile?: null | string },
  node: { id?: null | string; settled_count?: number; settledCount?: number } | null | undefined
): void {
  if (!node?.id) {
    return
  }

  const settledCount = node.settledCount ?? node.settled_count

  if (typeof settledCount === 'number' && Number.isFinite(settledCount)) {
    recordProjectSettledCount(owner, node.id, settledCount)
  }
}

export function settledCountForOwner(
  connectionId: null | string | undefined,
  profile: null | string | undefined
): number {
  return $settledCountsByOwner.get()[ownerSettledKey(connectionId, profile)] ?? 0
}
