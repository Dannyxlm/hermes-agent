import { ambientOwnerConnectionId } from '@/api/client'
import type { AgentSidebarOwner } from '@/store/agent-sidebar-preferences'
import {
  $portalProjectSessions,
  isCachedPortalRowRemoved,
  isPortalOwnerRegistered,
  portalProjectCacheKey
} from '@/store/portal-projects'
import { normalizeProfileKey } from '@/store/profile'
import { allProjectTreeSessions } from '@/store/project-tree'
import { ownerLookupSessionRows, sessionMatchesStoredId } from '@/store/session'
import { $removedSessionIds, isSessionRemovalPending, tombstoneRowIds } from '@/store/session-removal'
import type { SessionProfileRoute } from '@/store/session-request-router'
import type { SessionInfo } from '@/types/hermes'

function matchesPortalOwner(row: SessionInfo, owner: AgentSidebarOwner) {
  return row.connection_id === owner.connectionId && row.profile === owner.profile &&
    !row.provisional && !row.archived && !row.hidden
}

/** Unlike a menu lookup, resume needs a confirmed backend row. Local filings and carried hints
 *  may show a project membership without establishing the current physical chat. */
function hydratedPortalSession(owner: AgentSidebarOwner, id: string): SessionInfo | undefined {
  if (!owner.connectionId || !isPortalOwnerRegistered(owner)) {
    return undefined
  }

  const prefix = portalProjectCacheKey(owner, '')
  let match: SessionInfo | undefined

  for (const [key, entry] of Object.entries($portalProjectSessions.get())) {
    if (!key.startsWith(prefix) || !entry.sessions || entry.failed || entry.loading) {
      continue
    }

    for (const rows of [entry.sessions, entry.shelfSessions]) {
      for (const row of rows ?? []) {
        if (
          !sessionMatchesStoredId(row, id) ||
          !matchesPortalOwner(row, owner) ||
          tombstoneRowIds(row).some(isSessionRemovalPending) ||
          isCachedPortalRowRemoved(row, $removedSessionIds.get(), entry.tailRemovalSnapshot)
        ) {
          continue
        }

        // A move plus compression can leave two projects at different tips. Resolve that by id.
        if (match && (row.id !== match.id || row._lineage_root_id !== match._lineage_root_id)) {
          return undefined
        }

        match ??= row
      }
    }
  }

  return match
}

// The best cached row for a stored id, across every list that can hold one.
// "Best" means self-describing: the same conversation can appear both as an
// ownerless legacy Recents copy and as a profile-stamped project-tree row, and
// picking the ownerless one throws away the only routing information we have.
export function cachedSessionRow(storedSessionId: string, ownerRoute?: SessionProfileRoute): SessionInfo | undefined {
  const matches = (session: SessionInfo) =>
    sessionMatchesStoredId(session, storedSessionId) &&
    (!ownerRoute ||
      ((session.connection_id ?? ambientOwnerConnectionId()) === ownerRoute.connectionId &&
        normalizeProfileKey(session.profile) === normalizeProfileKey(ownerRoute.profile)))
  const listed = ownerLookupSessionRows()
  const tagged = (session: SessionInfo) => Boolean(session.connection_id?.trim()) && matches(session)
  const direct = listed.find(tagged)

  if (direct) {
    return direct
  }

  const projects = allProjectTreeSessions()
  const project = projects.find(tagged)

  if (project) {
    return project
  }

  if (ownerRoute) {
    // Unlike Recents and by-id responses, Portal keys and rows use the actual backend profile.
    const profile = normalizeProfileKey(ownerRoute.targetProfile || ownerRoute.profile)
    const row = hydratedPortalSession({ connectionId: ownerRoute.connectionId, profile }, storedSessionId)

    if (row) {
      return profile === ownerRoute.profile ? row : { ...row, profile: normalizeProfileKey(ownerRoute.profile) }
    }
  }

  const named = (session: SessionInfo) => Boolean(session.profile?.trim()) && matches(session)

  return listed.find(named) ?? projects.find(named) ?? listed.find(matches) ?? projects.find(matches)
}
