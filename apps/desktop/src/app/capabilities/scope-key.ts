import { $apiRequestScope, type ProfileScope, profileScopeKey } from '@/api/client'
import { $activeConnectionId } from '@/store/connections'
import { $fleetRoster } from '@/store/fleet-roster'

/** Resolve the gateway connection id used to namespace React Query capability caches. */
export function activeCapabilityConnectionId(): string {
  return (
    ($activeConnectionId.get() ?? $apiRequestScope.get().connectionId ?? $fleetRoster.get()?.primaryConnectionId ?? '')
      .trim() || 'local'
  )
}

/**
 * Normalize capability cache keys across Agent Settings (`{ connectionId, profile }` owners)
 * and Capabilities / rail preloading (`string | null` ambient scopes) so both hit the same
 * React Query cache row instead of duplicating `/api/skills` and `/api/toolsets`.
 */
export function capabilityCacheScopeKey(
  profile: ProfileScope | undefined,
  connectionId: null | string | undefined = activeCapabilityConnectionId()
): string {
  const base = profileScopeKey(profile)

  if (profile && typeof profile === 'object' && (profile.connectionId ?? '').trim()) {
    return base
  }

  const resolved = (connectionId ?? '').trim() || 'local'

  return `${resolved}::${base}`
}
