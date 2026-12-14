import { pruneSecondaryGateways } from '@/store/gateway'
import { $activeGatewayProfile, normalizeProfileKey } from '@/store/profile'
import { $activeSessionId, $selectedStoredSessionId, $sessions } from '@/store/session'
import {
  $attentionSessionIds,
  $sessionOwnerHoldRevision,
  $sessionTiles,
  $workingSessionIds,
  foregroundSessionScopes,
  liveSessionScopes,
  openTileGatewayScopes
} from '@/store/session-states'

// Scopes with a running or needs-input session: registry-scoped
// (connectionId, profile) keys plus the bare profile of every live local
// session. Two sources can expose the same profile name (every source has
// a 'default'), so bare profile names can't represent a non-local
// source's liveness without keeping the wrong gateway alive. Feeds the
// pruner's keep-set and the wake probe's in-flight-work signal.
export function liveWorkScopes(): Set<string> {
  const live = new Set([...$workingSessionIds.get(), ...$attentionSessionIds.get()])
  const scopes = liveSessionScopes()

  for (const session of $sessions.get()) {
    if (live.has(session.id)) {
      scopes.add(normalizeProfileKey(session.profile))
    }
  }

  return scopes
}

function recomputeKeptGateways() {
  const keep = new Set([...liveWorkScopes(), ...foregroundSessionScopes()])

  for (const scope of openTileGatewayScopes()) {
    keep.add(scope)
  }

  // A just-created session's owner hold and every open pane's owner ride
  // in through foregroundSessionScopes above; the registry ALSO reads that
  // set itself (its `foregroundScopes` hook) so the refcount-0 lease
  // releases agree with this pruner. This recompute only has to RUN when
  // they change — see the tile / selected session / hold subscriptions.
  pruneSecondaryGateways(keep)
}

// Bound concurrency cost to consumers: keep a background socket while its
// profile has a running (working) or blocked (needs-input) session, OR an
// open owner-routed tile (Bot chats stay on a secondary while chrome stays
// on the launch profile). Once the last consumer leaves, the socket drops
// (the gateway behind it keeps running). The active profile is always spared.
// Do not key this off `entry.retained` — that flag only skips dispose-after-
// RPC; idle prune is what reclaims hover-warmed sockets after you leave.
export function watchGatewayRetention(): () => void {
  // Revisit sockets spared by the minimum lifetime even if the stores stay quiet.
  const pruneTimer = setInterval(recomputeKeptGateways, 60_000)
  const stops = [
    $workingSessionIds.subscribe(recomputeKeptGateways),
    $attentionSessionIds.subscribe(recomputeKeptGateways),
    $activeSessionId.subscribe(recomputeKeptGateways),
    $sessionTiles.subscribe(recomputeKeptGateways),
    $activeGatewayProfile.subscribe(recomputeKeptGateways),
    $selectedStoredSessionId.subscribe(recomputeKeptGateways),
    $sessionOwnerHoldRevision.subscribe(recomputeKeptGateways)
  ]

  return () => {
    clearInterval(pruneTimer)
    for (const stop of stops) {
      stop()
    }
  }
}
