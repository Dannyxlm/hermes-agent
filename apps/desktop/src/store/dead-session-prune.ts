/**
 * Prune renderer-stored session references whose sessions no longer exist on
 * the backend.
 *
 * Pins (`hermes.desktop.pinnedSessions`), composer drafts
 * (`hermes:composer-drafts:v4`, mirrored to v3), queued prompts
 * (`hermes.desktop.composerQueue.v1`) and interrupted sends
 * (`hermes:composer-outbox:v1:*`) are keyed by session id and re-asserted
 * or probed at boot. When a session is removed from state.db (retention purge,
 * manual delete, another surface pruning it), those keys go stale: nothing
 * ever drops them, so every boot re-requests the dead ids and the gateway
 * answers `404 {"detail":"Session not found"}` once per stale reference,
 * forever.
 *
 * This module sweeps for dead ids after the sidebar list has spoken. A session
 * is declared dead ONLY when by-id probes miss every known profile and the
 * connection inventory is covered (an exact owner, or only one source).
 * Profile-only misses cannot rule out an unlisted Family worker on another
 * registry source after restart. Any non-404 probe failure is inconclusive:
 * the id is deferred to a later pass instead of being dropped.
 */

import { getSession } from '@/hermes'
import { mapPool } from '@/lib/pool'
import { clearSessionDraft, isFreshDraftScope, stashedDraftScopes } from '@/store/composer'
import { draftAddress, draftStorageKey } from '@/store/composer-draft-owner'
import { dropInterruptedSends, interruptedSendScopes } from '@/store/composer-outbox'
import { $queuedPromptsBySession, clearQueuedPrompts } from '@/store/composer-queue'
import { $connectionsRegistry, hasRegistryTopology } from '@/store/connection-registry-state'
import { $pinnedSessionIds, unpinSession } from '@/store/layout'
import { $activeGatewayProfile, $profiles, normalizeProfileKey } from '@/store/profile'
import { $sessions, ownerLookupSessionRows, sessionMatchesStoredId } from '@/store/session'
import { isSessionOwnerRoute } from '@/store/session-request-router'
import { knownOwnerForSession } from '@/store/session-states'

import { forgetPinSyncState } from './session-pin-sync'

const SWEEP_CONCURRENCY = 2
const AUTO_SAME_CANDIDATES_COOLDOWN_MS = 30_000
// After the first list payload, let boot settle (pin reconcile, resume probes)
// before probing; later list changes re-sweep debounced.
const FIRST_PASS_DELAY_MS = 2_000
const RERUN_DELAY_MS = 5_000
// How long an 'alive' verdict is trusted. Without expiry, a session deleted
// mid-session would stay cached alive until the next app restart — re-creating
// exactly the boot 404s this prune exists to remove. With expiry, a later
// sweep re-probes and heals it within one TTL.
const ALIVE_TTL_MS = 10 * 60_000
// How long a multi-source uncovered verdict is cached so sidebar refreshes do
// not re-sweep an unprunable id every few seconds.
const UNKNOWN_TTL_MS = 15 * 60_000

// Ids verified ALIVE this app session, id -> verdict expiry timestamp — later
// sweeps skip re-probing ids whose verdict is still fresh.
const alive = new Map<string, number>()
// Ids whose multi-connection topology prevents proving 'dead', id -> retry at.
const unknown = new Map<string, number>()
// Ids currently mid-probe, so overlapping sweeps don't double-probe.
const inFlight = new Set<string>()

let listLoaded = false
let lastAutoSweepAt = 0
let lastAutoCandidateKey = ''
// Bumped by resetDeadSessionPrune: in-flight probes from a pre-reset sweep
// must not write verdicts (alive cache, drops) that belong to the OLD backend.
let epoch = 0
// Debounce deadline, clamped to the EARLIEST change since the last pass: a
// busy list that keeps changing must not starve the sweep indefinitely.
let sweepDueAt = 0
let sweepTimer: ReturnType<typeof setTimeout> | undefined

type Verdict = 'alive' | 'dead' | 'uncovered' | 'unknown'

function isNotFoundError(error: unknown): boolean {
  return /session not found/i.test(error instanceof Error ? error.message : String(error))
}

function isMultiSourceUncovered(id: string): boolean {
  const owner = knownOwnerForSession(id)
  const exactConnection = isSessionOwnerRoute(owner) && Boolean(owner.connectionId.trim())
  const registry = $connectionsRegistry.get()

  return !exactConnection && hasRegistryTopology() && (!registry || registry.connections.length !== 1)
}

