import type { MutableRefObject } from 'react'

import { ambientOwnerConnectionId } from '@/api/client'
import type { SessionInfo } from '@/hermes'
import {
  captureSessionTombstoneGenerations,
  isSessionRemovalPending,
  tombstoneLifecycleChanged,
  tombstoneRowIds
} from '@/store/session-removal'
import { sessionOwnerRouteFromRow, type SessionProfileRoute } from '@/store/session-request-router'

import type { ClientSessionState } from '../../../types'

import { cachedSessionRow } from './utils'

export function visibleTranscriptRow(row: SessionInfo) {
  return !row.archived && !row.hidden && !row.provisional
}

/** Navigation revokes the view, not a read owned by an unchanged session. */
export function captureDisplayHydration({
  flights,
  key,
  ownerRoute,
  runtimeIdByStoredSessionIdRef,
  sessionStateByRuntimeIdRef,
  stored,
  storedSessionId
}: {
  flights: Map<string, symbol>
  key: string
  ownerRoute?: SessionProfileRoute
  runtimeIdByStoredSessionIdRef: MutableRefObject<Map<string, string>>
  sessionStateByRuntimeIdRef: MutableRefObject<Map<string, ClientSessionState>>
  stored: SessionInfo | undefined
  storedSessionId: string
}) {
  const token = Symbol(key)
  flights.set(key, token)
  const states = sessionStateByRuntimeIdRef.current
  const runtimeId = runtimeIdByStoredSessionIdRef.current.get(storedSessionId)
  const epoch = runtimeId ? (states.get(runtimeId)?.transcriptAuthorityEpoch ?? 0) : 0
  const owner = ownerRoute ?? sessionOwnerRouteFromRow(stored)
  const generations = captureSessionTombstoneGenerations()
  const ids = stored ? tombstoneRowIds(stored) : [storedSessionId]

  // Capture values, not the mutable list row.
  const identity = stored && {
    id: stored.id,
    lineageRootId: stored._lineage_root_id,
    connectionId: stored.connection_id ?? ambientOwnerConnectionId(),
    profile: stored.profile,
    visible: visibleTranscriptRow(stored)
  }

  return {
    owns() {
      const state = runtimeId ? states.get(runtimeId) : undefined
      const row = cachedSessionRow(storedSessionId, owner)

      return (
        flights.get(key) === token &&
        sessionStateByRuntimeIdRef.current === states &&
        runtimeIdByStoredSessionIdRef.current.get(storedSessionId) === runtimeId &&
        (!runtimeId ||
          (state?.storedSessionId === storedSessionId && (state.transcriptAuthorityEpoch ?? 0) === epoch)) &&
        !ids.some(isSessionRemovalPending) &&
        !tombstoneLifecycleChanged(generations, ids) &&
        (!identity ||
          Boolean(
            row &&
            row.id === identity.id &&
            row._lineage_root_id === identity.lineageRootId &&
            (row.connection_id ?? ambientOwnerConnectionId()) === identity.connectionId &&
            row.profile === identity.profile &&
            (!identity.visible || visibleTranscriptRow(row))
          ))
      )
    },
    release() {
      if (flights.get(key) === token) {
        flights.delete(key)
      }
    }
  }
}
