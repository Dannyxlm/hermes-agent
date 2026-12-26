import type { ReactNode } from 'react'

import type { HermesGateway } from '@/hermes'
import type { Translations } from '@/i18n'
import { useStoresSelector } from '@/lib/use-session-slice'
import { queueCardForDraft, type QueuedPromptEntry, queueDraftKey, removeQueuedPrompt } from '@/store/composer-queue'
import { type NotificationKind, notify, notifyError } from '@/store/notifications'
import { observedUnknownMatches } from '@/store/pending-submissions'
import { $activeSessionId, $selectedStoredSessionId } from '@/store/session'
import { $sessionStates, $sessionTiles, storedSessionIdForRuntimeId } from '@/store/session-states'

import type { QueueEditState } from './composer-utils'
import { DetachedWorkerPause } from './detached-worker-pause'
import {
  cancelQueuedPrompt,
  discardLostPrompt,
  interruptForwardedPrompt,
  refreshPendingPrompt,
  resumeParkedQueue
} from './discard-lost-prompt'
import { type LostSteerOutcome, steerQueuedPromptReconciled } from './lost-steer-receipt'
import { QueuePanel, type QueueRecovery } from './queue-panel'

/** The notice for a Steer whose acknowledgement was lost and whose turn then ended. It reports
 *  delivery only: whether the correction changed anything is for the user to check. A message the
 *  queue ran as its own turn was delivered, so its notice never invites sending it again. */
function lostSteerNotice(t: Translations, outcome: Exclude<LostSteerOutcome, 'steered'>) {
  const c = t.composer

  const notices: Record<typeof outcome, { kind: NotificationKind; message: string; title: string }> = {
    consumed: { kind: 'warning', title: c.steerAnsweredTitle, message: c.steerAnsweredBody },
    needs_confirmation: { kind: 'warning', title: c.steerUnansweredTitle, message: c.steerUnansweredBody },
    ran_separately: { kind: 'info', title: c.steerRanSeparatelyTitle, message: c.steerRanSeparatelyBody },
    ran_separately_failed: {
      kind: 'warning',
      title: c.steerRanSeparatelyFailedTitle,
      message: c.steerRanSeparatelyFailedBody
    },
    unknown: { kind: 'warning', title: c.steerUnknownTitle, message: c.steerUnknownBody }
  }

  return notices[outcome]
}

export interface ComposerQueueSlotInputs {
  activeQueueSessionKey: null | string
  beginQueuedEdit: (entry: QueuedPromptEntry) => void
  busy: boolean
  drainNextQueued: () => Promise<unknown>
  exitQueuedEdit: (action: 'cancel' | 'save') => unknown
  gateway: HermesGateway | null | undefined
  queueEdit: QueueEditState | null
  queueParked: boolean
  queueRecovery?: QueueRecovery
  queuedPrompts: QueuedPromptEntry[]
  sendQueuedNow: (id: string) => unknown
  sessionId: null | string | undefined
  sessionLoading?: boolean
  steerQueuedNow: (id: string) => unknown
  t: Translations
}

/**
 * The composer's draft/queue scope. A routed chat uses its durable key. Without
 * one (a new-chat route) the runtime id stands in only while no stored session
 * claims it: a claimed runtime there is the chat just left, still active for a
 * frame after the switch, and its queue is not this chat's (#139190).
 */
function composerQueueScopeKey(
  queueSessionKey: null | string | undefined,
  sessionId: null | string | undefined,
  freshDraftKey: null | string | undefined
): null | string {
  if (queueSessionKey) {
    return queueSessionKey
  }

  if (sessionId && !storedSessionIdForRuntimeId(sessionId)) {
    return sessionId
  }

  return freshDraftKey || null
}

/** `composerQueueScopeKey` subscribed to every store the runtime-claim lookup
 *  reads: session.create publishes the runtime before its mirror, so a claim
 *  can land while `sessionId` and the route stay put. */
export function useComposerQueueScopeKey(
  queueSessionKey: null | string | undefined,
  sessionId: null | string | undefined,
  freshDraftKey: null | string | undefined
): null | string {
  return useStoresSelector([$sessionTiles, $sessionStates, $activeSessionId, $selectedStoredSessionId], () =>
    composerQueueScopeKey(queueSessionKey, sessionId, freshDraftKey)
  )
}

/**
 * The queue node handed to the status stack: a DetachedWorkerPause while a
 * detached turn is unverified, a QueuePanel for the remaining queued turns,
 * or null when neither is present (the stack drops the section entirely on a
 * falsy node).
 */
