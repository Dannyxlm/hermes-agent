import { useEffect } from 'react'

import { migrateSessionDraft } from '@/store/composer'
import { draftStorageKey } from '@/store/composer-draft-owner'
import { migrateQueuedPrompts } from '@/store/composer-queue'
import { $connection, knownSessionOwner, shouldMigrateComposerScope } from '@/store/session'
import type { SessionInfo } from '@/types/hermes'

import { useComposerScope } from '../composer/scope'

/**
 * Move a draft and its queued prompts onto the durable lineage key when
 * auto-compression rotates a session's tip id.
 *
 * ONLY same-conversation rekeys (tip → root). The route-driven queue key can
 * flip to Session B a frame before the store selection leaves Session A;
 * migrating on bare inequality would re-home A's queued prompts onto B and
 * auto-drain them into the wrong chat.
 */
export function useComposerScopeMigration(
  selectedSessionId: null | string,
  queueSessionKey: null | string,
  sessions: readonly SessionInfo[]
): void {
  const scope = useComposerScope()
  useEffect(() => {
    if (!selectedSessionId || !queueSessionKey || !shouldMigrateComposerScope(selectedSessionId, queueSessionKey, sessions)) {
      return
    }

    const owner = scope.connectionId
      ? { connectionId: scope.connectionId, profile: scope.profile || 'default' }
      : scope.profile || knownSessionOwner(sessions, selectedSessionId)
    const ambient = scope.target === 'main' ? $connection.get()?.connectionId : null
    migrateSessionDraft(draftStorageKey(selectedSessionId, owner, ambient), draftStorageKey(queueSessionKey, owner, ambient))
    migrateQueuedPrompts(selectedSessionId, queueSessionKey)
  }, [queueSessionKey, scope, selectedSessionId, sessions])
}
