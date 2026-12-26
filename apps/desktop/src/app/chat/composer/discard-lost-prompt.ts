import type { GatewayRequest } from '@/app/session/hooks/use-prompt-actions/utils'
import { getQueuedPrompts, ownerHoldsQueueOf, queueCardForDraft, type QueuedPromptEntry, queueDraftKey, queueParkVersion, unparkQueuedPrompts } from '@/store/composer-queue'
import { observedUnknownMatches, reconcileBlockingUnknown, retireObservedUnknown } from '@/store/pending-submissions'
import { type ReplyTarget, replyToWire } from '@/store/reply-target'
import { captureSessionControlScope, sessionControlKey, sessionControlOwnerKey, type SessionControlScope } from '@/store/session-control-scope'
import { requestForOwnedSession } from '@/store/session-states'

function currentLostPrompt(
  queueSessionKey: string,
  admissionId: string,
  owner: string | null,
  expectedEntry?: QueuedPromptEntry
) {
  const candidates = getQueuedPrompts(queueSessionKey).filter(row => row.id === admissionId)
  const entry = candidates.find(row => row.serverStatus === 'unknown' && queueCardForDraft(row, owner) &&
    observedUnknownMatches(queueSessionKey, row))

  // Protocol callers may have no card. A click must still match the exact
  // owner and execution displayed when that card was rendered.
  if (!owner || (candidates.length && !entry) || (expectedEntry && (
    !entry || expectedEntry.id !== admissionId || !queueCardForDraft(expectedEntry, owner) ||
    expectedEntry.serverExecutionGeneration !== entry.serverExecutionGeneration))) {
    throw new Error('Queue owner or generation changed. Refresh the session.')
  }
  return entry
}

export async function discardLostPrompt(
  sessionId: string | null | undefined,
  queueSessionKey: string,
  admissionId: string,
  request: GatewayRequest,
  executionGeneration?: number,
  expectedEntry?: QueuedPromptEntry
): Promise<unknown> {
  const owner = queueDraftKey(queueSessionKey, sessionId)
  const entry = currentLostPrompt(queueSessionKey, admissionId, owner, expectedEntry)
  const scope = captureSessionControlScope(queueSessionKey)

  if (expectedEntry?.observedUnknown && (!entry?.observedUnknown ||
      sessionControlOwnerKey(expectedEntry.observedUnknown.scope) !== sessionControlOwnerKey(scope))) { throw new Error('Observed barrier no longer served; refresh the session') }

  if (entry?.observedUnknown && (!observedUnknownMatches(queueSessionKey, entry) ||
      executionGeneration !== entry.serverExecutionGeneration || !entry.serverControls?.includes('resolve_unknown'))) {
    throw new Error('Observed barrier owner or generation changed; refresh the session')
  }

  if (entry?.observedUnknown && !sessionId) { throw new Error('Runtime session unavailable; resume before Discard') }
  const targetSessionId = sessionId ?? queueSessionKey

  // The owning socket's canonical protocol supplies the UNKNOWN admission's
  // generation. The current live execution generation may already be newer.
  const result = await requestForOwnedSession(queueSessionKey, request, 'prompt.resolve_unknown', {
    session_id: targetSessionId,
    admission_id: admissionId,
    ...(executionGeneration !== undefined ? { execution_generation: executionGeneration } : {})
  })

  if (entry?.observedUnknown && retireObservedUnknown(queueSessionKey, entry, result) &&
      queueDraftKey(queueSessionKey, sessionId) === owner &&
      sessionControlOwnerKey(scope) === sessionControlOwnerKey(captureSessionControlScope(queueSessionKey))) {
    await refreshUnknownBarriers(targetSessionId, queueSessionKey, request, scope)
  }

  return result
}

/** The producer returns only the earliest barrier. Never drain or replay after acknowledgement. */
async function refreshUnknownBarriers(sessionId: string, queueSessionKey: string, request: GatewayRequest, scope: SessionControlScope): Promise<void> {
  const info = await requestForOwnedSession(queueSessionKey, request, 'session.info', { session_id: sessionId })

  if (info && typeof info === 'object' && 'stored_session_id' in info && typeof info.stored_session_id === 'string' &&
      sessionControlKey(info.stored_session_id, scope) === sessionControlKey(queueSessionKey, scope) && 'blocking_unknown' in info) {
    reconcileBlockingUnknown(queueSessionKey, info.blocking_unknown, scope)
  }
}

