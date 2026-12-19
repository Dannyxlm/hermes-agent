/**
 * Reconcile the sidebar's pins with the backend "keep" flag, both directions.
 *
 * Pins drive the sidebar UI out of `$pinnedSessionIds` (localStorage), but the
 * durable record is `sessions.pinned` in each profile's state.db. Two things
 * depend on the backend copy: the `sessions.auto_archive` sweep runs
 * server-side and would otherwise hide a pinned chat, and a second Desktop app
 * pointed at the same gateway has its own, separate localStorage.
 *
 * Push: PATCH `pinned` whenever the local set changes, and re-assert the whole
 * set at boot — which transparently migrates pre-existing pins with no user
 * action.
 *
 * Pull: session rows now carry `pinned`, and the list endpoints back-fill
 * pinned conversations past their LIMIT, so a row's absence from a page no
 * longer says anything about its pin state. That makes the server row
 * authoritative: adopt pins this app hasn't seen, and drop local pins the
 * server says are gone. Only rows actually present in the payload are
 * consulted, so a backend predating the flag (`pinned === undefined`) leaves
 * the local set untouched — and a page that predates one of our own writes is
 * fenced out until a later page confirms the value we wrote.
 */

import { atom, batch } from 'nanostores'

import { ambientOwnerConnectionId } from '@/api/client'
import { setSessionPinnedRemote } from '@/hermes'
import {
  connectionScopeSuffix,
  isRescopingConnectionScopedStores,
  onConnectionScopeChange,
  onConnectionScopeReloaded
} from '@/lib/connection-scoped'
import { $primaryGatewayRoute } from '@/store/gateway-primary-route'
import { $pinnedSessionIds, pinSession, unpinSession } from '@/store/layout'
import { $activeGatewayProfile, normalizeProfileKey } from '@/store/profile'
import { $cronRunReadOnlyVerdicts, $sessionWriteVerdicts } from '@/store/read-only-transcript'
import {
  $connection,
  $cronSessions,
  $messagingSessions,
  $sessions,
  sessionMatchesStoredId,
  sessionPinId,
  setCronSessions,
  setMessagingSessions,
  setSessions
} from '@/store/session'
import { isSessionRemovalPending } from '@/store/session-removal'
import type { SessionInfo } from '@/types/hermes'

// Local pins already handled on this gateway, including pins adopted from a
// server page. A refused mirror stays here until a real page corrects it, the
// user toggles it or the connection scope resets. Never reassert it on every
// unrelated sidebar update.
const mirrored = new Set<string>()

interface PinBackendIdentity {
  backend: string
  baseUrl: string
  identity: string
  owner: string
}

interface PinRefusalEntry {
  backend: string
  baseUrl: string
  identity: string
  intent: boolean
  lineage: string
  owner: string
  pinIds: Set<string>
  profile: string
}

// Explicit 403 permission/read-only refusals cached by (backend, profile, lineage, intent).
// Survives `resetSessionPinMirror()` across rescopes so read-only or foreign-owned pinned
// chats do not cause repeat 403 PATCH storms, while clearing on permission/identity change
// or explicit user toggle/retry. 401 auth errors are NEVER cached here.
const refusedPinWrites = new Map<string, PinRefusalEntry>()

let lastSeenPinnedIds = new Set<string>()
let lastSeenConnectionBackend: string | null = null
let lastSeenConnectionIdentity: string | null = null
let lastSeenWriteVerdicts: ReadonlyMap<string, boolean> = new Map()
let lastSeenCronReadOnlyVerdicts: ReadonlyMap<string, boolean> = new Map()

const IPC_ERROR_PREFIX_RE = /^Error invoking remote method '[^']+': Error: /
const EXPLICIT_403_REASON_RE = /\b(?:permission_denied|(?:cron_)?session_read_only)\b/i

function pinBackendIdentity(connectionId?: null | string): PinBackendIdentity {
  const connection = $connection.get()
  const primary = $primaryGatewayRoute.get()
  const explicitOwner = connectionId?.trim() || ''
  const activeOwner =
    connection?.connectionId?.trim() ||
    ambientOwnerConnectionId()?.trim() ||
    (primary.mode === 'local' ? 'local' : primary.connectionId?.trim()) ||
    ''
  const owner = explicitOwner || activeOwner
  const targetsActive = !explicitOwner || explicitOwner === activeOwner
  const scope = targetsActive ? connectionScopeSuffix(connection, false) : ''
  const localBaseUrl =
    targetsActive && connection?.mode !== 'remote' ? (connection?.baseUrl?.trim() ?? '') : ''
  const backend = JSON.stringify([owner, scope, localBaseUrl])
  const identity =
    targetsActive && connection
      ? JSON.stringify([
          connection.mode ?? '',
          connection.authMode ?? '',
          connection.remoteIdentity?.trim() ?? '',
          connection.token?.trim() ?? ''
        ])
      : ''

  return {
    backend,
    baseUrl: targetsActive ? (connection?.baseUrl?.trim() ?? '') : '',
    identity,
    owner
  }
}

