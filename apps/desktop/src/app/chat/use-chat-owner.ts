import { useStore } from '@nanostores/react'
import { computed } from 'nanostores'
import { useMemo } from 'react'

import { tileOwnerRoute } from '@/app/chat/session-tile-owner'
import { $primaryGatewayRoute } from '@/store/gateway-primary-route'
import { $activeGatewayProfile, $newChatRoute } from '@/store/profile'
import {
  $cronSessions,
  $messagingSessions,
  $sessionOwnerHintsVersion,
  $sessions,
  $unlistedSessionOwnerRows,
  knownSessionOwner,
  sessionMatchesStoredId,
  sessionOwnerAmbiguous
} from '@/store/session'
import type { SessionOwnerRoute } from '@/store/session-request-router'
import { $sessionTiles } from '@/store/session-states'
import type { SessionInfo } from '@/types/hermes'

export interface ChatOwner {
  /** The chat's list row, when a list has it. */
  row: SessionInfo | undefined
  /** The agent (profile) that owns the chat; undefined while an existing chat's owner is unknown. */
  profile: string | undefined
  /** The connection that owns it (undefined: the ambient source). */
  connectionId: string | undefined
  /** Known by profile alone; `connectionId` is then only the primary shown for it. */
  profileOnly: boolean
  /** Backend name when the desktop routes through a profile alias. */
  targetProfile?: string
  /** A bare session id alone cannot identify the displayed items. */
  needsQualifiedItems?: boolean
}

function chatRow(
  matches: SessionInfo[],
  id: string,
  route: SessionOwnerRoute | string | undefined,
  primary: null | string
): Pick<ChatOwner, 'needsQualifiedItems' | 'row'> {
  if (!route && sessionOwnerAmbiguous(id, matches)) {
    return { row: undefined, needsQualifiedItems: true }
  }

  if (typeof route !== 'object') {
    return { row: matches[0] }
  }

  // A foreign namesake cannot supply either the list marker or the transcript for this tile.
  const target = route.targetProfile || route.profile
  const candidates = matches.filter(row => (row.connection_id || primary || 'local') === route.connectionId)
  const row =
    candidates.find(item => (item.profile || 'default') === target) ??
    candidates.find(item => (item.profile || 'default') === route.profile)

  return {
    row: row && (row.profile || 'default') !== target ? { ...row, profile: target } : row,
    needsQualifiedItems:
      matches.length > 0 &&
      (!row || matches.some(item => item.connection_id !== row.connection_id || item.profile !== row.profile))
  }
}

/**
 * A chat's display owner as a matched pair: the route the user navigated to
 * outranks a resume hint, which may lag the open or name an older open of the
 * same id on another gateway. A hint supplies whichever half the route lacks.
 */
export function chatOwnerRoute(
  routeOwner: null | { connectionId: string; profile: string } | undefined,
  hintedOwner: SessionOwnerRoute | undefined
): Pick<ChatOwner, 'connectionId' | 'profile'> {
  return {
    connectionId: routeOwner?.connectionId ?? hintedOwner?.connectionId,
    profile: routeOwner?.profile ?? hintedOwner?.targetProfile ?? hintedOwner?.profile
  }
}

/** The hints are mutable outside React. Observe their version alongside the rows and tile so
 *  a new collision invalidates a cached owner even if every list reference stays the same. */
function chatOwnerStore(sessionId: null | string) {
  if (!sessionId) {
    return computed([$newChatRoute, $activeGatewayProfile], (draft, profile): ChatOwner => ({
      row: undefined,
      connectionId: draft?.connectionId ?? undefined,
      profile: draft?.profile ?? profile,
      profileOnly: false
    }))
  }

  return computed(
    [
      $sessions,
      $cronSessions,
      $messagingSessions,
      $unlistedSessionOwnerRows,
      $sessionTiles,
      $primaryGatewayRoute,
      $sessionOwnerHintsVersion
    ],
    (sessions, cron, messaging, unlisted, tiles, primary): ChatOwner => {
      const rows = [sessions, cron, messaging, unlisted].flatMap(list =>
        list.filter(row => sessionMatchesStoredId(row, sessionId))
      )
      const route = tileOwnerRoute(tiles, rows, sessionId) ?? knownSessionOwner(rows, sessionId) ?? undefined
      const exact = typeof route === 'object' ? route : undefined

      return {
        ...chatRow(rows, sessionId, route, primary.connectionId),
        profile: typeof route === 'string' ? route : exact?.profile,
        connectionId: exact?.connectionId ?? primary.connectionId ?? undefined,
        profileOnly: typeof route === 'string',
        targetProfile: exact?.targetProfile
      }
    }
  )
}

/** The selected tile outranks the lists. Only a fresh draft may fall back to the active agent. */
export function useChatOwner(sessionId: null | string): ChatOwner {
  return useStore(useMemo(() => chatOwnerStore(sessionId), [sessionId]))
}
