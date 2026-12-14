import { defaultNewSessionTarget } from '@/app/session/new-session-route'
import { noteActiveTreeGroup, revealTreePane } from '@/components/pane-shell/tree/store'
import { freshDraftScope, requestComposerDraftSync, takeSessionDraft } from '@/store/composer'
import { draftStorageKey } from '@/store/composer-draft-owner'
import { hasOutgoingSend } from '@/store/composer-outbox'
import { $queuedPromptsBySession } from '@/store/composer-queue'
import {
  $activeGatewayProfile,
  $newChatProfile,
  type AgentProfileRoute,
  normalizeProfileKey,
  resolveNewChatOwnerRoute
} from '@/store/profile'
import {
  $activeSessionId,
  $selectedStoredSessionId,
  $sessions,
  getSessionOwnerHints,
  sessionMatchesStoredId
} from '@/store/session'
import { $sessionStates, $sessionTiles, focusOpenSession, knownOwnerForSession, type SessionTile } from '@/store/session-states'
import { sameSessionOwner } from '@/store/session-tile-identity'

import { mainChatOccupied } from '../open-session'
import { $workspaceIsPage } from '../routes'

import { $pendingSessionTiles, frontPendingSessionTile } from './pending-session-tile'

const hasQueued = (...keys: (string | undefined)[]): boolean => {
  const queues = $queuedPromptsBySession.get()

  return keys.some(key => Boolean(key && queues[key]?.length))
}

// A composer stashes its text on a debounce, so flush the live editor before
// reading: a word typed a moment ago still counts as touched.
const draftIsEmpty = (target: string, ...scopes: string[]): boolean => {
  requestComposerDraftSync('flush', target)

  // Enter clears the editor before asynchronous middleware reaches the tile.
  // That send already owns this tab even if the runtime still looks idle.
  const blank = scopes.every(scope => {
    const draft = takeSessionDraft(scope)

    return !draft.text.trim() && draft.attachments.length === 0
  })

  return blank && !hasOutgoingSend(...scopes)
}

/**
 * A blank draft is only a stand-in for a new session when it already belongs
 * to the owner a new session would get. Changing the default device/profile
 * deliberately leaves existing drafts where they are, so a draft of the old
 * owner must not swallow a "+" meant for the new one: the caller creates
 * under the default instead. No default means the ambient owner, as before.
 * `routes` are the draft's exact owners; `legacyProfile` its profile-only
 * owner when it has none.
 */
function ownedByDefault(routes: AgentProfileRoute[], legacyProfile: string): boolean {
  const target = defaultNewSessionTarget()

  const route = target ? target.route : resolveNewChatOwnerRoute()

  if (route) {
    return routes.some(owner => sameSessionOwner(owner, route))
  }

  const profile = target?.profile || $newChatProfile.get() || $activeGatewayProfile.get()

  return routes.length === 0 && normalizeProfileKey(legacyProfile) === normalizeProfileKey(profile)
}

/**
 * A Sessions tab nobody has used: no listed row, a bound runtime whose state
 * reads zero messages and idle, nothing typed, nothing queued. A tab whose
 * state is not known yet (restored, still resuming, failed) is NOT untouched:
 * unknown never reads as empty.
 */
export function isUntouchedDraftTile(tile: SessionTile): boolean {
  if ((tile.workspaceMode ?? 'sessions') !== 'sessions' || tile.error || !tile.runtimeId) {
    return false
  }

  const state = $sessionStates.get()[tile.runtimeId]
  if (!state || state.messages.length || state.busy) {
    return false
  }

  // An unlisted legacy tile may only have a profile on its off-list owner stub.
  // It must not look like the default profile just because its route is blank.
  const owner = tile.ownerRoute ?? tile.ownerProfile ?? knownOwnerForSession(tile.storedSessionId)

  return (
    ownedByDefault(
      owner && typeof owner === 'object' ? [owner] : getSessionOwnerHints(tile.storedSessionId),
      typeof owner === 'string' ? owner : 'default'
    ) &&
    !$sessions.get().some(session => sessionMatchesStoredId(session, tile.storedSessionId)) &&
    draftIsEmpty(`tile:${tile.storedSessionId}`, tile.storedSessionId, draftStorageKey(tile.storedSessionId, owner)) &&
    !hasQueued(tile.storedSessionId, tile.runtimeId)
  )
}

/** Main holds a blank new chat: no session yet, no page over it, nothing typed. */
function mainIsUntouchedDraft(): boolean {
  const owner = resolveNewChatOwnerRoute()

  return (
    !mainChatOccupied($activeSessionId.get(), $selectedStoredSessionId.get()) &&
    !$workspaceIsPage.get() &&
    ownedByDefault(owner ? [owner] : [], $newChatProfile.get() || $activeGatewayProfile.get()) &&
    draftIsEmpty('main', freshDraftScope())
  )
}

/**
 * The tab-strip "+" / ⌘T opens a new session as a tab. When this window
 * already shows a blank one owned by the default new-session owner, front it
 * instead of minting another identical "New session" tab, so repeated clicks land on the one pending draft (#145594).
 * Returns true when a draft was fronted and the caller must not create one.
 */
export function frontUntouchedDraftTab(bot?: { route: AgentProfileRoute; workspaceOwnerKey: string }): boolean {
  if (!bot && mainIsUntouchedDraft()) {
    revealTreePane('workspace')
    noteActiveTreeGroup(null)

    return true
  }

  const pending = $pendingSessionTiles
    .get()
    .find(
      draft =>
        (bot
          ? draft.dir === 'center' &&
            draft.scope.workspaceMode === 'bots' &&
            draft.scope.workspaceOwnerKey === bot.workspaceOwnerKey &&
            sameSessionOwner(draft.scope.ownerRoute, bot.route)
          : draft.generic && ownedByDefault(draft.scope.ownerRoute ? [draft.scope.ownerRoute] : [], draft.profile)) &&
        draft.canReuse?.() !== false &&
        draftIsEmpty(`tile:${draft.key}`, draft.key) &&
        !draft.waiting &&
        !hasQueued(draft.key)
    )

  if (pending) {
    frontPendingSessionTile(pending)
    pending.retry()

    return true
  }

  if (bot) {
    return false
  }

  const tile = $sessionTiles.get().find(isUntouchedDraftTile)

  return Boolean(tile && focusOpenSession(tile.storedSessionId) === 'tile')
}
