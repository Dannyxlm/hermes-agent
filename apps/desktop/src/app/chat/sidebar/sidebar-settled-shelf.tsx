import { useStore } from '@nanostores/react'
import { useEffect, useState } from 'react'

import { $sessionTileDragging } from '@/components/pane-shell/tree/store'
import type { SessionInfo } from '@/hermes'
import { useI18n } from '@/i18n'
import { settledCopy } from '@/i18n/settled'
import { Check, ChevronDown, ChevronRight } from '@/lib/icons'
import { pinSession } from '@/store/layout'
import { ALL_PROFILES } from '@/store/profile'
import { sessionPinId } from '@/store/session'
import { $archivedSessions, loadArchivedSessions } from '@/store/sidebar-archive'
import {
  $flatSettledExpanded,
  $projectSettledCounts,
  $projectSettledSlices,
  $settledCountsByOwner,
  $settledSessions,
  $settledSliceState,
  loadProjectSettledSessions,
  loadSettledSessions,
  projectSettledKey,
  totalSettledCount
} from '@/store/sidebar-settled'

import { SidebarLoadMoreRow } from './load-more-row'
import type { SidebarProjectTree } from './projects/workspace-groups'
import { SidebarSessionRow } from './session-row'

interface SettledRowCallbacks {
  activeSidebarSessionId: null | string
  cardRows: boolean
  onArchiveSession: (sessionId: string, row?: SessionInfo) => void
  onBranchSession?: (sessionId: string, profile?: string, row?: SessionInfo) => void
  onDeleteSession: (sessionId: string, row?: SessionInfo) => void
  onResumeSession: (sessionId: string, row?: SessionInfo) => void
  toggleUnread: (sessionId: string, row: SessionInfo) => void
}

function SettledDisclosureRows({
  callbacks,
  hasMore,
  loading,
  moreSlot,
  onLoadMore,
  sessions
}: {
  callbacks: SettledRowCallbacks
  hasMore: boolean
  loading: boolean
  moreSlot: string
  onLoadMore: () => void
  sessions: readonly SessionInfo[]
}) {
  const { t } = useI18n()
  const sc = settledCopy(t)

  if (loading && sessions.length === 0) {
    return <div className="px-2 py-1 text-xs text-(--ui-text-tertiary)">{t.sidebar.loading}</div>
  }

  if (sessions.length === 0) {
    return <div className="px-2 py-1 text-xs text-(--ui-text-tertiary)">{sc.empty}</div>
  }

  return (
    <>
      {sessions.map(row => (
        <SidebarSessionRow
          card={callbacks.cardRows}
          isPinned={false}
          isSelected={row.id === callbacks.activeSidebarSessionId}
          key={row.id}
          onArchive={() => callbacks.onArchiveSession(row.id, row)}
          onBranch={callbacks.onBranchSession ? () => callbacks.onBranchSession?.(row.id, row.profile, row) : undefined}
          onDelete={() => callbacks.onDeleteSession(row.id, row)}
          onPin={() => pinSession(sessionPinId(row))}
          onResume={() => callbacks.onResumeSession(row.id, row)}
          onToggleUnread={() => callbacks.toggleUnread(row.id, row)}
          session={row}
          unread={false}
        />
      ))}
      {hasMore && (
        <button
          className="mt-0.5 flex h-6 w-full items-center px-2 text-left text-xs text-(--ui-text-tertiary) hover:text-foreground"
          data-slot={moreSlot}
          disabled={loading}
          onClick={onLoadMore}
          type="button"
        >
          {loading ? t.sidebar.loading : sc.showMore}
        </button>
      )}
    </>
  )
}