function pinRefusalKey(backend: string, profile: string, lineage: string, intent: boolean): string {
  return JSON.stringify([backend, profile, lineage, intent])
}

function pinWriteHttpStatus(err: unknown): number | null {
  if (typeof err === 'object' && err !== null) {
    const record = err as { status?: unknown; statusCode?: unknown }

    if (typeof record.status === 'number') {
      return record.status
    }

    if (typeof record.statusCode === 'number') {
      return record.statusCode
    }
  }

  const message = (err instanceof Error ? err.message : String(err ?? '')).replace(IPC_ERROR_PREFIX_RE, '')
  const match = /^(\d{3}):/.exec(message)

  return match ? Number(match[1]) : null
}

function isExplicit403PinRefusal(err: unknown): boolean {
  if (pinWriteHttpStatus(err) !== 403) {
    return false
  }

  const parts: string[] = [err instanceof Error ? err.message : String(err ?? '')]

  if (typeof err === 'object' && err !== null) {
    const record = err as { detail?: unknown; reason?: unknown }

    if (typeof record.detail === 'string') {
      parts.push(record.detail)
    }

    if (typeof record.reason === 'string') {
      parts.push(record.reason)
    }
  }

  return EXPLICIT_403_REASON_RE.test(parts.join(' '))
}

function recordPinWriteRefusal(entry: Omit<PinRefusalEntry, 'pinIds'> & { pinId: string }): void {
  const key = pinRefusalKey(entry.backend, entry.profile, entry.lineage, entry.intent)
  const existing = refusedPinWrites.get(key)

  if (existing && existing.identity === entry.identity) {
    existing.pinIds.add(entry.pinId)
    existing.pinIds.add(entry.lineage)

    return
  }

  refusedPinWrites.set(key, {
    backend: entry.backend,
    baseUrl: entry.baseUrl,
    identity: entry.identity,
    intent: entry.intent,
    lineage: entry.lineage,
    owner: entry.owner,
    pinIds: new Set([entry.pinId, entry.lineage]),
    profile: entry.profile
  })
}

function resolvePinProfile(profile?: null | string, row?: SessionInfo): string {
  return normalizeProfileKey(profile?.trim() || row?.profile?.trim() || $activeGatewayProfile.get())
}

function isPinWriteRefused(
  pinId: string,
  intent: boolean,
  row?: SessionInfo,
  profile?: null | string,
  connectionId?: null | string
): boolean {
  const resolvedProfile = resolvePinProfile(profile, row)
  const resolvedLineage = row ? sessionPinId(row) : pinId
  const currentBackend = pinBackendIdentity(connectionId ?? row?.connection_id)
  const key = pinRefusalKey(currentBackend.backend, resolvedProfile, resolvedLineage, intent)
  const entry = refusedPinWrites.get(key)

  if (!entry) {
    return false
  }

  if (entry.identity !== currentBackend.identity) {
    refusedPinWrites.delete(key)

    return false
  }

  entry.pinIds.add(pinId)

  return true
}

function clearRefusalForRow(row: SessionInfo, intent?: boolean): void {
  const lineage = sessionPinId(row)
  const profile = resolvePinProfile(row.profile, row)
  const { backend } = pinBackendIdentity(row.connection_id)

  if (typeof intent === 'boolean') {
    refusedPinWrites.delete(pinRefusalKey(backend, profile, lineage, intent))

    return
  }

  refusedPinWrites.delete(pinRefusalKey(backend, profile, lineage, true))
  refusedPinWrites.delete(pinRefusalKey(backend, profile, lineage, false))
}

function clearRefusalsForExplicitToggle(pinId: string, intent: boolean): void {
  const row = loadedRowFor(pinId)
  const resolvedLineage = row ? sessionPinId(row) : pinId
  const resolvedProfile = row ? resolvePinProfile(row.profile, row) : null
  const { backend } = pinBackendIdentity(row?.connection_id)

  for (const [key, entry] of refusedPinWrites) {
    if (entry.backend !== backend || entry.intent !== intent) {
      continue
    }

    if (resolvedProfile !== null && entry.profile !== resolvedProfile) {
      continue
    }

    if (entry.lineage === resolvedLineage || entry.lineage === pinId || entry.pinIds.has(pinId)) {
      refusedPinWrites.delete(key)
    }
  }

  if (intent) {
    mirrored.delete(pinId)
  }
}

function parseSessionControlKey(key: string): [string | null, string, string] | null {
  try {
    const parsed: unknown = JSON.parse(key)

    if (
      Array.isArray(parsed) &&
      parsed.length === 3 &&
      (parsed[0] === null || typeof parsed[0] === 'string') &&
      typeof parsed[1] === 'string' &&
      typeof parsed[2] === 'string'
    ) {
      return parsed as [string | null, string, string]
    }
  } catch {
    // Ignore malformed keys.
  }

  return null
}

