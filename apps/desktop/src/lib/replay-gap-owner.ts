import type { GatewayEvent } from '@hermes/shared'

import { canonicalOwnerProfile, recordCanonicalOwner } from '@/api/canonical-protocol'
import type { SessionOwnerScope } from '@/store/session-request-router'

/** Spreading an event to stamp its route loses the adapter's attachment identity. */
export function preserveReplayOwner(original: GatewayEvent, scoped: GatewayEvent): GatewayEvent {
  if (original.type === 'session.replay_gap') {
    const backend = canonicalOwnerProfile(original)

    if (backend) {
      recordCanonicalOwner(scoped, backend)
    }
  }

  return scoped
}

/** Normalized source tags of a gateway event: the registry connection whose
 *  socket delivered it ('' for the untagged local primary) and its profile. */
export interface GatewayEventSource {
  connectionId: string
  profile: string
}

export function gatewayEventSource(event: Pick<GatewayEvent, 'connectionId' | 'profile'>): GatewayEventSource {
  const backendProfile = canonicalOwnerProfile(event)

  const source = {
    connectionId: event.connectionId?.trim() || '',
    profile: (backendProfile ?? event.profile)?.trim() || 'default'
  }

  if (backendProfile) {
    recordCanonicalOwner(source, backendProfile)
  }

  return source
}

/**
 * Whether a session-scoped event from `source` may act on a session owned by
 * `owner`. Runtime ids are only unique per backend, so a `session.replay_gap`
 * naming a colliding id from another gateway must not re-resume this one.
 *
 * A profile-only owner is the legacy/local pool route: it matches only an
 * UNTAGGED primary event for that profile. An explicitly tagged source needs
 * an exact route so same-named remote profiles stay isolated.
 */
export function eventSourceMatchesOwner(source: GatewayEventSource, owner: SessionOwnerScope): boolean {
  if (!owner) {
    return false
  }

  if (typeof owner === 'string') {
    return !source.connectionId && source.profile === (owner.trim() || 'default')
  }

  // A canonical attachment identifies the backend profile. A legacy socket identifies
  // the Desktop route. Accepting both names would also admit an alias-named sibling.
  const profile = canonicalOwnerProfile(source) ? owner.targetProfile ?? owner.profile : owner.profile

  return source.connectionId === owner.connectionId.trim() && source.profile === (profile.trim() || 'default')
}
