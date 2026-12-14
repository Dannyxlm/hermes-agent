import { ambientOwnerConnectionId } from '@/api/client'
import { normalizeProfileKey } from '@/store/profile'
import { captureSessionControlScope, type SessionControlScope } from '@/store/session-control-scope'
import type { SessionOwnerScope } from '@/store/session-request-router'
import { knownOwnerForSession } from '@/store/session-states'

/**
 * Single-flight guard for `session.resume`, keyed by connection + backend profile + stored id.
 *
 * After sleep/wake or a reconnect, many independent surfaces discover the same
 * dead runtime at once — submit recovery, slash/rewind recovery, tile resumes,
 * the route resolver — and each used to fire its own `session.resume` for the
 * same durable conversation. The gateway happily mints a runtime per call and
 * the losers become orphans for the reaper (#91276 storm).
 *
 * Module-level so EVERY call site in the window shares one in-flight promise
 * per owner and stored id, no matter which hook instance it lives in. All participating
 * callers resolve to a `session.resume`-shaped response (an object carrying
 * `session_id`); joiners receive whatever the winning call returns.
 *
 * Multiplexed connections serve several independent state databases. A route
 * alias shares its target profile's flight. Two targets with the same stored
 * id must never adopt one another's response. Capture before any request can
 * yield, including the request that discovers a stale runtime.
 */
export function captureResumeScope(storedId: string, owner?: SessionOwnerScope): SessionControlScope {
  const scope = captureSessionControlScope(storedId, owner)

  return { ...scope, connectionId: scope.connectionId ?? ambientOwnerConnectionId() ?? null }
}

function resumeKey(storedId: string, scope: SessionControlScope) {
  return JSON.stringify([scope.connectionId, scope.profile, storedId])
}

/** Capture the source before the request that may discover a dead runtime.
 * An ambient profile is only a fallback, not a proven owner. */
export function captureResumeTarget(storedId: string, owner: SessionOwnerScope = knownOwnerForSession(storedId)) {
  const scope = captureResumeScope(storedId, owner)

  return { scope, profile: owner ? scope.profile : undefined }
}

/** Resolve a miss before consulting either cache. A REST probe can find a
 * different profile or an exact registry route. A bare profile must keep
 * the original source even if the active gateway moved during the probe. */
export async function resolveResumeTarget(
  storedId: string,
  captured: ReturnType<typeof captureResumeTarget>,
  lookup?: (storedId: string) => Promise<SessionOwnerScope>
) {
  if (captured.profile) {
    return captured
  }

  // Lazy to avoid a module initialization cycle with the foreground resume path.
  const resolveOwner = lookup ?? (await import('../use-session-actions/utils')).resolveSessionOwner
  const owner = await resolveOwner(storedId)

  if (!owner) {
    return captured
  }

  const scope = typeof owner === 'string'
    ? { ...captured.scope, profile: normalizeProfileKey(owner) }
    : captureResumeScope(storedId, owner)

  return { scope, profile: scope.profile }
}

interface SessionResumeFlight {
  includesMessages: boolean
  promise: Promise<unknown>
}

const _inFlightResumeByStoredSessionId = new Map<string, SessionResumeFlight>()

export function singleFlightSessionResume<T>(
  storedSessionId: string,
  run: () => Promise<T>,
  options?: { requiresMessages?: boolean; scope?: SessionOwnerScope; controlScope?: SessionControlScope }
): Promise<T> {
  const flightKey = resumeKey(storedSessionId, options?.controlScope ?? captureResumeScope(storedSessionId, options?.scope))
  const existing = _inFlightResumeByStoredSessionId.get(flightKey)

  if (existing && (!options?.requiresMessages || existing.includesMessages)) {
    return existing.promise as Promise<T>
  }

  // Promise.resolve().then(run) tolerates run() being synchronous, returning a
  // bare value, or throwing synchronously (test doubles and legacy callers do
  // all three) — a raw run().finally() would crash on a non-promise return.
  // A message-bearing caller cannot join an omitted-message flight. Queue one
  // follow-up behind it instead: this preserves same-session ordering while
  // still letting all later callers join the stronger queued snapshot.
  const ready = existing ? existing.promise.then(() => undefined, () => undefined) : Promise.resolve()

  const promise = ready
    .then(run)
    .finally(() => {
      if (_inFlightResumeByStoredSessionId.get(flightKey) === flight) {
        _inFlightResumeByStoredSessionId.delete(flightKey)
      }
    })

  const flight: SessionResumeFlight = {
    includesMessages: options?.requiresMessages === true,
    promise
  }

  _inFlightResumeByStoredSessionId.set(flightKey, flight)

  return promise
}

/**
 * Adopt-or-reuse cache for recovered runtimes a drift-abort walked away from.
 *
 * A recovery resume can succeed while the caller's drift check says the user
 * moved on (SessionRecoveryAborted). The freshly-minted runtime is REAL and
 * registered on the gateway; abandoning the id client-side strands it for the
 * orphan reaper AND makes the next action for the same stored session mint yet
 * another runtime. When adoption (rebinding the caller's runtime ref via
 * onRecovered/onRuntimeRecovered) is wrong — the user is elsewhere — record it
 * here so the next resume-shaped action reuses it instead of re-minting.
 */
const _recoveredRuntimeByStoredSessionId = new Map<string, string>()

export function registerRecoveredRuntime(
  storedSessionId: string,
  runtimeId: string,
  scope = captureResumeScope(storedSessionId)
): void {
  if (storedSessionId && runtimeId) {
    _recoveredRuntimeByStoredSessionId.set(resumeKey(storedSessionId, scope), runtimeId)
  }
}

/**
 * Consume a previously-abandoned recovered runtime for this stored session.
 * Take-semantics: the entry is removed so a dead cached id can only cost one
 * bounded retry, never a loop. `deadRuntimeId` skips (and drops) the entry
 * when the caller already knows that exact runtime is dead.
 */
export function takeRecoveredRuntime(
  storedSessionId: string,
  deadRuntimeId?: null | string,
  scope = captureResumeScope(storedSessionId)
): string | undefined {
  const key = resumeKey(storedSessionId, scope)
  const cached = _recoveredRuntimeByStoredSessionId.get(key)

  if (cached === undefined) {
    return undefined
  }

  _recoveredRuntimeByStoredSessionId.delete(key)

  return deadRuntimeId && cached === deadRuntimeId ? undefined : cached
}

/** Test seam: reset all module-level single-flight/recovery state. */
export function clearSingleFlightSessionResumeState(): void {
  _inFlightResumeByStoredSessionId.clear()
  _recoveredRuntimeByStoredSessionId.clear()
}