// A stored draft may belong to a different gateway, Webapp mount or profile.
// Do not even probe an opaque storage key. Require an independent, exact
// owner before trusting a 404 for a tagged draft, including after the await.
function probeAddress(key: string) {
  const address = draftAddress(key)
  if (!address?.owner) {
    return address
  }

  const owner = knownOwnerForSession(address.sessionId)

  return isSessionOwnerRoute(owner) && owner.connectionId && draftStorageKey(address.sessionId, owner) === key
    ? address
    : null
}

/**
 * A stored id is dead only if a by-id lookup 404s on the active profile AND on
 * every named profile. The active-scope probe covers single-profile installs;
 * named-profile probes rule out sessions living on another profile.
 *
 * Completeness assumption: `$profiles` is the same profile list the UI uses to
 * route and resolve sessions (resolveStoredSession, the picker). A session on
 * a profile the app does not know about is unreachable in the UI — it cannot
 * be opened, pinned, or drafted — so ids stored locally always reference a
 * listed profile. When the list is EMPTY (not yet loaded) nothing is declared
 * dead: another profile we can't rule out might own the id.
 */
async function sessionVerdict(id: string, sweepEpoch: number): Promise<Verdict> {
  const activeKey = normalizeProfileKey($activeGatewayProfile.get())

  // No known profiles → another profile we can't rule out might own the id.
  // Skip the probe entirely; there is nothing to gain from a lone unscoped hit.
  if ($profiles.get().length === 0) {
    return 'unknown'
  }

  const address = probeAddress(id)
  if (!address) {
    return 'unknown'
  }

  if (address.owner) {
    try {
      await getSession(address.sessionId, address.owner)

      return 'alive'
    } catch (error) {
      return isNotFoundError(error) ? 'dead' : 'unknown'
    }
  }

  // Without an exact connection on a multi-source registry, profile-only 404s on
  // the active connection can never prove 'dead' — skip the per-profile fan-out.
  if (isMultiSourceUncovered(id)) {
    return 'uncovered'
  }

  try {
    await getSession(id)

    return 'alive'
  } catch (error) {
    if (!isNotFoundError(error)) {
      return 'unknown'
    }
  }

  const knownProfiles = [...new Set($profiles.get().map(profile => normalizeProfileKey(profile.name)))]

  // Without the profile list we can't rule out another profile — defer rather
  // than risk pruning a session that lives elsewhere.
  const otherProfiles = knownProfiles.filter(key => key !== activeKey)

  if (knownProfiles.length === 0) {
    return 'unknown'
  }

  for (const profile of otherProfiles) {
    if (epoch !== sweepEpoch) {
      return 'unknown'
    }

    try {
      await getSession(id, profile)

      return 'alive'
    } catch (error) {
      if (!isNotFoundError(error)) {
        return 'unknown'
      }
    }
  }

  if (isMultiSourceUncovered(id)) {
    return 'uncovered'
  }

  return 'dead'
}

/** Stored ids no loaded sidebar row covers — the only ids that can be dead. */
function collectCandidates(): string[] {
  const rows = ownerLookupSessionRows()
  const covered = new Set<string>()

  for (const row of rows) {
    if (row.id) {
      covered.add(row.id)
    }

    if (row._lineage_root_id) {
      covered.add(row._lineage_root_id)
    }

    for (const lineageId of row._lineage_ids ?? []) {
      if (lineageId) {
        covered.add(lineageId)
      }
    }
  }

  const candidates = new Set<string>()

  for (const id of $pinnedSessionIds.get()) {
    if (!covered.has(id)) {
      candidates.add(id)
    }
  }

  const addDraft = (scope: string) => {
    const address = probeAddress(scope)
    if (address && !covered.has(address.sessionId) && !isFreshDraftScope(address.sessionId)) {
      candidates.add(scope)
    }
  }

  stashedDraftScopes().forEach(addDraft)

  // A new chat's queue is keyed by its fresh draft scope, never a session id (its first message
  // waits there while the profile's backend restarts).
  for (const key of Object.keys($queuedPromptsBySession.get())) {
    if (!covered.has(key) && !isFreshDraftScope(key)) {
      candidates.add(key)
    }
  }

  // Fresh-chat keys are never session references (they expire with the outbox entry instead).
  interruptedSendScopes().forEach(addDraft)

  const now = Date.now()

  return [...candidates].filter(id => {
    const expiresAt = alive.get(id)

    if (expiresAt !== undefined && now < expiresAt) {
      return false
    }

    const unknownUntil = unknown.get(id)

    if (unknownUntil !== undefined && now < unknownUntil) {
      if (isMultiSourceUncovered(id)) {
        return false
      }

      unknown.delete(id)
    }

    return !inFlight.has(id)
  })
}