function syncObserverBaselines(): void {
  lastSeenPinnedIds = new Set($pinnedSessionIds.get())
  const connection = $connection.get()

  if (connection) {
    const current = pinBackendIdentity(connection.connectionId)
    lastSeenConnectionBackend = current.backend
    lastSeenConnectionIdentity = current.identity
  } else {
    lastSeenConnectionBackend = null
    lastSeenConnectionIdentity = null
  }

  lastSeenWriteVerdicts = $sessionWriteVerdicts.get()
  lastSeenCronReadOnlyVerdicts = $cronRunReadOnlyVerdicts.get()
}

function reopenActiveRefusedPins(
  entry: PinRefusalEntry,
  activeBackend: string,
  pinnedNow: ReadonlySet<string>
): boolean {
  if (entry.backend !== activeBackend) {
    return false
  }

  let reopened = false

  for (const pinId of entry.pinIds) {
    if (mirrored.delete(pinId) || pinnedNow.has(pinId)) {
      reopened = true
    }
  }

  return reopened
}

/**
 * Per pin id, how many pins and unpins made in this app have reached the pin
 * set, not counting ones adopted from a page or settled from the sidebar. A
 * write already out when the count moves is older than the user's intent.
 */
const localToggles = new Map<string, number>()

export function localPinToggleCount(id: string): number {
  return localToggles.get(id) ?? 0
}

function countLocalToggle(id: string): void {
  localToggles.set(id, localPinToggleCount(id) + 1)
}

/**
 * The local toggle counts for a row's conversation, by every id it can be
 * pinned under. A row on a gateway the pin set is not scoped to cannot be
 * touched by it, so its snapshot never moves.
 */
export function localPinToggles(row: SessionInfo): string {
  if (!ownedByPinScope(row)) {
    return ''
  }

  return [sessionPinId(row), row.id, ...(row._lineage_ids ?? [])].map(localPinToggleCount).join()
}
// pin ids awaiting their row so we can resolve the owning profile before PATCH.
const pending = new Set<string>()
// Writes we've issued, id -> the value we wrote and when. A list page already
// in flight when we PATCH still carries the OLD value, and it can land after
// our ack — so the ack is not proof the page we're reading is newer than the
// write. Hold the guard until a page actually CONFIRMS the written value,
// with a cooldown so a row that never comes back can't fence itself forever.
const unconfirmed = new Map<string, { at: number; value: boolean; inFlight?: boolean }>()
// Marker stamped on rows this module repainted to match a local toggle. They
// carry OUR intent, not the server's, so they may never confirm (release) a
// write guard — only a row a real list page delivered can do that. It is an
// enumerable symbol so a value copy (`{ ...row }`) carries it too: rows are
// re-spread on ordinary user paths (touchSessionActivity on send,
// applySessionTitle on rename), and identity-keyed tracking would drop
// exactly those copies, letting our own painted value read as a remote
// confirmation and release the guard mid-flight.
const optimisticPin = Symbol('optimisticPin')

type OptimisticSessionRow = SessionInfo & { [optimisticPin]?: true }

function isOptimisticRow(row: SessionInfo): boolean {
  return (row as OptimisticSessionRow)[optimisticPin] === true
}

/**
 * The ids `unconfirmed` currently fences, for readers outside this module.
 *
 * The sidebar's Pinned section falls back to the server `pinned` flag for rows
 * the local set doesn't know about, and that fallback needs the same fence the
 * pull pass uses: a row whose flag our own in-flight write contradicts is not
 * news, it's the past. Without it an unpin re-lists the session under Pinned
 * until the next page lands.
 *
 * Re-published only when the key set actually changes, so a sidebar memo keyed
 * on it survives an ordinary session refresh.
 */
export const $unconfirmedPinWrites = atom<ReadonlySet<string>>(new Set())

// How long an unconfirmed write outranks a page that contradicts it. Long
// enough to cover a list request issued just before the PATCH (those are the
// slow ones), short enough that a genuine server-side change still wins.
const WRITE_GUARD_MS = 10_000

// A newer shared pin write supersedes older optimistic values in other pin surfaces.
export const $sessionPinWriteIntent = atom<{
  id: string
  connectionId: string | null
  profile: string
  value: boolean
} | null>(null)

function publishUnconfirmed(): void {
  const published = $unconfirmedPinWrites.get()

  if (published.size === unconfirmed.size && [...unconfirmed.keys()].every(id => published.has(id))) {
    return
  }

  $unconfirmedPinWrites.set(new Set(unconfirmed.keys()))
}

function profileFor(pinId: string): null | string | undefined {
  return loadedRowFor(pinId)?.profile
}

