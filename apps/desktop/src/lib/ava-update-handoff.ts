import { requestComposerFocus, requestComposerSetDraft } from '@/app/chat/composer/focus'
import { setWorkspaceScope } from '@/components/pane-shell/workspace-scope'
import type { DesktopUpdateStatus } from '@/global'
import { freshDraftScope, stashSessionDraft } from '@/store/composer'
import { $freshSessionServed } from '@/store/draft-url-sync'
import { clearPendingPortalProjectNewChat } from '@/store/portal-projects'
import { $freshSessionRequest, newSessionInAgent, newSessionInProfile } from '@/store/profile'
import { $connection } from '@/store/session'
import { setUpdateOverlayOpen } from '@/store/updates'

import { avaUpdateRequest } from './codex-update'

const SERVED_TIMEOUT_MS = 1000

function nextPaint(): Promise<void> {
  if (typeof window !== 'undefined' && typeof window.requestAnimationFrame === 'function') {
    return new Promise(resolve => {
      window.requestAnimationFrame(() => resolve())
    })
  }

  return Promise.resolve()
}

async function seedFreshAvaComposer(prompt: string): Promise<void> {
  const scope = freshDraftScope()

  if (await requestComposerSetDraft([scope], prompt)) {
    requestComposerFocus('main')

    return
  }

  await nextPaint()

  const retryScope = freshDraftScope()

  if (await requestComposerSetDraft([retryScope], prompt)) {
    requestComposerFocus('main')

    return
  }

  // Composer is still mounting (e.g. transitioning back from Settings): stash into
  // the new fresh draft key so useComposerDraft loads it immediately on mount.
  stashSessionDraft(retryScope, prompt, [])
  requestComposerFocus('main')
}

/**
 * Close the update overlay, open a fresh Ava (`default`) chat on the active connection,
 * and prefill the composer with a clean update request so the user can review or send.
 */
export function askAvaToUpdate(status: DesktopUpdateStatus): void {
  const prompt = avaUpdateRequest(status)
  const connectionId = $connection.get()?.connectionId ?? null
  const previousRequest = $freshSessionRequest.get()

  setUpdateOverlayOpen(false)

  let settled = false
  let timeoutId: ReturnType<typeof setTimeout> | undefined

  const finish = () => {
    if (settled) {
      return
    }

    settled = true

    if (timeoutId !== undefined) {
      clearTimeout(timeoutId)
    }

    unsubscribe()
    void seedFreshAvaComposer(prompt)
  }

  const unsubscribe = $freshSessionServed.listen(served => {
    if (served > previousRequest) {
      finish()
    }
  })

  if (typeof window !== 'undefined') {
    timeoutId = setTimeout(() => {
      if (!settled) {
        settled = true
        unsubscribe()
      }
    }, SERVED_TIMEOUT_MS)
  }

  clearPendingPortalProjectNewChat()
  setWorkspaceScope('sessions')

  if (connectionId) {
    newSessionInAgent({ connectionId, profile: 'default' })
  } else {
    newSessionInProfile('default')
  }

  // If the fresh-session effect fired synchronously during startSimplifiedAgentSession,
  // $freshSessionServed already advanced past previousRequest.
  if ($freshSessionServed.get() > previousRequest) {
    finish()
  }
}
