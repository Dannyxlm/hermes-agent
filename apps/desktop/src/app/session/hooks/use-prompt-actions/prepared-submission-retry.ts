import { translateNow } from '@/i18n'
import { getQueuedPrompts, parkQueuedPrompts, queuedForDraft, queueDraftKey, queuedSubmissionId } from '@/store/composer-queue'
import { confirmInScope } from '@/store/confirm'
import { notify, notifyError } from '@/store/notifications'

import { adoptPreparedSubmission, type PreparedSubmission, removePreparedSubmission } from './prepared-submissions'
import { type SubmissionDestination, submissionDestinationUnchanged } from './submission-destination'
import type { GatewayRequest, SubmitTextOptions } from './utils'

export function queuedSendKey(key: string | null | undefined, options?: SubmitTextOptions) {
  if (!key || !options?.fromQueue) { return null }
  const target = queueDraftKey(key)
  const queued = getQueuedPrompts(key).some(entry => queuedForDraft(entry, target) && queuedSubmissionId(entry) === options.submission_id)

  return queued ? key : null
}

interface RetryContext {
  options: SubmitTextOptions
  intent: () => string
  destination: SubmissionDestination
  request: GatewayRequest
  queueKey: () => string | null
  routeUnchanged: () => boolean
  title: string
}

/** Only a named retry can recover an earlier payload. An identityless send may
 * have run, so automatic retries must preserve it until a person checks. */
export async function resolvePreparedRetry({
  options, intent, destination, request, queueKey, routeUnchanged, title
}: RetryContext): Promise<false | undefined | { key: string; entry?: PreparedSubmission }> {
  try {
    if (!options.submission_id) { return undefined }
    const saved = await adoptPreparedSubmission(intent(), options.submission_id, destination)

    if (!saved?.entry.legacyAttempted) { return saved }

    const message = translateNow('promptNotices.legacySendUnconfirmed')
    const queue = queueKey()
    if (queue) { parkQueuedPrompts(queue) }

    if (!options.fromQueue || !options.manualQueueSend) {
      if (!options.fromQueue) {
        await removePreparedSubmission(saved.key, saved.entry.id).catch(error => console.warn('[prepared-submission-retire]', error))
      }
      notify({ kind: 'warning', title, message })

      return false
    }

    if (!queue) { return false }
    const confirmed = await confirmInScope({
      title: translateNow('assistant.thread.errorCodes.SESSION_OWNER_UNCONFIRMED.title'),
      description: message,
      confirmLabel: translateNow('common.send')
    })

    if (!confirmed || !routeUnchanged() || queueKey() !== queue || !submissionDestinationUnchanged(destination, queue, request)) {
      return false
    }

    // A confirmed retry prepares fresh input. Keep the old slot until the replacement is durable.
    return { key: saved.key }
  } catch (error) {
    parkQueuedPrompts(queueKey())
    notifyError(error, title)

    return false
  }
}