/**
 * Whether `row` lives on the gateway the pin set is scoped to.
 *
 * `$pinnedSessionIds` follows `$connection` (setConnection rescopes it), but
 * the loaded slices can hold other gateways' rows: a gateway pick publishes
 * the new connection while the previous one's rows are still painted, and
 * kept gateways pool their rows into the same lists. Another gateway's
 * `pinned` flag says nothing about this gateway's state.db, and a PATCH for it
 * would ride the ambient connection to a backend that never had the row. A
 * row with no `connection_id` belongs to the primary pool (the row stamp never
 * tags `local` or the primary's own rows): `local` for a local primary, else
 * the primary's registry id; a primary with no registry id keeps counting as
 * the active backend's, as before. A descriptor that names no connection falls
 * back to the ambient owner id (the request scope's tag, or `local` for the
 * local pool).
 */
function ownedByPinScope(row: SessionInfo): boolean {
  const primary = $primaryGatewayRoute.get()
  const owner = row.connection_id?.trim() || (primary.mode === 'local' ? 'local' : primary.connectionId?.trim())

  if (!owner) {
    return true
  }

  return owner === ($connection.get()?.connectionId?.trim() || ambientOwnerConnectionId())
}

function loadedSessionRows(): SessionInfo[] {
  return [...$sessions.get(), ...$cronSessions.get(), ...$messagingSessions.get()].filter(ownedByPinScope)
}

/**
 * The row a stored pin id resolves to, across every slice. Same tie-break as
 * `rowsByPinId`: when two profiles share the id, the write must target the
 * row the pull adopted — the active gateway's — or an unpin PATCHes the other
 * profile and the next page re-adopts the pin.
 */
function loadedRowFor(pinId: string): SessionInfo | undefined {
  const rows = loadedSessionRows().filter(row => sessionMatchesStoredId(row, pinId))
  const gateway = normalizeProfileKey($activeGatewayProfile.get())

  return rows.find(row => normalizeProfileKey(row.profile) === gateway) ?? rows[0]
}

/**
 * One authoritative row per durable pin id. Session ids are only unique inside
 * a profile, so the cross-profile list can legitimately hold two rows with the
 * same `sessionPinId` but different `pinned` flags (copied/imported profile
 * databases). Iterating both would pin then unpin the same id in one pass and
 * re-fire `reconcile` forever — the runaway that overflows nanostores'
 * listenerQueue. Collapse to a single row per id, preferring the active
 * gateway's profile (the same tie-break `resolveLoadedRow` uses), so the pull
 * is deterministic and never oscillates.
 */
function rowsByPinId(rows: readonly SessionInfo[]): Map<string, SessionInfo> {
  const byId = new Map<string, SessionInfo>()
  const gateway = normalizeProfileKey($activeGatewayProfile.get())

  for (const row of rows) {
    const pinId = sessionPinId(row)
    const existing = byId.get(pinId)

    if (!existing) {
      byId.set(pinId, row)

      continue
    }

    // Prefer the active gateway's profile; otherwise keep the first seen.
    if (normalizeProfileKey(row.profile) === gateway && normalizeProfileKey(existing.profile) !== gateway) {
      byId.set(pinId, row)
    }
  }

  return byId
}

/**
 * Paint the local intent onto every loaded row for `pinId`, in every slice.
 *
 * Without this the cached row keeps the pre-toggle flag until a page replaces
 * it — and a row kept alive as a survivor (open tile, selection, recently
 * settled, or simply no refresh yet) never is. Once the write guard's cooldown
 * lapsed, the next unrelated slice change read that frozen `pinned: true` as a
 * remote pin and re-listed the chat the user had just unpinned (and the mirror
 * image for a fresh pin). Rows without the flag (backend predating it) are left
 * alone so the pull still has no opinion on them.
 */
function applyRowPinned(pinId: string, pinned: boolean, profile?: null | string, markMatching = false): void {
  // Session ids are only unique per profile; when the write names its owner,
  // leave a same-id twin in another profile carrying its own server flag.
  const owner = profile == null ? null : normalizeProfileKey(profile)

  const patchRows = (rows: SessionInfo[]): SessionInfo[] => {
    let changed = false

    const next = rows.map(row => {
      if (
        typeof row.pinned !== 'boolean' ||
        (row.pinned === pinned && (!markMatching || (row as OptimisticSessionRow)[optimisticPin])) ||
        !sessionMatchesStoredId(row, pinId) ||
        !ownedByPinScope(row) ||
        (owner != null && normalizeProfileKey(row.profile) !== owner)
      ) {
        return row
      }

      changed = true
      const updated: OptimisticSessionRow = { ...row, pinned, [optimisticPin]: true }

      return updated
    })

    return changed ? next : rows
  }

  setSessions(patchRows)
  setCronSessions(patchRows)
  setMessagingSessions(patchRows)
}

