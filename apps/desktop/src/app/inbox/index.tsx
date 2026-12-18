import './inbox.css'

import { useStore } from '@nanostores/react'
import type * as React from 'react'
import { useEffect, useState } from 'react'
import { useNavigate } from 'react-router'

import { TitlebarIcon } from '@/app/shell/titlebar-icon'
import { PageLoader } from '@/components/page-loader'
import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { EmptyState } from '@/components/ui/empty-state'
import { ErrorState } from '@/components/ui/error-state'
import { Tip } from '@/components/ui/tooltip'
import { useI18n } from '@/i18n'
import type { InboxCopy } from '@/i18n/types_inbox'
import { MINUTE } from '@/lib/time'
import { cn } from '@/lib/utils'
import {
  $inboxCounts,
  $inboxItems,
  $inboxLoaded,
  $inboxLoadError,
  $inboxSettleAvailable,
  $inboxTab,
  $inboxUnifiedAvailable,
  clearReadInboxItems,
  filterInboxItemsByTab,
  type InboxCounts,
  type InboxItem,
  type InboxScopeTab,
  type InboxSettleResult,
  isChatInboxItem,
  isInboxItemClearableRead,
  isInboxItemSettleable,
  markAllInboxRead,
  markInboxItemRead,
  markInboxItemsUnread,
  refreshInbox,
  setInboxTab,
  settleInboxItem,
  unsettleInboxItems
} from '@/store/inbox'
import { notify, notifyError } from '@/store/notifications'
import { $activeGatewayProfile } from '@/store/profile'
import { forgetSessionOwnerHintsForSession, requestSessionResume } from '@/store/session'
import { usePortalShell } from '@/store/shell-variant'
import type { SessionInfo } from '@/types/hermes'

import { openCronRun } from '../cron/open-cron-run'
import { useRefreshHotkey } from '../hooks/use-refresh-hotkey'
import { openSession, type OpenSessionNavigate } from '../open-session'
import { PageSearchShell } from '../page-search-shell'
import { PageHeader, type PageTab, PageTabs } from '../redesign/page-header'
import { CRON_ROUTE } from '../routes'

import { InboxRow } from './inbox-row'

type InboxRun = Pick<SessionInfo, 'ended_at' | 'id' | 'last_active' | 'profile' | 'scheduler_owned' | 'source'>

type InboxViewProps = React.ComponentProps<'section'>

/** The SessionInfo-shaped row `openCronRun` judges. A finished item is closed
 *  (writable: the first reply continues it). A running item is open and NOT
 *  scheduler-owned, which `isResumableCronRun` reads as view-only: the server
 *  converts only a finished item, so a live composer would just fail on send. */
export function inboxRun(item: InboxItem, profile: string): InboxRun {
  return {
    ended_at: item.running ? null : item.delivered_at,
    id: item.session_id,
    last_active: item.delivered_at,
    profile,
    scheduler_owned: false,
    source: 'cron'
  }
}

function useMinuteClock(): number {
  const [now, setNow] = useState(() => Date.now())

  useEffect(() => {
    const id = window.setInterval(() => setNow(Date.now()), MINUTE)

    return () => window.clearInterval(id)
  }, [])

  return now
}

function openInboxRow(item: InboxItem, profile: string, navigate: OpenSessionNavigate, copy: InboxCopy): void {
  if (isChatInboxItem(item)) {
    forgetSessionOwnerHintsForSession(item.session_id)
    requestSessionResume(item.session_id)
    openSession(item.session_id, navigate)
  } else {
    openCronRun(inboxRun(item, profile), id => {
      forgetSessionOwnerHintsForSession(id)
      requestSessionResume(id)
      openSession(id, navigate)
    })
  }

  if (item.unread) {
    markInboxItemRead(item.session_id).catch(error => notifyError(error, copy.markReadFailed))
  }
}