function ClassicFlatSettledShelf({ callbacks }: { callbacks: SettledRowCallbacks }) {
  const { t } = useI18n()
  const sc = settledCopy(t)
  const settledSessions = useStore($settledSessions)
  const settledSlice = useStore($settledSliceState)
  const settledCountsByOwner = useStore($settledCountsByOwner)
  const flatSettledExpanded = useStore($flatSettledExpanded)
  const draggingSession = useStore($sessionTileDragging)

  if (totalSettledCount() === 0 && !flatSettledExpanded && !draggingSession) {
    return null
  }

  const visibleCount = Math.max(
    Object.values(settledCountsByOwner).reduce((sum, n) => sum + n, 0),
    settledSessions.length
  )

  return (
    <div className="mt-1 px-1" data-slot="classic-flat-settled-shelf">
      <button
        aria-expanded={flatSettledExpanded}
        className="flex h-6 w-full items-center gap-1.5 rounded-md px-1.5 text-left text-[0.75rem] text-(--ui-text-tertiary) hover:bg-(--ui-control-hover-background) hover:text-foreground data-[session-drop-hover=true]:outline-2 data-[session-drop-hover=true]:-outline-offset-2 data-[session-drop-hover=true]:outline-sidebar-ring"
        data-session-settle-drop="global"
        data-slot="classic-flat-settled-toggle"
        onClick={() => {
          const next = !flatSettledExpanded
          $flatSettledExpanded.set(next)

          if (next && !settledSlice.loaded && !settledSlice.loading) {
            void loadSettledSessions({ reset: true })
          }
        }}
        type="button"
      >
        {flatSettledExpanded ? (
          <ChevronDown aria-hidden className="size-3 shrink-0" />
        ) : (
          <ChevronRight aria-hidden className="size-3 shrink-0" />
        )}
        <Check aria-hidden className="size-3 shrink-0" />
        <span className="truncate">{sc.settledCount(visibleCount)}</span>
      </button>
      {flatSettledExpanded && (
        <div className="mt-0.5 flex flex-col gap-px" data-slot="classic-flat-settled-body">
          <SettledDisclosureRows
            callbacks={callbacks}
            hasMore={settledSlice.hasMore}
            loading={settledSlice.loading}
            moreSlot="classic-flat-settled-more"
            onLoadMore={() => void loadSettledSessions()}
            sessions={settledSessions}
          />
        </div>
      )}
    </div>
  )
}

function ClassicProjectSettledShelf({
  activeConnectionId,
  callbacks,
  displayScope,
  enteredProject
}: {
  activeConnectionId: null | string | undefined
  callbacks: SettledRowCallbacks
  displayScope: string
  enteredProject: SidebarProjectTree
}) {
  const { t } = useI18n()
  const sc = settledCopy(t)
  const projectSettledCounts = useStore($projectSettledCounts)
  const projectSettledSlices = useStore($projectSettledSlices)
  const draggingSession = useStore($sessionTileDragging)
  const [open, setOpen] = useState(false)

  const projOwner = {
    connectionId: enteredProject.connectionId ?? activeConnectionId ?? null,
    profile: enteredProject.profile ?? (displayScope === ALL_PROFILES ? 'default' : displayScope)
  }
  const projKey = projectSettledKey(projOwner.connectionId, projOwner.profile, enteredProject.id)
  const projSlice = projectSettledSlices[projKey]
  const projCount = Math.max(
    projectSettledCounts[projKey] ?? enteredProject.settledCount ?? enteredProject.settled_count ?? 0,
    projSlice?.sessions.length ?? 0
  )

  if (projCount === 0 && !open && !draggingSession) {
    return null
  }

  return (
    <div className="mt-1 px-1" data-slot="classic-project-settled-shelf">
      <button
        aria-expanded={open}
        className="flex h-6 w-full items-center gap-1.5 rounded-md px-1.5 text-left text-[0.75rem] text-(--ui-text-tertiary) hover:bg-(--ui-control-hover-background) hover:text-foreground data-[session-drop-hover=true]:outline-2 data-[session-drop-hover=true]:-outline-offset-2 data-[session-drop-hover=true]:outline-sidebar-ring"
        data-session-settle-drop={`project:${enteredProject.id}`}
        data-slot="classic-project-settled-toggle"
        onClick={() => {
          const next = !open
          setOpen(next)

          if (next && !projSlice?.loaded && !projSlice?.loading) {
            void loadProjectSettledSessions(projOwner, enteredProject.id)
          }
        }}
        type="button"
      >
        {open ? (
          <ChevronDown aria-hidden className="size-3 shrink-0" />
        ) : (
          <ChevronRight aria-hidden className="size-3 shrink-0" />
        )}
        <Check aria-hidden className="size-3 shrink-0" />
        <span className="truncate">{sc.settledCount(projCount)}</span>
      </button>
      {open && (
        <div className="mt-0.5 flex flex-col gap-px" data-slot="classic-project-settled-body">
          <SettledDisclosureRows
            callbacks={callbacks}
            hasMore={Boolean(projSlice?.hasMore)}
            loading={Boolean(projSlice?.loading)}
            moreSlot="classic-project-settled-more"
            onLoadMore={() => void loadProjectSettledSessions(projOwner, enteredProject.id)}
            sessions={projSlice?.sessions ?? []}
          />
        </div>
      )}
    </div>
  )
}