/** PATCH the flag, guarding reads against pages that predate the write. */
function writePin(
  id: string,
  pinned: boolean,
  profile?: null | string,
  connectionId?: null | string,
  lineage?: string
): Promise<void> {
  const ownerConnectionId = connectionId?.trim() || $connection.get()?.connectionId?.trim() || ambientOwnerConnectionId() || null
  const resolvedProfile = resolvePinProfile(profile)
  const capturedBackend = pinBackendIdentity(connectionId)
  const capturedLineage = lineage || id
  $sessionPinWriteIntent.set({
    id,
    connectionId: ownerConnectionId,
    profile: resolvedProfile,
    value: pinned
  })
  const guard = { at: Date.now(), value: pinned, inFlight: true }
  unconfirmed.set(id, guard)
  // Mark matching rows too: a stale pre-write row already showing `pinned`
  // (e.g. a fenced pre-unpin row still cached when the user re-pins) is not
  // server confirmation of this new write and must not clear `unconfirmed`.
  applyRowPinned(id, pinned, profile, true)

  const scopeConnectionId = connectionId?.trim() || $connection.get()?.connectionId?.trim() || ''
  const scope = scopeConnectionId
    ? { connectionId: scopeConnectionId, profile: resolvedProfile }
    : profile

  return setSessionPinnedRemote(id, pinned, scope).then(
    () => {
      guard.inFlight = false
      refusedPinWrites.delete(pinRefusalKey(capturedBackend.backend, resolvedProfile, capturedLineage, pinned))
      // Deliberately NOT cleared here: a list request issued before this PATCH
      // can still land after the ack carrying the pre-write value. The guard
      // is released by pullRemotePins when a page confirms the written value,
      // or by the cooldown if none ever does.
    },
    (err: unknown) => {
      // A newer toggle, sidebar settlement, page confirmation or connection
      // reset already retired this write. Never clear its successor's guard
      // or put the old intent back in the retry queue.
      if (unconfirmed.get(id) !== guard) {
        return
      }

      unconfirmed.delete(id)
      const status = pinWriteHttpStatus(err)

      if (isExplicit403PinRefusal(err)) {
        recordPinWriteRefusal({
          backend: capturedBackend.backend,
          baseUrl: capturedBackend.baseUrl,
          identity: capturedBackend.identity,
          intent: pinned,
          lineage: capturedLineage,
          owner: capturedBackend.owner,
          pinId: id,
          profile: resolvedProfile
        })
      }

      // A permission/auth refusal stops automatic replay on unrelated sidebar
      // refreshes for this attempt. Only explicit 403 permission/read-only
      // refusals are cached across resetSessionPinMirror(); 401 auth errors
      // are never cached so token refresh / re-login retries cleanly.
      const refused = status === 401 || status === 403

      if (pinned && !refused) {
        mirrored.delete(id)
        pending.add(id)
      }

      publishUnconfirmed()
    }
  )
}

/**
 * True when an active unconfirmed write for this conversation contradicts
 * `expectedPinned`. A non-optimistic server row with `pinned: true` is NOT
 * authoritative confirmation while an unconfirmed unpin (`value: false`) is
 * still fencing stale pre-unpin list pages.
 */
function hasUnconfirmedContradictingWrite(id: string, row: SessionInfo, expectedPinned: boolean): boolean {
  const now = Date.now()

  for (const key of new Set([id, sessionPinId(row), row.id, ...(row._lineage_ids ?? [])])) {
    const guard = unconfirmed.get(key)

    if (!guard) {
      continue
    }

    if (guard.value !== expectedPinned && (guard.inFlight || now - guard.at < WRITE_GUARD_MS)) {
      return true
    }
  }

  return false
}

/** A stale page cannot override a recent toggle. Only real rows can confirm the write. */
function shouldDeferRemotePin(pinId: string, row: SessionInfo): boolean {
  const key = unconfirmed.has(pinId) ? pinId : row.id
  const guard = unconfirmed.get(key)

  if (!guard) {
    return false
  }

  if (isOptimisticRow(row)) {
    // We painted this row ourselves. Keep the guard until the request settles
    // and the cooldown expires, even if the row has been copied.
    if (!guard.inFlight && Date.now() - guard.at >= WRITE_GUARD_MS) {
      unconfirmed.delete(key)
    }

    return false
  }

  if (guard.value !== row.pinned && Date.now() - guard.at < WRITE_GUARD_MS) {
    return true
  }

  // The server has confirmed the write or the cooldown has elapsed.
  unconfirmed.delete(key)
  return false
}

/**
 * Adopt the server's pin state for every row in the current page.
 *
 * Runs after the push pass so local intent is already fenced (`pending` /
 * `unconfirmed`) by the time the page is read — a fresh local toggle whose
 * PATCH hasn't landed yet must win over the stale row, not be reverted by it
 * (#74570). Remote pins adopted here are marked mirrored before the local set
 * changes, so the re-entrant reconcile doesn't echo them back as a PATCH.
 */
