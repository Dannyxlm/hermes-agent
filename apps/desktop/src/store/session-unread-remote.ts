/**
 * Persisted unread flag sync (backend read-state watermark via
 * PATCH /api/sessions/{id} → the store's sessions.set_read).
 *
 * The sidebar's dot is fed by TWO sources (see session-dot-state.ts): the
 * runtime "turn finished in background" marker ($unreadFinishedSessionIds,
 * transient) and the backend's derived `unread` key (last_read_at watermark
 * vs last_active — survives restarts and is visible to every surface). This
 * module owns the WRITE side of the persisted flag: the row-level
 * "Mark as unread"/"Mark as read" toggle and the automatic clear when a
 * session is opened. The read side lives in session-dot-state.ts.
 *
 * Optimistic, then honest (AGENTS.md): paint the row immediately, PATCH the
 * backend, roll back visibly on failure. A list page already in flight when
 * we PATCH can land after the ack carrying the OLD value — the write guard
 * lets our value outrank that stale page briefly (#74570 pattern, same as
 * session-pin-sync.ts).
 *
 * NOTE: import cycle with ./session is inert — both modules only touch each
 * other's exports inside function bodies, never at module evaluation time.
 */
import { atom, batch } from 'nanostores'

import { getApiRequestConnection, sessionMutationOwnerPin } from '@/api/client'
import { setSessionUnreadRemote } from '@/hermes'
import { sessionListRowKey } from '@/lib/session-list-membership'
import type { SessionInfo } from '@/types/hermes'

import { agentBackendProfile } from './fleet-roster'
import {
  $cronSessions,
  $messagingSessions,
  $sessions,
  getSessionOwnerHint,
  getSessionOwnerHints,
  ownerLookupSessionRows,
  sessionOwnerAmbiguous
} from './session'
import type { SessionOwnerScope } from './session-request-router'

export const UNREAD_WRITE_GUARD_MS = 10_000

interface UnreadWrite {
  at: number
  value: boolean
  pending?: boolean
}

export const $unreadWriteGuard = atom<Map<string, UnreadWrite>>(new Map())

// As in session-pin-sync, a spread on rename/activity still carries our paint.
// It cannot be evidence that a list read confirmed the write.
const optimisticUnread = Symbol('optimisticUnread')
type UnreadRow = SessionInfo & { [optimisticUnread]?: true }

function rowKey(row: SessionInfo): string {
  const connection = getApiRequestConnection()

  return row.profile || row.connection_id || connection ? sessionListRowKey(row, connection) : row.id
}

export function sessionUnread(
  row: SessionInfo,
  guard: ReadonlyMap<string, UnreadWrite> = $unreadWriteGuard.get()
): boolean {
  const entry = guard.size ? guard.get(rowKey(row)) : undefined

  return entry && (entry.pending || Date.now() - entry.at < UNREAD_WRITE_GUARD_MS) ? entry.value : row.unread === true
}

function rowFor(storedId: string, owner?: SessionOwnerScope): SessionInfo | undefined {
  const rows = ownerLookupSessionRows()

  if (!owner) {
    const hints = getSessionOwnerHints(storedId)
    if (hints.length > 1 || sessionOwnerAmbiguous(storedId, rows)) {
      return undefined
    }
    const row = rows.find(candidate => candidate.id === storedId)
    const hint = hints[0]

    // A bare-id selection can also be a hidden session with an identically
    // named visible twin. Never mark that twin on behalf of another owner.
    if (hint && row && (
      hint.connectionId !== (row.connection_id ?? getApiRequestConnection()) ||
      (row.profile && hint.profile !== row.profile && hint.targetProfile !== row.profile)
    )) {
      return undefined
    }

    return row
  }

  // A bare profile is a legacy route. It must never select a tagged host
  // simply because the latter has the same profile name.
  const connection = typeof owner === 'string' ? null : owner.connectionId
  const profile = typeof owner === 'string' ? owner : owner.profile

  const matches = (name: string) => rows.find(row =>
    row.id === storedId &&
    (row.connection_id ?? (connection ? getApiRequestConnection() : null)) === connection &&
    (row.profile || 'default') === name
  )

  // Portal rows can carry the backend profile instead of the desktop alias.
  return matches(profile) ?? (typeof owner === 'object' && owner.targetProfile
    ? matches(owner.targetProfile)
    : undefined)
}