function notifySettledUndo(result: InboxSettleResult, message: string, copy: InboxCopy): void {
  notify({
    action: {
      label: copy.undo,
      onClick: () => {
        void unsettleInboxItems(
          result.settledIds,
          result.previousUnreadIds,
          result.settledItems,
          result.sidebarSnapshots,
          result.previousPinnedIds
        ).catch(error => notifyError(error, copy.undoFailed))
      }
    },
    durationMs: 6_000,
    kind: 'info',
    message
  })
}

function buildScopeTabs(
  unifiedAvailable: boolean,
  loaded: boolean,
  counts: InboxCounts,
  visibleLength: number,
  copy: InboxCopy
): PageTab[] {
  if (!unifiedAvailable) {
    return [{ id: 'scheduled', label: copy.title, meta: loaded ? visibleLength : null }]
  }

  return [
    { id: 'all', label: copy.tabAll, meta: loaded ? counts.all : null },
    { id: 'chats', label: copy.tabChats, meta: loaded ? counts.chats : null },
    { id: 'scheduled', label: copy.tabScheduled, meta: loaded ? counts.scheduled : null }
  ]
}

function handleScopeTabChange(id: string): void {
  if (id === 'all' || id === 'chats' || id === 'scheduled') {
    setInboxTab(id)
  }
}

function InboxHeaderControls({
  clearableReadCount,
  clearingRead,
  copy,
  markingAllRead,
  onClearRead,
  onMarkAllRead,
  onRefresh,
  refreshing,
  settleAvailable,
  unreadCount
}: {
  clearableReadCount: number
  clearingRead: boolean
  copy: InboxCopy
  markingAllRead: boolean
  onClearRead: () => void
  onMarkAllRead: () => void
  onRefresh: () => void
  refreshing: boolean
  settleAvailable: boolean
  unreadCount: number
}) {
  return (
    <div className="flex shrink-0 items-center gap-1.5">
      <Button
        className="h-7 gap-1.5 px-2.5 text-xs text-(--ui-text-secondary) hover:bg-(--chrome-action-hover) hover:text-foreground"
        disabled={markingAllRead || unreadCount === 0}
        onClick={onMarkAllRead}
        size="sm"
        variant="ghost"
      >
        <Codicon name="mail-read" size="0.875rem" />
        <span>{copy.markAllRead}</span>
      </Button>
      {settleAvailable && (
        <Button
          className="h-7 gap-1.5 px-2.5 text-xs text-(--ui-text-secondary) hover:bg-(--chrome-action-hover) hover:text-foreground"
          disabled={clearingRead || clearableReadCount === 0}
          onClick={onClearRead}
          size="sm"
          variant="ghost"
        >
          <Codicon name="clear-all" size="0.875rem" />
          <span>{copy.clearRead}</span>
        </Button>
      )}
      <Tip label={refreshing ? copy.refreshing : copy.refresh}>
        <Button
          aria-label={refreshing ? copy.refreshing : copy.refresh}
          className="text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground"
          disabled={refreshing}
          onClick={onRefresh}
          size="icon-titlebar"
          variant="ghost"
        >
          {refreshing ? <TitlebarIcon name="loading" spinning /> : <TitlebarIcon name="refresh" />}
        </Button>
      </Tip>
    </div>
  )
}

