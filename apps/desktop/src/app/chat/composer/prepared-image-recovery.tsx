import { useEffect, useState } from 'react'

import { listPreparedImageDrafts } from '@/app/session/hooks/use-prompt-actions/prepared-submissions'
import { captureSubmissionDestination, submissionDestinationUnchanged } from '@/app/session/hooks/use-prompt-actions/submission-destination'
import type { GatewayRequest } from '@/app/session/hooks/use-prompt-actions/utils'
import { Button } from '@/components/ui/button'
import { useI18n } from '@/i18n'
import { effectiveRouteProfile } from '@/lib/route-owner'
import type { ComposerAttachment } from '@/store/composer'
import { notifyError } from '@/store/notifications'

interface Props {
  sessionKey: string | null
  request: GatewayRequest
  occupied: boolean
  /** `id` is the retained send's identity: sending the restored draft unchanged retries it. */
  onRestore: (text: string, attachments: ComposerAttachment[], id: string) => void
}

export function PreparedImageRecovery({ sessionKey, request, occupied, onRestore }: Props) {
  const { t } = useI18n()
  const destination = captureSubmissionDestination(sessionKey, request)
  const { scopeKey, source: { profile: dial } } = destination
  const profile = effectiveRouteProfile(destination.owner, dial)
  const identity = JSON.stringify([sessionKey, scopeKey, profile])
  const [result, setResult] = useState<{ identity: string; drafts: Awaited<ReturnType<typeof listPreparedImageDrafts>> }>()

  useEffect(() => {
    let cancelled = false
    setResult(undefined)

    if (sessionKey) {
      void listPreparedImageDrafts(sessionKey, scopeKey, profile, dial).then(drafts => {
        if (!cancelled) { setResult({ identity, drafts }) }
      }).catch(error => {
        if (!cancelled) { notifyError(error, t.composer.restoreImageDraft) }
      })
    }

    return () => { cancelled = true }
  }, [sessionKey, scopeKey, profile, dial, identity, t.composer.restoreImageDraft])

  if (!sessionKey || result?.identity !== identity) { return null }

  return result.drafts.map(draft => (
    <div className="flex items-center gap-2 rounded-md border bg-background px-3 py-2 text-xs" key={draft.key}>
      <span className="min-w-0 flex-1 truncate">{draft.text || draft.attachments.map(attachment => attachment.label).join(', ')}</span>
      <Button disabled={occupied} onClick={() => {
        if (!submissionDestinationUnchanged(destination, sessionKey, request)) { return }
        onRestore(draft.text, draft.attachments, draft.id)
        setResult(current => current && { ...current, drafts: current.drafts.filter(entry => entry.key !== draft.key) })
      }} size="sm" type="button" variant="outline">{t.composer.restoreImageDraft}</Button>
    </div>
  ))
}
