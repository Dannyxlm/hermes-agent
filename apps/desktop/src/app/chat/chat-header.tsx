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

interface HeaderSettleState {
  canSettle: boolean
  handleSettleAction: () => void
  isArmed: boolean
  isSettled: boolean
  needsInput: boolean
  running: boolean
}

function findHeaderSession(
  lookupId: string,
  sessions: readonly SessionInfo[],
  settledSessions: readonly SessionInfo[]
): SessionInfo | null {
  if (!lookupId) {
    return null
  }

  return (
    sessions.find(session => sessionMatchesStoredId(session, lookupId)) ??
    settledSessions.find(session => sessionMatchesStoredId(session, lookupId)) ??
    null
  )
}

function resolveHeaderSettleState(
  session: SessionInfo | null,
  dotState: string
): HeaderSettleState {
  const canSettle = Boolean(session && !session.archived && !session.provisional)
  const isSettled = Boolean(session?.settled)
  const isArmed = Boolean(session?.settle_after_run && !isSettled)
  const running = showsRunningArc(dotState as Parameters<typeof showsRunningArc>[0])
  const needsInput = dotState === 'needs-input'

  const handleSettleAction = () => {
    if (!session || !canSettle) {
      return
    }

    if (isSettled) {
      void unsettleSession(session)
    } else if (isArmed) {
      void cancelSettleWhenDone(session)
    } else {
      void settleSession(session, { advanceIfOpen: true })
    }
  }

  return { canSettle, handleSettleAction, isArmed, isSettled, needsInput, running }
}

function ChatHeaderSettleButton({
  handleSettleAction,
  isArmed,
  isSettled,
  needsInput,
  running
}: Omit<HeaderSettleState, 'canSettle'>) {
  const { t } = useI18n()
  const sc = settledCopy(t)
  const settleLabel = isSettled
    ? sc.unsettle
    : isArmed
      ? sc.cancelSettleWhenDone
      : needsInput
        ? sc.pendingAskBlocked
        : running
          ? sc.settleWhenDone
          : sc.settle
  const shortLabel = isSettled ? sc.unsettle : running || isArmed ? sc.settleWhenDone : sc.settle

  return (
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
          <span className="hidden sm:inline">{shortLabel}</span>
        </Button>
      </span>
    </Tip>
  )
}

export function ChatHeader({
  activeSessionId,
  isRoutedSessionView,
  onDeleteSelectedSession,
  onToggleSelectedPin,
  selectedSessionId
}: ChatHeaderProps) {
  const sessions = useStore($sessions)
  const settledSessions = useStore($settledSessions)
  const botChatScopes = useStore($botChatScopes)
  const pinnedSessionIds = useStore($pinnedSessionIds)
  const profiles = useStore($profiles)

  const lookupId = selectedSessionId || activeSessionId || ''
  const activeStoredSession = findHeaderSession(lookupId, sessions, settledSessions)

  const dotState = useStoreSelector($sessionDotStateById, states =>
    activeStoredSession ? (states[activeStoredSession.id] ?? 'idle') : 'idle'
  )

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
  const identitySessionId = activeStoredSession?.id || lookupId
  const settle = resolveHeaderSettleState(activeStoredSession, dotState)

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
          onSettle={settle.canSettle ? settle.handleSettleAction : undefined}
          pinned={selectedIsPinned}
          profile={activeStoredSession?.profile}
          running={settle.running}
          sessionId={lookupId}
          settleAfterRun={settle.isArmed}
          settled={settle.isSettled}
          sideOffset={8}
          surface="tab"
          title={title}
        >
          <ChatHeaderIdentitySlot sessionId={identitySessionId} title={title} />
        </SessionActionsMenu>
      </div>
      {settle.canSettle && (
        <ChatHeaderSettleButton
          handleSettleAction={settle.handleSettleAction}
          isArmed={settle.isArmed}
          isSettled={settle.isSettled}
          needsInput={settle.needsInput}
          running={settle.running}
        />
      )}
      <FamilyButton sessionId={lookupId} />
    </header>
  )
}
