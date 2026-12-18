import { useStore } from '@nanostores/react'

import { ChatHeaderIdentitySlot } from '@/components/chat-header-identity-slot'
import { Button } from '@/components/ui/button'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import { settledCopy } from '@/i18n/settled'
import { NEW_SESSION_TITLE, sessionTitle } from '@/lib/chat-runtime'
import { Check, CheckCircle2, Clock, iconSize } from '@/lib/icons'
import { useStoreSelector } from '@/lib/use-session-slice'
import { cn } from '@/lib/utils'
import { $pinnedSessionIds } from '@/store/layout'
import { $profiles } from '@/store/profile'
import { $sessions, sessionMatchesStoredId, sessionPinId } from '@/store/session'
import { $sessionDotStateById, showsRunningArc } from '@/store/session-dot-state'
import { $botChatScopes, type SessionTileWorkspaceScope } from '@/store/session-states'
import {
  $settledSessions,
  cancelSettleWhenDone,
  settleSession,
  unsettleSession
} from '@/store/sidebar-settled'
import { isAuxiliaryWindow } from '@/store/windows'
import type { SessionInfo } from '@/types/hermes'

import { titlebarHeaderBaseClass, titlebarHeaderShadowClass, titlebarHeaderTitleClass } from '../shell/titlebar'

import { FamilyButton } from './family/button'
import { ProfileTag } from './profile-tag'
import { SessionActionsMenu } from './sidebar/session-actions-menu'

export interface ChatHeaderProps {
  activeSessionId: null | string
  isRoutedSessionView: boolean
  onDeleteSelectedSession: () => void
  onToggleSelectedPin: () => void
  selectedSessionId: null | string
}

/** A hidden canonical Bot Chat has no row in `$sessions`; its Bot Mode scope
 *  still carries the stored title, so the actions menu names the real chat. */
function chatHeaderTitle(
  session: null | SessionInfo,
  botChatScopes: Readonly<Record<string, SessionTileWorkspaceScope>>,
  selectedSessionId: null | string
): string {
  if (session) {
    return sessionTitle(session)
  }

  const scoped = selectedSessionId ? botChatScopes[selectedSessionId]?.workspaceTabTitle : undefined

  return scoped || NEW_SESSION_TITLE
}

/** Pins live on the durable lineage-root id, but selectedSessionId is the live
 *  (tip) id — resolve through the loaded row so the menu reflects the pin
 *  state after auto-compression rotates the id. */
function selectedSessionIsPinned(
  session: null | SessionInfo,
  pinnedSessionIds: readonly string[],
  selectedSessionId: null | string
): boolean {
  if (session) {
    return pinnedSessionIds.includes(sessionPinId(session))
  }

  return Boolean(selectedSessionId && pinnedSessionIds.includes(selectedSessionId))
}