function InboxBody({
  activeTab,
  copy,
  cronNavLabel,
  fallbackChatTitle,
  loadError,
  loaded,
  locale,
  now,
  onOpen,
  onOpenCron,
  onRefresh,
  onSettleOne,
  onToggleRead,
  refreshing,
  retryLabel,
  settleAvailable,
  showKindBadge,
  visibleItems
}: {
  activeTab: InboxScopeTab
  copy: InboxCopy
  cronNavLabel: string
  fallbackChatTitle: string
  loadError: boolean
  loaded: boolean
  locale: string
  now: number
  onOpen: (item: InboxItem) => void
  onOpenCron: () => void
  onRefresh: () => void
  onSettleOne: (event: React.MouseEvent, item: InboxItem) => void
  onToggleRead: (event: React.MouseEvent, item: InboxItem) => void
  refreshing: boolean
  retryLabel: string
  settleAvailable: boolean
  showKindBadge: boolean
  visibleItems: InboxItem[]
}) {
  if (!loaded && loadError) {
    return (
      <div className="grid h-full place-items-center px-6">
        <ErrorState title={copy.loadFailed}>
          <Button disabled={refreshing} onClick={onRefresh} size="sm" variant="outline">
            {retryLabel}
          </Button>
        </ErrorState>
      </div>
    )
  }

  if (!loaded) {
    return <PageLoader label={copy.loading} />
  }

  if (visibleItems.length === 0) {
    if (activeTab === 'chats') {
      return (
        <div className="grid h-full place-items-center px-6" data-page-surface="">
          <EmptyState description={copy.emptyChatsDesc} title={copy.emptyChatsTitle} />
        </div>
      )
    }

    return (
      <div className="grid h-full place-items-center px-6" data-page-surface="">
        <EmptyState
          action={
            <Button onClick={onOpenCron} size="sm" variant="outline">
              {cronNavLabel}
            </Button>
          }
          description={copy.emptyDesc}
          title={copy.emptyTitle}
        />
      </div>
    )
  }

  return (
    <div className="h-full overflow-y-auto [scrollbar-gutter:stable]">
      <ul className="mx-auto flex max-w-3xl flex-col gap-2 px-3 pt-1 pb-3">
        {visibleItems.map(item => (
          <InboxRow
            copy={copy}
            fallbackChatTitle={fallbackChatTitle}
            item={item}
            key={item.session_id}
            locale={locale}
            now={now}
            onOpen={onOpen}
            onSettleOne={onSettleOne}
            onToggleRead={onToggleRead}
            settleAvailable={settleAvailable}
            showKindBadge={showKindBadge}
          />
        ))}
      </ul>
    </div>
  )
}

