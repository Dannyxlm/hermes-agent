import type { ReactNode } from 'react'

import type { HermesGateway } from '@/hermes'
import type { Translations } from '@/i18n'
import { useStoresSelector } from '@/lib/use-session-slice'
import { type QueuedPromptEntry, removeQueuedPrompt } from '@/store/composer-queue'
import { notifyError } from '@/store/notifications'
import { observedUnknownMatches } from '@/store/pending-submissions'
import { $activeSessionId, $selectedStoredSessionId } from '@/store/session'
import { $sessionStates, $sessionTiles, storedSessionIdForRuntimeId } from '@/store/session-states'

import type { QueueEditState } from './composer-utils'
import {
  cancelQueuedPrompt,
  discardLostPrompt,
  interruptForwardedPrompt,
  refreshPendingPrompt,
  resumeParkedQueue,
  steerQueuedPrompt
} from './discard-lost-prompt'
import { QueuePanel } from './queue-panel'

export interface ComposerQueueSlotInputs {
  activeQueueSessionKey: null | string
  beginQueuedEdit: (entry: QueuedPromptEntry) => void
  busy: boolean
  drainNextQueued: () => Promise<unknown>
  exitQueuedEdit: (action: 'cancel' | 'save') => unknown
  gateway: HermesGateway | null | undefined
  queueEdit: QueueEditState | null
  queueParked: boolean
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
 * The queue node handed to the status stack: a QueuePanel wired to the
 * composer's queue engine, or null when there is nothing queued (the stack
 * drops the section entirely on a falsy node).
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
  queuedPrompts,
  sendQueuedNow,
  sessionId,
  sessionLoading = false,
  steerQueuedNow,
  t
}: ComposerQueueSlotInputs): ReactNode {
  queuedPrompts = queuedPrompts.filter(entry => !activeQueueSessionKey || observedUnknownMatches(activeQueueSessionKey, entry))

  return activeQueueSessionKey && queuedPrompts.length > 0 ? (
    <QueuePanel
      busy={busy}
      editingId={queueEdit?.entryId ?? null}
      entries={queuedPrompts}
      onDelete={id => {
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
              // An observed barrier requires the live UI runtime, not its canonical ref.
              discardLostPrompt(sessionId, activeQueueSessionKey, id, gateway.request.bind(gateway), queuedPrompts.find(entry => entry.id === id)?.serverExecutionGeneration, queuedPrompts.find(entry => entry.id === id)).catch(
                (error: unknown) => notifyError(error, t.composer.queueLostDiscard)
              )
            }
          : undefined
      }
      onEdit={beginQueuedEdit}
      onRefresh={gateway ? id => {
        refreshPendingPrompt(sessionId, activeQueueSessionKey, id, gateway.request.bind(gateway))
          .catch((error: unknown) => notifyError(error, t.desktop.resumeFailed))
      } : undefined}
      onResume={() => {
        if (sessionLoading) {
          return
        }

        // The owner holds its own queue after a Stop: it releases it there first, or it never runs.
        resumeParkedQueue(sessionId, activeQueueSessionKey, gateway?.request.bind(gateway)).then(
          () => {
            // Idle → kick the head immediately; busy → the settle drain
            // takes over now that the park is lifted.
            if (!busy) {
              void drainNextQueued()
            }
          },
          (error: unknown) => notifyError(error, t.composer.queueStuckTitle)
        )
      }}
      onSendNow={id => {
        if (!sessionLoading) {
          void sendQueuedNow(id)
        }
      }}
      onSteerNow={id => {
        if (sessionLoading) {
          return
        }

        // A server row is steered by its owner, which consumes the admission so it never also runs;
        // the pending fanout retires the card.
        if (queuedPrompts.find(entry => entry.id === id)?.serverStatus) {
          if (gateway) {
            steerQueuedPrompt(sessionId, activeQueueSessionKey, id, gateway.request.bind(gateway)).catch(
              (error: unknown) => notifyError(error, t.composer.queueStuckTitle)
            )
          }

          return
        }

        void steerQueuedNow(id)
      }}
      parked={queueParked}
    />
  ) : null
}