function pullRemotePins(): void {
  const local = new Set($pinnedSessionIds.get())

  for (const row of rowsByPinId(loadedSessionRows()).values()) {
    // A backend without the flag has no opinion; never act on `undefined`.
    if (typeof row.pinned !== 'boolean') {
      continue
    }

    // Pins are keyed on the durable lineage root so they survive compression
    // tip rotation; the row may surface under either identity.
    const pinId = sessionPinId(row)
    const heldLocally = local.has(pinId) || local.has(row.id)

    if (shouldDeferRemotePin(pinId, row)) {
      continue
    }

    // Local intent still waiting on its PATCH (row unresolved when the push
    // pass ran) is also newer than the page — never revert it.
    if (pending.has(pinId) || pending.has(row.id)) {
      continue
    }

    if (row.pinned && !heldLocally) {
      // Mark mirrored and sync lastSeenPinnedIds first: nanostores queues
      // nested atom listeners until the outer listener returns (after
      // `reconciling` flips back to false), so the queued pin listener must
      // recognize this adoption as remote rather than an explicit user toggle.
      mirrored.add(pinId)
      lastSeenPinnedIds.add(pinId)
      pinSession(pinId)
    } else if (!row.pinned && heldLocally) {
      // Same discipline on the way down: forget the mirror and update
      // lastSeenPinnedIds before the queued pin listener runs, or it would
      // re-PATCH pinned=false or misread the remote drop as a user toggle.
      const droppedId = local.has(pinId) ? pinId : row.id
      mirrored.delete(pinId)
      mirrored.delete(row.id)
      lastSeenPinnedIds.delete(droppedId)
      unpinSession(droppedId)
    }
  }
}

// Re-entrancy guard: reconcile() is subscribed to every loaded-session slice
// and $pinnedSessionIds, and pullRemotePins() mutates $pinnedSessionIds (via
// pinSession/unpinSession), which fires reconcile() again synchronously.
// Without this guard, a session whose pin state oscillates — two rows with the
// same durable id but conflicting `pinned` flags, possible when profile
// databases share session ids — drives an unbounded re-entrant loop that
// overflows nanostores' shared listenerQueue and crashes the renderer with
// `RangeError: Invalid array length`.
let reconciling = false

function reconcile(): void {
  if (reconciling) {
    return
  }

  reconciling = true

  try {
    reconcileInner()
  } finally {
    reconciling = false
    // One publish per top-level pass: writePin adds guards and pullRemotePins
    // retires them, and re-entrant calls above returned without touching either.
    publishUnconfirmed()
  }
}

function reconcileInner(): void {
  // Config/session REST is only reachable through the Electron bridge.
  if (!window.hermesDesktop) {
    return
  }

  // Push before pull. The pin listener fires synchronously on a local toggle,
  // so this reconcile runs before the PATCH for that toggle exists anywhere.
  // The push pass below records the intent (`pending`, then `unconfirmed` via
  // writePin) — only then may the pull read the page, where those fences stop
  // the still-stale row from silently reverting the user's action (#74570).
  const current = new Set($pinnedSessionIds.get())

  // Unpinned: anything we were tracking that's no longer in the set.
  for (const id of [...mirrored, ...pending]) {
    if (!current.has(id)) {
      mirrored.delete(id)
      pending.delete(id)
      countLocalToggle(id)

      // Removal owns the durable write; a separate unpin would race its
      // revision snapshot. Archive clears the pin in the same PATCH.
      if (!isSessionRemovalPending(id)) {
        const row = loadedRowFor(id)
        const profile = row?.profile ?? profileFor(id)
        const connectionId = row?.connection_id

        if (!isPinWriteRefused(id, false, row, profile, connectionId)) {
          void writePin(id, false, profile, connectionId, row ? sessionPinId(row) : id)
        }
      }
    }
  }

  // Newly pinned: hold until we can resolve the row (for its profile).
  for (const id of current) {
    if (!mirrored.has(id) && !pending.has(id)) {
      pending.add(id)
      countLocalToggle(id)
    }
  }

  // Flush whatever we can resolve now; unresolved ids (row not loaded yet)
  // retry on the next loaded-session slice change.
  for (const id of [...pending]) {
    const row = loadedRowFor(id)

    if (!row) {
      continue
    }

    pending.delete(id)
    mirrored.add(id)

    // Skip redundant PATCH only when an authoritative server snapshot (never
    // an optimistic local echo, and never a stale pre-unpin row fenced by an
    // unconfirmed contradicting write) already confirms pinned === true.
    if (row.pinned === true && !isOptimisticRow(row) && !hasUnconfirmedContradictingWrite(id, row, true)) {
      clearRefusalForRow(row, true)
      continue
    }

    if (isPinWriteRefused(id, true, row, row.profile, row.connection_id)) {
      continue
    }

    void writePin(id, true, row.profile, row.connection_id, sessionPinId(row))
  }

  pullRemotePins()
}

function handlePinnedSessionIdsChange(): void {
  const nextSet = new Set($pinnedSessionIds.get())

  if (reconciling) {
    lastSeenPinnedIds = nextSet

    return
  }

  if (!isRescopingConnectionScopedStores()) {
    for (const id of nextSet) {
      if (!lastSeenPinnedIds.has(id)) {
        clearRefusalsForExplicitToggle(id, true)
      }
    }

    for (const id of lastSeenPinnedIds) {
      if (!nextSet.has(id)) {
        clearRefusalsForExplicitToggle(id, false)
      }
    }
  }

  lastSeenPinnedIds = nextSet
  reconcile()
}