export function useClassicArchiveAndSettledPool(
  sessions: SessionInfo[],
  showArchived: boolean,
  showSettled: boolean
): SessionInfo[] {
  const archivedSessions = useStore($archivedSessions)
  const settledSessions = useStore($settledSessions)

  useEffect(() => {
    if (showArchived) {
      void loadArchivedSessions()
    }
  }, [showArchived])

  useEffect(() => {
    if (showSettled) {
      void loadSettledSessions({ reset: true })
    }
  }, [showSettled])

  return showArchived ? archivedSessions : showSettled ? settledSessions : sessions
}

export interface ClassicSidebarFooterProps extends SettledRowCallbacks {
  activeConnectionId: null | string | undefined
  agentsGrouped: boolean
  displayScope: string
  enteredProject: SidebarProjectTree | null | undefined
  hasMoreSessions: boolean
  inProject: boolean
  onLoadMoreRecents: () => Promise<void> | void
  recentsLoadMorePending: boolean
  sessionsLoading: boolean
  showArchived: boolean
  showSessionSkeletons: boolean
  showSettled: boolean
  trimmedQuery: string
}

export function ClassicSidebarFooter({
  activeConnectionId,
  activeSidebarSessionId,
  agentsGrouped,
  cardRows,
  displayScope,
  enteredProject,
  hasMoreSessions,
  inProject,
  onArchiveSession,
  onBranchSession,
  onDeleteSession,
  onLoadMoreRecents,
  onResumeSession,
  recentsLoadMorePending,
  sessionsLoading,
  showArchived,
  showSessionSkeletons,
  showSettled,
  toggleUnread,
  trimmedQuery
}: ClassicSidebarFooterProps) {
  const { t } = useI18n()
  const sc = settledCopy(t)
  const settledSlice = useStore($settledSliceState)

  if (showSettled) {
    if (!settledSlice.hasMore) {
      return null
    }

    return (
      <button
        className="mt-0.5 flex h-7 w-full items-center gap-1.5 rounded-md px-2 text-left text-xs text-(--ui-text-tertiary) hover:bg-(--ui-control-hover-background) hover:text-foreground"
        data-slot="classic-settled-filter-more"
        disabled={settledSlice.loading}
        onClick={() => void loadSettledSessions()}
        type="button"
      >
        {settledSlice.loading ? t.sidebar.loading : sc.showMore}
      </button>
    )
  }

  const callbacks: SettledRowCallbacks = {
    activeSidebarSessionId,
    cardRows,
    onArchiveSession,
    onBranchSession,
    onDeleteSession,
    onResumeSession,
    toggleUnread
  }

  return (
    <>
      {!agentsGrouped && !showSessionSkeletons && hasMoreSessions ? (
        <SidebarLoadMoreRow
          loading={sessionsLoading || recentsLoadMorePending}
          onClick={() => void onLoadMoreRecents()}
          step={0}
        />
      ) : null}
      {!showArchived && !trimmedQuery && !inProject && <ClassicFlatSettledShelf callbacks={callbacks} />}
      {!showArchived && inProject && enteredProject && (
        <ClassicProjectSettledShelf
          activeConnectionId={activeConnectionId}
          callbacks={callbacks}
          displayScope={displayScope}
          enteredProject={enteredProject}
        />
      )}
    </>
  )
}
