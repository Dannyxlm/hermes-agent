import { setSessionArchived } from '@/hermes'
import { clearNotifications, notify, notifyError } from '@/store/notifications'
import { sessionMatchesStoredId } from '@/store/session'
import { untombstoneSessions } from '@/store/session-removal'
import { sessionOwnerRouteFromRow } from '@/store/session-request-router'
import { $archivedSessions } from '@/store/sidebar-archive'
import type { SessionInfo } from '@/types/hermes'

import { resolveSessionProfile, restoreListedSession } from './utils'

export async function runUnarchiveSession(
  storedSessionId: string,
  ownerRow: SessionInfo | undefined,
  copy: { restored: string; unarchiveFailed: string }
): Promise<void> {
  clearNotifications()

  const archived = ownerRow ?? $archivedSessions.get().find(s => sessionMatchesStoredId(s, storedSessionId))
  const profile = archived?.profile?.trim() || (await resolveSessionProfile(storedSessionId))

  try {
    await setSessionArchived(storedSessionId, false, sessionOwnerRouteFromRow(archived) ?? profile)

    // Drop the archived-view row first so the view reflects the restore
    // even when the session cannot be re-listed below (e.g. it belongs to
    // a profile the current query does not cover).
    $archivedSessions.set(
      $archivedSessions.get().filter(session => !sessionMatchesStoredId(session, storedSessionId))
    )

    if (archived) {
      // Lift any optimistic eviction so the grouped tree shows it again,
      // and re-list through the slice router so a messaging/cron row lands
      // back in its own list, not the sessions one.
      untombstoneSessions([storedSessionId, archived._lineage_root_id])
      restoreListedSession({ ...archived, archived: false, ...(profile ? { profile } : {}) })
    }

    notify({ durationMs: 2_000, kind: 'success', message: copy.restored })
  } catch (err) {
    notifyError(err, copy.unarchiveFailed)
  }
}