function handleConnectionChange(): void {
  const connection = $connection.get()

  // A null descriptor is an ordinary disconnect/reconnect blip, not a new
  // backend or identity — keep the current tracking and refusals intact.
  if (!connection) {
    return
  }

  const next = pinBackendIdentity(connection.connectionId)
  const sameBackend = lastSeenConnectionBackend !== null && lastSeenConnectionBackend === next.backend
  const identityChanged = sameBackend && lastSeenConnectionIdentity !== next.identity

  lastSeenConnectionBackend = next.backend
  lastSeenConnectionIdentity = next.identity

  let clearedAnyForBackend = false

  for (const [key, entry] of refusedPinWrites) {
    if (entry.backend === next.backend && entry.identity !== next.identity) {
      refusedPinWrites.delete(key)
      clearedAnyForBackend = true
    }
  }

  // Same backend with a new auth/user identity (re-login, token refresh, or
  // authMode switch): rescoping does not fire on same-backend updates, so drop
  // the previous identity's mirror state and re-reconcile now. Any row whose
  // server snapshot already confirms pinned=true skips PATCH automatically,
  // while previously 401-failed or 403-refused pins retry under the new identity.
  if (identityChanged || (sameBackend && clearedAnyForBackend)) {
    resetSessionPinMirror()
    reconcile()
  }
}

function handleWriteVerdictsChange(): void {
  const next = $sessionWriteVerdicts.get()
  const prev = lastSeenWriteVerdicts

  lastSeenWriteVerdicts = next

  if (!refusedPinWrites.size) {
    return
  }

  const active = pinBackendIdentity()
  const pinnedNow = new Set($pinnedSessionIds.get())
  let shouldReconcile = false

  for (const [verdictKey, writable] of next) {
    if (writable !== true || prev.get(verdictKey) === true) {
      continue
    }

    const parsed = parseSessionControlKey(verdictKey)

    if (!parsed) {
      continue
    }

    const [verdictConnId, verdictProfile, verdictLineage] = parsed

    for (const [refusalKey, entry] of refusedPinWrites) {
      if (entry.profile !== verdictProfile) {
        continue
      }

      if (entry.lineage !== verdictLineage && !entry.pinIds.has(verdictLineage)) {
        continue
      }

      const entryConnId = entry.owner || entry.baseUrl || null
      const connMatches =
        verdictConnId === entryConnId ||
        (verdictConnId !== null && (verdictConnId === entry.owner || verdictConnId === entry.baseUrl))

      if (!connMatches) {
        continue
      }

      refusedPinWrites.delete(refusalKey)

      if (reopenActiveRefusedPins(entry, active.backend, pinnedNow)) {
        shouldReconcile = true
      }
    }
  }

  if (shouldReconcile) {
    reconcile()
  }
}

function handleCronVerdictsChange(): void {
  const next = $cronRunReadOnlyVerdicts.get()
  const prev = lastSeenCronReadOnlyVerdicts

  lastSeenCronReadOnlyVerdicts = next

  if (!refusedPinWrites.size) {
    return
  }

  const active = pinBackendIdentity()
  const pinnedNow = new Set($pinnedSessionIds.get())
  let shouldReconcile = false

  for (const [id, readOnly] of next) {
    if (readOnly !== false || prev.get(id) !== true) {
      continue
    }

    const row = loadedRowFor(id)
    const lineage = row ? sessionPinId(row) : id

    for (const [refusalKey, entry] of refusedPinWrites) {
      if (entry.backend !== active.backend) {
        continue
      }

      if (entry.lineage !== lineage && entry.lineage !== id && !entry.pinIds.has(id)) {
        continue
      }

      refusedPinWrites.delete(refusalKey)

      if (reopenActiveRefusedPins(entry, active.backend, pinnedNow)) {
        shouldReconcile = true
      }
    }
  }

  if (shouldReconcile) {
    reconcile()
  }
}

// Sync once, then re-sync on pin-set and session-list changes. Call once per app.
export function watchSessionPins(): void {
  // A connection rescope repaints $pinnedSessionIds from the new backend's
  // storage scope; the mirrored/pending/unconfirmed bookkeeping describes
  // the PREVIOUS backend and must reset before that reload reconciles.
  syncObserverBaselines()

  onConnectionScopeChange(resetSessionPinMirror)
  // Sync `lastSeenPinnedIds` synchronously after rescope reloads `$pinnedSessionIds`
  // so deferred listeners flushed when an enclosing nanostores `batch()` exits
  // (e.g. profile.ts gateway switches) never misread the reloaded pins as user toggles.
  onConnectionScopeReloaded(reloaded => {
    if (reloaded.has($pinnedSessionIds)) {
      lastSeenPinnedIds = new Set($pinnedSessionIds.get())
    }
  })
  reconcile()
  $pinnedSessionIds.listen(handlePinnedSessionIdsChange)
  $connection.listen(handleConnectionChange)
  $sessionWriteVerdicts.listen(handleWriteVerdictsChange)
  $cronRunReadOnlyVerdicts.listen(handleCronVerdictsChange)
  $sessions.listen(reconcile)
  $cronSessions.listen(reconcile)
  $messagingSessions.listen(reconcile)
}

