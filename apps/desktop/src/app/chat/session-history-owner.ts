import { useStore } from '@nanostores/react'
import { computed } from 'nanostores'
import { useMemo } from 'react'

import {
  $activeSessionId,
  $cronSessions,
  $messagingSessions,
  $selectedStoredSessionId,
  $sessionOwnerHintsVersion,
  $sessions,
  $unlistedSessionOwnerRows,
  sessionOwnerAmbiguous
} from '@/store/session'
import {
  $sessionStates,
  $sessionTiles,
  knownOwnerForSession,
  sessionEventScopeFor,
  storedSessionIdForRuntimeId
} from '@/store/session-states'

/** The displayed conversation owns history; the foreground socket and incoming events do not. */
export function sessionHistoryOwner(storedId: null | string, runtimeId: null | string) {
  // During a switch the previous runtime can outlive the selection that owned it.
  const bound = runtimeId && (!storedId || storedSessionIdForRuntimeId(runtimeId) === storedId)
  const resolved = knownOwnerForSession(bound ? runtimeId : storedId)
  const ownerRoute = resolved && typeof resolved === 'object' ? resolved : undefined
  // A legacy tile may carry only a name. It cannot distinguish competing owners of one ID.
  const ambiguous = !ownerRoute && Boolean(storedId && sessionOwnerAmbiguous(storedId))

  return {
    ownerRoute,
    namedProfile: !ambiguous && typeof resolved === 'string' ? resolved : undefined,
    ambiguous
  }
}

/** Resolve once per ownership change, including a late hint while a static history page is open.
 * Keep token updates off the list scan: only the runtime's binding can affect this lookup. */
export function useSessionHistoryOwner(storedId: null | string, runtimeId: null | string) {
  const owner = useMemo(() => {
    const binding = computed(
      [$sessionStates, $activeSessionId, $selectedStoredSessionId],
      (states, active, selected) =>
        runtimeId && (states[runtimeId]?.storedSessionId || (runtimeId === active ? selected : null))
    )
    const eventScope = computed($sessionStates, () => sessionEventScopeFor(runtimeId))

    return computed(
      [
        $sessions,
        $cronSessions,
        $messagingSessions,
        $unlistedSessionOwnerRows,
        $sessionTiles,
        $sessionOwnerHintsVersion,
        binding,
        eventScope
      ],
      () => sessionHistoryOwner(storedId, runtimeId)
    )
  }, [storedId, runtimeId])

  return useStore(owner)
}