export function renderComposerQueueSlot({
  activeQueueSessionKey,
  beginQueuedEdit,
  busy,
  drainNextQueued,
  exitQueuedEdit,
  gateway,
  queueEdit,
  queueParked,
  queueRecovery,
  queuedPrompts,
  sendQueuedNow,
  sessionId,
  sessionLoading = false,
  steerQueuedNow,
  t
}: ComposerQueueSlotInputs): ReactNode {
  if (!activeQueueSessionKey || (!queuedPrompts.length && !queueRecovery)) {
    return null
  }

  const owner = queueDraftKey(activeQueueSessionKey, sessionId)
  const stillCurrent = () => owner !== null && owner === queueDraftKey(activeQueueSessionKey, sessionId)
  queuedPrompts = queuedPrompts.filter(
    entry => queueCardForDraft(entry, owner) && observedUnknownMatches(activeQueueSessionKey, entry)
  )

  const held = queuedPrompts.find(entry => entry.detachedHold)
  // Delete also acknowledges lost turns. Replace the held batch's controls,
  // including its collapsed preview, until the owner publishes a new verdict,
  // while leaving unrelated queued entries visible and cancellable.
  const pause = held?.detachedHold ? (
    <DetachedWorkerPause
      admissionId={held.id}
      gateway={sessionLoading ? null : gateway}
      hold={held.detachedHold}
      key={`${activeQueueSessionKey}:${held.id}:${held.detachedHold.firstDetectedAt}`}
      queueKey={activeQueueSessionKey}
      sessionId={sessionId ?? activeQueueSessionKey}
    />
  ) : null
  const visible = queuedPrompts.filter(entry => !entry.detachedHold)

  const panel = visible.length > 0 || queueRecovery ? (
    <QueuePanel
      busy={busy}
      editingId={queueEdit?.entryId ?? null}
      entries={visible}
      onDelete={id => {
        if (!stillCurrent()) { return }
        const entry = queuedPrompts.find(item => item.id === id)
        const serverStatus = entry?.serverStatus

        if (entry?.queueReceipt) {
          if (entry.queueReceipt.status !== 'queued') { removeQueuedPrompt(activeQueueSessionKey, id) }

          return
        }

        if (serverStatus === 'started' && gateway && typeof entry?.serverExecutionGeneration === 'number') {
          interruptForwardedPrompt(sessionId, activeQueueSessionKey, id, entry.serverExecutionGeneration, gateway.request.bind(gateway))
            .catch((error: unknown) => notifyError(error, t.composer.queueCancelFailed))

          return
        }

        // A server-owned row is an admission in the authority's FIFO, not local state: Delete
        // withdraws it there (a lost `unknown` turn is acknowledged, exactly like Discard). The
        // pending fanout then retires the card; a local removal here would only hide live work.
        if (serverStatus && gateway) {
          if (sessionLoading) {
            return
          }

          const withdraw = serverStatus === 'unknown' ? discardLostPrompt : cancelQueuedPrompt

          withdraw(sessionId, activeQueueSessionKey, id, gateway.request.bind(gateway), entry?.serverExecutionGeneration, entry).catch((error: unknown) =>
            notifyError(error, t.composer.queueCancelFailed)
          )

          return
        }

        if (removeQueuedPrompt(activeQueueSessionKey, id) && queueEdit?.entryId === id) {
          exitQueuedEdit('cancel')
        }
      }}
      onDiscardLost={
        gateway && !sessionLoading
          ? id => {
              if (!stillCurrent()) { return }
              // An observed barrier requires the live UI runtime, not its canonical ref.
              discardLostPrompt(sessionId, activeQueueSessionKey, id, gateway.request.bind(gateway), queuedPrompts.find(entry => entry.id === id)?.serverExecutionGeneration, queuedPrompts.find(entry => entry.id === id)).catch(
                (error: unknown) => notifyError(error, t.composer.queueLostDiscard)
              )
            }
          : undefined
      }
      onEdit={entry => {
        if (stillCurrent()) { beginQueuedEdit(entry) }
      }}
      onRefresh={gateway ? id => {
        if (!stillCurrent()) { return }
        refreshPendingPrompt(sessionId, activeQueueSessionKey, id, gateway.request.bind(gateway))
          .catch((error: unknown) => notifyError(error, t.desktop.resumeFailed))
      } : undefined}
      onResume={() => {
        if (sessionLoading || !stillCurrent()) {
          return
        }

        // The owner holds its own queue after a Stop: it releases it there first, or it never runs.
        resumeParkedQueue(sessionId, activeQueueSessionKey, gateway?.request.bind(gateway)).then(
          () => {
            // Idle → kick the head immediately; busy → the settle drain
            // takes over now that the park is lifted.
            if (!busy && stillCurrent()) {
              void drainNextQueued()
            }
          },
          (error: unknown) => notifyError(error, t.composer.queueStuckTitle)
        )
      }}
      onSendNow={id => {
        if (!sessionLoading && stillCurrent()) {
          void sendQueuedNow(id)
        }
      }}
      onSteerNow={id => {
        if (sessionLoading || !stillCurrent()) {
          return
        }

        // A server row is steered by its owner, which consumes the admission so it never also runs;
        // the pending fanout retires the card. A lost acknowledgement is reconciled from the
        // owner's receipt and reported, never resent.
        if (queuedPrompts.find(entry => entry.id === id)?.serverStatus) {
          if (gateway) {
            steerQueuedPromptReconciled(sessionId, activeQueueSessionKey, id, gateway.request.bind(gateway)).then(
              outcome => {
                if (outcome !== 'steered') {
                  notify({ id: `lost-steer:${id}`, ...lostSteerNotice(t, outcome) })
                }
              },
              (error: unknown) => notifyError(error, t.composer.queueStuckTitle)
            )
          }

          return
        }

        void steerQueuedNow(id)
      }}
      parked={queueParked}
      recovery={queueRecovery}
    />
  ) : null

  if (!pause && !panel) {
    return null
  }

  // Keep both slots at fixed positions in one fragment so QueuePanel stays mounted
  // when a hold appears or clears, and DetachedWorkerPause stays mounted if a
  // caller renders siblings alongside this slot.
  return (
    <>
      {pause}
      {panel}
    </>
  )
}