/**
 * Forget what we've mirrored, because the backend we mirrored it TO is gone.
 *
 * `mirrored` / `pending` / `unconfirmed` all mean "relative to the gateway we
 * are talking to". After a soft switch the next backend has its own state.db
 * and has never seen these pins, but `mirrored` would report them as already
 * pushed and suppress the PATCHes — so the user's pins silently fail to reach
 * the new gateway (and its auto-archive sweep is free to hide them). Dropping
 * the bookkeeping makes the next reconcile re-assert the whole set, which is
 * the same path that migrates pre-existing pins at boot.
 */
export function resetSessionPinMirror(): void {
  mirrored.clear()
  pending.clear()
  unconfirmed.clear()
  publishUnconfirmed()
}

/** @internal Clear module-global 403 refusal cache and observer baselines between tests. */
export function _resetSessionPinRefusalsForTests(): void {
  refusedPinWrites.clear()
  syncObserverBaselines()
}

/**
 * Forget one id's sync bookkeeping. The dead-session prune calls this before
 * unpinning a pin whose session is gone, so the reconcile listener (fired
 * synchronously by `unpinSession`) doesn't re-PATCH the dead id — which would
 * produce exactly the 404 the prune exists to remove.
 */
export function forgetPinSyncState(id: string): void {
  mirrored.delete(id)
  pending.delete(id)
  unconfirmed.delete(id)

  const row = loadedRowFor(id)
  const lineage = row ? sessionPinId(row) : id
  const { backend } = pinBackendIdentity(row?.connection_id)

  for (const [key, entry] of refusedPinWrites) {
    if (entry.backend === backend && (entry.lineage === lineage || entry.lineage === id || entry.pinIds.has(id))) {
      refusedPinWrites.delete(key)
    }
  }
}

/**
 * A pin or unpin written outside this module (the Portal sidebar PATCHes the
 * row itself) has reached the backend. Record it the way writePin records its
 * own writes, minus the PATCH: a guard fences a loaded row or a late page that
 * still carries the old value, loaded rows are repainted, and the local pin set
 * follows. Left behind there, an unpinned chat's id whose row is not loaded
 * stays `pending`, and the push pass re-PATCHes it pinned=true as soon as the
 * row loads, so an older chat unpinned in the sidebar came back to Pinned.
 *
 * Only for a row on the gateway the pin set is scoped to, and, since pins omit
 * the profile, not when the id resolves to a same-id chat in another profile.
 * The caller skips a write a newer local toggle superseded.
 */
export function settleRemotePinWrite(row: SessionInfo, pinned: boolean): void {
  if (!ownedByPinScope(row)) {
    return
  }

  const pinId = sessionPinId(row)
  const profile = normalizeProfileKey(row.profile)
  // Pins omit the profile: an id that resolves to a same-id chat in another
  // profile is that chat's pin, not this one's.
  const ownedHere = (id: string) => {
    const resolved = loadedRowFor(id)

    return !resolved || normalizeProfileKey(resolved.profile) === profile
  }

  if (!ownedHere(pinId)) {
    return
  }

  // Every held id this conversation resolves to: the header can hold an older
  // tip of the lineage, not just its root or the current id.
  const held = $pinnedSessionIds
    .get()
    .filter(candidate => sessionMatchesStoredId(row, candidate) && ownedHere(candidate))
  const ids = held.length ? held : [pinId]

  clearRefusalForRow(row)

  // One reconcile, after every change here: a pass that saw half of it (a
  // still-held id no longer pending, say) would PATCH pinned=true.
  batch(() => {
    // The pull looks a guard up by the row's root or current id, so the root
    // is guarded too when only an older tip is held.
    for (const id of new Set([...ids, pinId])) {
      pending.delete(id)
      unconfirmed.set(id, { at: Date.now(), value: pinned })
    }

    // Loaded rows already showing the value are marked too: a row cached
    // before this write is no confirmation of it, so only a later real page
    // releases the guard.
    applyRowPinned(pinId, pinned, row.profile, true)

    // The mirror matches what the backend now has, so the push pass sends
    // nothing, now or once the row loads.
    for (const id of ids) {
      if (pinned) {
        mirrored.add(id)
      } else {
        mirrored.delete(id)
      }
    }

    if (pinned && !held.length) {
      lastSeenPinnedIds.add(pinId)
      pinSession(pinId)
    } else if (!pinned) {
      held.forEach(id => {
        lastSeenPinnedIds.delete(id)
        unpinSession(id)
      })
    }
  })
  publishUnconfirmed()
}