function dropDeadId(id: string): void {
  // Cheap re-verification before destructive drops: if a row for this id
  // appeared while the probe was in flight (a session resurrected or a slow
  // page landed), the id is no longer dead — keep every entry.
  const address = probeAddress(id)
  if (!address || ownerLookupSessionRows().some(row => sessionMatchesStoredId(row, address.sessionId))) {
    return
  }

  // Forget the pin's sync bookkeeping BEFORE unpinning: the reconcile listener
  // fires synchronously on unpin, and with the id still tracked it would
  // re-PATCH the dead id (a fresh 404 on every boot — the noise we're removing).
  if ($pinnedSessionIds.get().includes(id)) {
    forgetPinSyncState(id)
    unpinSession(id)
  }

  // No-ops for surfaces that don't hold the id — the guards also skip the
  // localStorage write a no-op clear would still perform.
  if (stashedDraftScopes().includes(id)) {
    clearSessionDraft(id)
  }

  if ($queuedPromptsBySession.get()[id]?.length) {
    clearQueuedPrompts(id, { verifiedDead: true })
  }

  dropInterruptedSends(id)
}

async function sweepOnce(requireLoaded = true): Promise<void> {
  if (requireLoaded && !listLoaded) {
    return
  }

  if (typeof window === 'undefined' || !window.hermesDesktop) {
    return
  }

  const sweepEpoch = epoch
  const candidates = collectCandidates()

  if (candidates.length === 0) {
    return
  }

  if (requireLoaded) {
    const candidateKey = [...candidates].sort().join(' ')
    const now = Date.now()

    if (
      candidateKey === lastAutoCandidateKey &&
      now - lastAutoSweepAt < AUTO_SAME_CANDIDATES_COOLDOWN_MS
    ) {
      return
    }

    lastAutoCandidateKey = candidateKey
    lastAutoSweepAt = now
  }

  for (const id of candidates) {
    inFlight.add(id)
  }

  try {
    await mapPool(candidates, SWEEP_CONCURRENCY, async id => {
      if (epoch !== sweepEpoch) {
        return
      }

      const verdict = await sessionVerdict(id, sweepEpoch)

      // A gateway switch (reset) while this probe was in flight invalidates
      // the verdict — it is about the backend we measured, not the live one.
      if (epoch !== sweepEpoch) {
        return
      }

      if (verdict === 'alive') {
        unknown.delete(id)
        alive.set(id, Date.now() + ALIVE_TTL_MS)
      } else if (verdict === 'uncovered') {
        unknown.set(id, Date.now() + UNKNOWN_TTL_MS)
      } else if (verdict === 'dead') {
        unknown.delete(id)
        dropDeadId(id)
      }
      // 'unknown' — transient failure or unloaded profiles; a later sweep retries it.
    })
  } finally {
    for (const id of candidates) {
      inFlight.delete(id)
    }
  }
}

/** Run one prune pass now. Test-only hook — production never calls it. */
export function __runDeadSessionPrunePass(): Promise<void> {
  // Bypass the list-loaded gate WITHOUT mutating `listLoaded` (a mutation
  // here would leak into the watcher's first-payload timing).
  return sweepOnce(false)
}

/**
 * Sweep after the first sidebar payload, then re-sweep (debounced) whenever
 * the list changes — a purge while the app is running heals within one pass.
 * Call once per app, next to `watchSessionPins`. Returns the store unsubscribe
 * (used by tests).
 */
export function watchDeadSessionPrune(): () => void {
  return $sessions.listen(() => {
    const firstPayload = !listLoaded
    listLoaded = true

    const delay = firstPayload ? FIRST_PASS_DELAY_MS : RERUN_DELAY_MS

    // Clamp to the EARLIEST change since the last pass: constant list churn
    // must delay the sweep, not starve it.
    const dueAt = Date.now() + delay
    const nextDueAt = sweepTimer ? Math.min(sweepDueAt, dueAt) : dueAt

    if (sweepTimer && nextDueAt !== sweepDueAt) {
      clearTimeout(sweepTimer)
      sweepTimer = undefined
    }

    sweepDueAt = nextDueAt

    // Exactly one timer at a time: a churn that doesn't move the deadline
    // keeps the existing timer instead of stacking a second one.
    if (!sweepTimer) {
      sweepTimer = setTimeout(
        () => {
          sweepDueAt = 0
          sweepTimer = undefined
          void sweepOnce()
        },
        Math.max(0, nextDueAt - Date.now())
      )
    }
  })
}

/**
 * Forget probe results, because the backend they were measured against is
 * gone. `alive` means "alive on the gateway we probed"; a switched gateway has
 * its own state.db and must be re-probed from scratch.
 */
export function resetDeadSessionPrune(): void {
  epoch += 1
  alive.clear()
  unknown.clear()
  inFlight.clear()
  listLoaded = false
  lastAutoSweepAt = 0
  lastAutoCandidateKey = ''

  if (sweepTimer) {
    clearTimeout(sweepTimer)
    sweepTimer = undefined
  }

  sweepDueAt = 0
}