function patchUnread(row: SessionInfo, key: string, unread: boolean | undefined): void {
  for (const slice of [$sessions, $messagingSessions, $cronSessions]) {
    const rows = slice.get()
    let next: SessionInfo[] | undefined

    for (const [i, current] of rows.entries()) {
      if (current.id !== row.id || current.unread === unread || rowKey(current) !== key) {
        continue
      }

      next ??= rows.slice()
      next[i] = { ...current, unread, [optimisticUnread]: true } as UnreadRow
    }

    if (next) {
      slice.set(next)
    }
  }
}

function writeOwner(row: SessionInfo, resolved?: SessionOwnerScope) {
  if (typeof resolved === 'string') {
    return resolved
  }

  const connectionId = resolved?.connectionId || row.connection_id?.trim() || getApiRequestConnection()
  if (!connectionId) {
    return row.profile
  }

  // The desktop alias selects the socket. The server reads the backend
  // profile, which can differ even on a manually toggled list row.
  const profile = resolved?.profile || row.profile || 'default'
  const target = resolved?.targetProfile || getSessionOwnerHint(row.id, { connectionId, profile })?.targetProfile ||
    agentBackendProfile({ connectionId, profile })

  return { connectionId, profile: target || profile }
}

async function writeUnread(row: SessionInfo, unread: boolean, owner = writeOwner(row)): Promise<void> {
  // A legacy profile door must stay unpinned to retain remote overrides.
  // A different open tile's same-id resolver cannot silently repoint it.
  if (sessionMutationOwnerPin(row.id, owner).connectionId) {
    throw new Error('Session unread owner changed')
  }

  const key = rowKey(row)
  const previous = sessionUnread(row)
  const entry = { at: Date.now(), pending: true, value: unread }

  batch(() => {
    $unreadWriteGuard.set(new Map($unreadWriteGuard.get()).set(key, entry))
    patchUnread(row, key, unread)
  })

  try {
    const result = await setSessionUnreadRemote(row.id, unread, owner)

    if (result?.ok === false) {
      throw new Error('Session unread update was refused')
    }

    if ($unreadWriteGuard.get().get(key) === entry) {
      $unreadWriteGuard.set(new Map($unreadWriteGuard.get()).set(key, { at: Date.now(), value: unread }))
    }
  } catch (err) {
    // A later toggle owns its own guard and rollback, even in the same tick.
    if ($unreadWriteGuard.get().get(key) === entry) {
      batch(() => {
        const guard = new Map($unreadWriteGuard.get())
        guard.delete(key)
        $unreadWriteGuard.set(guard)
        patchUnread(row, key, previous)
      })
    }

    throw err
  }
}

/** The clicked row is authoritative. Bare id callers must have one owner. */
export async function markSessionUnread(storedId: string, unread: boolean, clicked?: SessionInfo): Promise<void> {
  const row = clicked
    ? ownerLookupSessionRows().find(candidate => candidate.id === storedId && rowKey(candidate) === rowKey(clicked))
    : rowFor(storedId)

  if (row) {
    await writeUnread(row, unread)
  }
}

/** Selection survives retry/reattach. Even a failed write or a later manual
 *  unread toggle must not cause another implicit write for the same open. */
export async function clearUnreadOnOpen(
  storedId: string, owner?: SessionOwnerScope, selection?: { key?: string }
): Promise<void> {
  const row = rowFor(storedId, owner)

  if (!row) {
    return
  }

  const scope = writeOwner(row, owner)
  if (selection) {
    const key = JSON.stringify([scope, storedId])

    if (selection.key === key) {
      return
    }

    selection.key = key
  }

  if (!sessionUnread(row)) {
    return
  }

  try {
    await writeUnread(row, false, scope)
  } catch {
    // Opening the conversation does not depend on a successful read mark.
  }
}

/** Confirm only from the slice that changed. A fresh page for a different
 *  gateway or a copy of our optimistic row can never retire this guard. */
export function watchUnreadWriteGuard(): () => void {
  const check = (rows: readonly UnreadRow[]) => {
    const guard = $unreadWriteGuard.get()

    if (!guard.size) {
      return
    }

    let next: Map<string, UnreadWrite> | undefined
    const now = Date.now()

    for (const [key, entry] of guard) {
      if (!entry.pending && now - entry.at >= UNREAD_WRITE_GUARD_MS) {
        next ??= new Map(guard)
        next.delete(key)
      }
    }

    for (const row of rows) {
      const key = rowKey(row)
      const entry = guard.get(key)

      if (entry && !entry.pending && !row[optimisticUnread] && row.unread === entry.value) {
        next ??= new Map(guard)
        next.delete(key)
      }
    }

    if (next) {
      $unreadWriteGuard.set(next)
    }
  }

  const stop = [$sessions, $messagingSessions, $cronSessions].map(slice => slice.listen(check))

  return () => stop.forEach(dispose => dispose())
}