/** Read the retained forwarded admission. The bridge publishes its refreshed pending projection. */
export async function refreshPendingPrompt(
  sessionId: string | null | undefined, queueSessionKey: string, admissionId: string, request: GatewayRequest
): Promise<unknown> {
  const scope = captureSessionControlScope(queueSessionKey)

  const result = await requestForOwnedSession(queueSessionKey, request, 'prompt.receipt', {
    session_id: sessionId ?? queueSessionKey, admission_id: admissionId
  })

  if (result && typeof result === 'object' && 'admission_id' in result && result.admission_id === admissionId) {
    reconcileBlockingUnknown(queueSessionKey, [result], scope, undefined, false)
  }

  return result
}

/** Stop the exact forwarded execution observed on this card, never a successor. */
export function interruptForwardedPrompt(
  sessionId: string | null | undefined, queueSessionKey: string, admissionId: string,
  executionGeneration: number, request: GatewayRequest
): Promise<unknown> {
  return requestForOwnedSession(queueSessionKey, request, 'session.interrupt', {
    session_id: sessionId ?? queueSessionKey, admission_id: admissionId, execution_generation: executionGeneration
  })
}

/** Release the queued rows a Stop held on the owner (`session.interrupt` `hold_queue`): the FIFO
 *  runs again. Its pending fanout repaints every window's panel as not paused. */
export async function resumeHeldQueue(
  sessionId: string | null | undefined,
  queueSessionKey: string,
  request: GatewayRequest
): Promise<unknown> {
  return requestForOwnedSession(queueSessionKey, request, 'prompt.resume_queue', {
    session_id: sessionId ?? queueSessionKey
  })
}

/** Resume a parked queue. An owner that holds the queue (a Stop's `hold_queue`) releases it first:
 *  until it has, the panel stays parked, so a refused release leaves Resume there to retry. */
export async function resumeParkedQueue(
  sessionId: string | null | undefined,
  queueSessionKey: string,
  request: GatewayRequest | undefined
): Promise<void> {
  const owner = queueDraftKey(queueSessionKey, sessionId)
  if (!owner) { throw new Error('Queue owner changed; refresh the session') }

  const resumeVersion = queueParkVersion(owner)
  if (request && ownerHoldsQueueOf(queueSessionKey)) {
    await resumeHeldQueue(sessionId, queueSessionKey, request)
  }

  unparkQueuedPrompts(queueSessionKey, owner, resumeVersion)
}

/** Withdraw a server-queued admission. The authority settles every waiter and its pending fanout
 *  retires the card; a row that started meanwhile is stopped in the same RPC (no follow-up
 *  session.interrupt needed). Same owner routing as discardLostPrompt. */
export async function cancelQueuedPrompt(
  sessionId: string | null | undefined,
  queueSessionKey: string,
  admissionId: string,
  request: GatewayRequest
): Promise<unknown> {
  return requestForOwnedSession(queueSessionKey, request, 'prompt.cancel', {
    session_id: sessionId ?? queueSessionKey,
    admission_id: admissionId
  })
}

/** Deliver a server-queued admission as a steer into the running turn. The authority consumes the
 *  admission (it never also runs) and its pending fanout retires the card; a refusal
 *  (admission_started, session_idle) leaves it queued. */
export async function steerQueuedPrompt(
  sessionId: string | null | undefined,
  queueSessionKey: string,
  admissionId: string,
  request: GatewayRequest
): Promise<unknown> {
  return requestForOwnedSession(queueSessionKey, request, 'prompt.steer_queued', {
    session_id: sessionId ?? queueSessionKey,
    admission_id: admissionId
  })
}

/** Replace a server-queued admission with edited text: the authority cancels it and admits the
 *  edit as a new admission at the back of the FIFO, in one write. `submissionId` is the edit's
 *  identity: a retry of an unconfirmed save reuses it, and the owner replays a committed one. */
export async function replaceQueuedPrompt(
  sessionId: string | null | undefined,
  queueSessionKey: string,
  admissionId: string,
  text: string,
  submissionId: string,
  request: GatewayRequest,
  replyTo?: ReplyTarget
): Promise<unknown> {
  return requestForOwnedSession(queueSessionKey, request, 'prompt.replace_queued', {
    session_id: sessionId ?? queueSessionKey,
    admission_id: admissionId,
    submission_id: submissionId,
    text,
    // The owner keeps a quote the edit omits; send this one only when the composer holds it.
    ...(replyTo ? { reply_to: replyToWire(replyTo) } : {})
  })
}