export function ChatHeader({
  activeSessionId,
  isRoutedSessionView,
  onDeleteSelectedSession,
  onToggleSelectedPin,
  selectedSessionId
}: ChatHeaderProps) {
  const { t } = useI18n()
  const sc = settledCopy(t)
  const sessions = useStore($sessions)
  const settledSessions = useStore($settledSessions)
  const botChatScopes = useStore($botChatScopes)
  const pinnedSessionIds = useStore($pinnedSessionIds)
  const profiles = useStore($profiles)

  const lookupId = selectedSessionId || activeSessionId || ''
  const activeStoredSession =
    (lookupId &&
      (sessions.find(session => sessionMatchesStoredId(session, lookupId)) ??
        settledSessions.find(session => sessionMatchesStoredId(session, lookupId)))) ||
    null

  const dotState = useStoreSelector($sessionDotStateById, states =>
    activeStoredSession ? (states[activeStoredSession.id] ?? 'idle') : 'idle'
  )
  const running = showsRunningArc(dotState)
  const needsInput = dotState === 'needs-input'

  const title = chatHeaderTitle(activeStoredSession, botChatScopes, selectedSessionId)

  // Which agent/persona owns this chat — glanceable in the header once a
  // second profile exists, so the open session's ownership is never ambiguous
  // (#66003). Single-profile users see the unchanged header.
  const showProfileTag = profiles.length > 1 && Boolean(activeStoredSession)

  // Pins live on the durable lineage-root id, but selectedSessionId is the live
  // (tip) id — resolve through the loaded row so the menu reflects the pin
  // state after auto-compression rotates the id.
  const selectedIsPinned = selectedSessionIsPinned(activeStoredSession, pinnedSessionIds, selectedSessionId)

  // Secondary windows (new-session scratch, subagent watch, cmd-click pop-out)
  // are compact side panels — they drop the session-actions header + border
  // entirely. A brand-new draft has nothing to pin/delete/rename either.
  if (isAuxiliaryWindow() || (!selectedSessionId && !activeSessionId && !isRoutedSessionView)) {
    return null
  }

  // The loaded row's live id first, then whatever id the caller selected while
  // the row is still loading — both are stored ids, the space a canonical
  // bot chat's registry entry is keyed by (never the runtime id).
  const identitySessionId = activeStoredSession?.id || selectedSessionId || activeSessionId || ''
  const canSettle = Boolean(activeStoredSession && !activeStoredSession.archived && !activeStoredSession.provisional)
  const isSettled = Boolean(activeStoredSession?.settled)
  const isArmed = Boolean(activeStoredSession?.settle_after_run && !isSettled)

  const handleSettleAction = () => {
    if (!activeStoredSession || !canSettle) {
      return
    }

    if (isSettled) {
      void unsettleSession(activeStoredSession)
    } else if (isArmed) {
      void cancelSettleWhenDone(activeStoredSession)
    } else {
      void settleSession(activeStoredSession, { advanceIfOpen: true })
    }
  }

  const settleLabel = isSettled
    ? sc.unsettle
    : isArmed
      ? sc.cancelSettleWhenDone
      : needsInput
        ? sc.pendingAskBlocked
        : running
          ? sc.settleWhenDone
          : sc.settle

  return (
    <header className={cn(titlebarHeaderBaseClass, isRoutedSessionView && titlebarHeaderShadowClass)}>
      <div
        className={cn(titlebarHeaderTitleClass, showProfileTag && 'flex items-center')}
        style={{
          maxWidth:
            'calc(100vw - var(--titlebar-content-inset,0px) - var(--titlebar-tools-right) - var(--titlebar-tools-width) - 1.5rem)'
        }}
      >
        {showProfileTag && <ProfileTag className="pointer-events-auto mr-1.5" profile={activeStoredSession?.profile} />}
        <SessionActionsMenu
          align="start"
          archived={Boolean(activeStoredSession?.archived)}
          onDelete={selectedSessionId ? onDeleteSelectedSession : undefined}
          onPin={selectedSessionId ? onToggleSelectedPin : undefined}
          onSettle={canSettle ? handleSettleAction : undefined}
          pinned={selectedIsPinned}
          profile={activeStoredSession?.profile}
          running={running}
          sessionId={selectedSessionId || activeSessionId || ''}
          settleAfterRun={isArmed}
          settled={isSettled}
          sideOffset={8}
          surface="tab"
          title={title}
        >
          <ChatHeaderIdentitySlot sessionId={identitySessionId} title={title} />
        </SessionActionsMenu>
      </div>
      {canSettle && (
        <Tip label={settleLabel}>
          <span className="pointer-events-auto inline-flex">
            <Button
              aria-label={settleLabel}
              className={cn(
                'h-6 gap-1 px-2 text-xs text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground',
                (isSettled || isArmed) && 'text-foreground'
              )}
              data-slot="chat-header-settle"
              disabled={needsInput && !isSettled}
              onClick={handleSettleAction}
              size="sm"
              variant="ghost"
            >
              {isSettled ? (
                <CheckCircle2 className={iconSize.sm} />
              ) : isArmed || running ? (
                <Clock className={iconSize.sm} />
              ) : (
                <Check className={iconSize.sm} />
              )}
              <span className="hidden sm:inline">{isSettled ? sc.unsettle : running || isArmed ? sc.settleWhenDone : sc.settle}</span>
            </Button>
          </span>
        </Tip>
      )}
      <FamilyButton sessionId={selectedSessionId || activeSessionId || ''} />
    </header>
  )
}
