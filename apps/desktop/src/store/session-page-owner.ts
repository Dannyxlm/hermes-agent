import type { SessionInfo } from '@/types/hermes'

import { tombstoneRowIds } from './session-removal'

// An untagged row is not proof of the 'local' connection. Keep its own
// namespace until every matching tip, root and segment agrees on one owner.
const profileKeyOf = (session: SessionInfo) => (session.profile ?? '').trim() || 'default'
export const ownerKeyOf = (session: SessionInfo) =>
  JSON.stringify([session.connection_id?.trim() || null, profileKeyOf(session)])
export const identity = (session: SessionInfo) => `${ownerKeyOf(session)}::${session.id}`

export const lineageIdentity = (session: SessionInfo) =>
  `${ownerKeyOf(session)}::${session._lineage_root_id ?? session.id}`

export const profileIdentity = (session: SessionInfo, id = session.id) => JSON.stringify([profileKeyOf(session), id])

export function indexSessionAliases(previous: SessionInfo[]) {
  // A local aggregate can omit every tag. Index once instead of rescanning
  // the previous page per row. Null records competing connections.
  let byAlias: Map<string, SessionInfo | null> | undefined
  function uniquePrevious(session: SessionInfo): SessionInfo | undefined {
    if (!byAlias) {
      byAlias = new Map()
      for (const row of previous) {
        for (const id of tombstoneRowIds(row)) {
          const key = profileIdentity(row, id)
          const seen = byAlias.get(key)
          if (seen === undefined) {
            byAlias.set(key, row)
          } else if (seen && seen.connection_id !== row.connection_id) {
            byAlias.set(key, null)
          }
        }
      }
    }

    let match: SessionInfo | undefined
    for (const id of tombstoneRowIds(session)) {
      const row = byAlias.get(profileIdentity(session, id))
      if (row === null || (match && row && match.connection_id !== row.connection_id)) {
        return undefined
      }
      match ??= row
    }

    return match
  }

  return uniquePrevious
}