export function InboxView(props: InboxViewProps) {
  const { locale, t } = useI18n()
  const navigate = useNavigate()
  const copy = t.inbox
  const items = useStore($inboxItems)
  const counts = useStore($inboxCounts)
  const tab = useStore($inboxTab)
  const unifiedAvailable = useStore($inboxUnifiedAvailable)
  const loaded = useStore($inboxLoaded)
  const loadError = useStore($inboxLoadError)
  const settleAvailable = useStore($inboxSettleAvailable)
  const profile = useStore($activeGatewayProfile)
  const now = useMinuteClock()
  const [refreshing, setRefreshing] = useState(false)
  const [markingAllRead, setMarkingAllRead] = useState(false)
  const [clearingRead, setClearingRead] = useState(false)

  const activeTab: InboxScopeTab = unifiedAvailable ? tab : 'scheduled'
  const visibleItems = filterInboxItemsByTab(items, activeTab)
  const unreadCount = visibleItems.filter(item => item.unread).length
  const clearableReadCount = visibleItems.filter(isInboxItemClearableRead).length
  const showKindBadge = unifiedAvailable && activeTab === 'all' && counts.chats > 0 && counts.scheduled > 0

  const refresh = async () => {
    setRefreshing(true)

    try {
      await refreshInbox()
    } finally {
      setRefreshing(false)
    }
  }

  useRefreshHotkey(() => void refresh())

  useEffect(() => {
    void refreshInbox()
  }, [])

  const open = (item: InboxItem) => openInboxRow(item, profile, navigate, copy)

  const handleToggleRead = (event: React.MouseEvent, item: InboxItem) => {
    event.stopPropagation()
    const nextRead = item.unread

    void markInboxItemRead(item.session_id, nextRead).catch(error =>
      notifyError(error, nextRead ? copy.markReadFailed : copy.markUnreadFailed)
    )
  }

  const handleSettleOne = (event: React.MouseEvent, item: InboxItem) => {
    event.stopPropagation()

    if (!isInboxItemSettleable(item)) {
      return
    }

    void settleInboxItem(item.session_id)
      .then(result => {
        if (!result.unsupported && result.settledIds.length > 0) {
          notifySettledUndo(result, copy.clearedOne, copy)
        }
      })
      .catch(error => notifyError(error, copy.clearOneFailed))
  }

  const handleMarkAllRead = async () => {
    if (markingAllRead || unreadCount === 0) {
      return
    }

    setMarkingAllRead(true)

    try {
      const result = await markAllInboxRead(activeTab)

      if (result.updatedIds.length > 0) {
        notify({
          action: {
            label: copy.undo,
            onClick: () => {
              void markInboxItemsUnread(result.updatedIds).catch(error => notifyError(error, copy.undoFailed))
            }
          },
          durationMs: 6_000,
          kind: 'info',
          message: copy.markedAllRead(result.updatedIds.length)
        })
      }
    } catch (error) {
      notifyError(error, copy.markAllReadFailed)
    } finally {
      setMarkingAllRead(false)
    }
  }

  const handleClearRead = async () => {
    if (clearingRead || clearableReadCount === 0 || !settleAvailable) {
      return
    }

    setClearingRead(true)

    try {
      const result = await clearReadInboxItems(activeTab)

      if (!result.unsupported && result.settledIds.length > 0) {
        notifySettledUndo(result, copy.clearedRead(result.settledIds.length), copy)
      }
    } catch (error) {
      notifyError(error, copy.clearReadFailed)
    } finally {
      setClearingRead(false)
    }
  }

  const portal = usePortalShell()
  const scopeTabs = buildScopeTabs(unifiedAvailable, loaded, counts, visibleItems.length, copy)
  const headerControls = (
    <InboxHeaderControls
      clearableReadCount={clearableReadCount}
      clearingRead={clearingRead}
      copy={copy}
      markingAllRead={markingAllRead}
      onClearRead={() => void handleClearRead()}
      onMarkAllRead={() => void handleMarkAllRead()}
      onRefresh={() => void refresh()}
      refreshing={refreshing}
      settleAvailable={settleAvailable}
      unreadCount={unreadCount}
    />
  )
  const body = (
    <InboxBody
      activeTab={activeTab}
      copy={copy}
      cronNavLabel={t.sidebar.nav.cron}
      fallbackChatTitle={t.sidebar.row.untitledPlaceholder}
      loaded={loaded}
      loadError={loadError}
      locale={locale}
      now={now}
      onOpen={open}
      onOpenCron={() => navigate(CRON_ROUTE)}
      onRefresh={() => void refresh()}
      onSettleOne={handleSettleOne}
      onToggleRead={handleToggleRead}
      refreshing={refreshing}
      retryLabel={t.common.retry}
      settleAvailable={settleAvailable}
      showKindBadge={showKindBadge}
      visibleItems={visibleItems}
    />
  )

  if (portal) {
    return (
      <section {...props} aria-label={copy.title} className={cn('inbox-page', props.className)} data-page-surface="">
        <div className="inbox-stage page-stage">
          <PageHeader
            actions={headerControls}
            description={visibleItems.length === 0 ? undefined : copy.emptyDesc}
            tabs={
              unifiedAvailable ? (
                <PageTabs
                  label={copy.title}
                  onChange={handleScopeTabChange}
                  tabs={scopeTabs}
                  value={activeTab}
                  variant="segmented"
                />
              ) : undefined
            }
            title={copy.title}
          />
          <div className="inbox-body">{body}</div>
        </div>
      </section>
    )
  }

  return (
    <PageSearchShell
      {...props}
      activeTab={activeTab}
      onTabChange={handleScopeTabChange}
      searchHidden={visibleItems.length === 0}
      searchTrailingAction={headerControls}
      tabs={scopeTabs}
    >
      {body}
    </PageSearchShell>
  )
}
