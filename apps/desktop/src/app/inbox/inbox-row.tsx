import type * as React from 'react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { RowButton } from '@/components/ui/row-button'
import { Tip } from '@/components/ui/tooltip'
import type { InboxCopy } from '@/i18n/types_inbox'
import { Check, iconSize } from '@/lib/icons'
import { relativeTime } from '@/lib/time'
import { cn } from '@/lib/utils'
import {
  hasPendingAsk,
  type InboxAttention,
  type InboxItem,
  isChatInboxItem,
  isInboxItemSettleable
} from '@/store/inbox'

interface InboxRowProps {
  copy: InboxCopy
  fallbackChatTitle: string
  item: InboxItem
  locale: string
  now: number
  onOpen: (item: InboxItem) => void
  onSettleOne: (event: React.MouseEvent, item: InboxItem) => void
  onToggleRead: (event: React.MouseEvent, item: InboxItem) => void
  settleAvailable: boolean
  showKindBadge: boolean
}

function attentionBadgeLabel(attention: InboxAttention, copy: InboxCopy): string {
  const labels: Record<InboxAttention['kind'], string> = {
    approval: copy.attentionApproval,
    clarify: copy.attentionClarify,
    input: copy.attentionInput
  }

  return labels[attention.kind]
}

function stopActionKey(event: React.KeyboardEvent): void {
  if (event.key === 'Enter' || event.key === ' ') {
    event.stopPropagation()
  }
}

function dotToneClass(unread: boolean, pendingAsk: boolean): string {
  if (unread) {
    return 'bg-(--ui-success)'
  }

  return pendingAsk ? 'bg-ds-warning' : 'bg-transparent'
}

function doneLabels(item: InboxItem, pendingAsk: boolean, copy: InboxCopy): { aria: string; tip: string } {
  if (pendingAsk) {
    return { aria: copy.pendingAskTooltip, tip: copy.pendingAskTooltip }
  }

  if (item.running) {
    return { aria: copy.stillRunning, tip: copy.stillRunning }
  }

  return { aria: copy.done, tip: copy.doneTooltip }
}

function InboxRowBadges({
  copy,
  isChat,
  item,
  pendingAsk,
  showKindBadge
}: {
  copy: InboxCopy
  isChat: boolean
  item: InboxItem
  pendingAsk: boolean
  showKindBadge: boolean
}) {
  return (
    <>
      {pendingAsk && item.attention && (
        <Badge size="xs" variant={item.attention.kind === 'approval' ? 'warn' : 'default'}>
          {attentionBadgeLabel(item.attention, copy)}
        </Badge>
      )}
      {item.running && (
        <Badge size="xs" variant="warn">
          {copy.running}
        </Badge>
      )}
      {showKindBadge && (
        <Badge size="xs" variant="muted">
          {isChat ? copy.kindChat : copy.kindScheduled}
        </Badge>
      )}
    </>
  )
}

function InboxRowActions({
  copy,
  item,
  onSettleOne,
  onToggleRead,
  pendingAsk,
  settleAvailable
}: {
  copy: InboxCopy
  item: InboxItem
  onSettleOne: (event: React.MouseEvent, item: InboxItem) => void
  onToggleRead: (event: React.MouseEvent, item: InboxItem) => void
  pendingAsk: boolean
  settleAvailable: boolean
}) {
  const settleable = isInboxItemSettleable(item)
  const readLabel = item.unread ? copy.markRead : copy.markUnread
  const doneCopy = doneLabels(item, pendingAsk, copy)

  return (
    <div
      className="pointer-events-none absolute top-2 right-3 flex items-center gap-0.5 opacity-0 transition-opacity group-hover:pointer-events-auto group-hover:opacity-100 group-focus-within:pointer-events-auto group-focus-within:opacity-100"
      data-inbox-row-actions=""
      onClick={event => event.stopPropagation()}
      onKeyDown={stopActionKey}
      onPointerDown={event => event.stopPropagation()}
    >
      <Tip label={readLabel}>
        <Button
          aria-label={readLabel}
          className="size-6 rounded-md text-(--ui-text-tertiary) hover:bg-(--ui-control-active-background) hover:text-foreground focus-visible:bg-(--ui-control-active-background) focus-visible:text-foreground"
          onClick={event => onToggleRead(event, item)}
          size="icon"
          variant="ghost"
        >
          <Codicon name={item.unread ? 'mail-read' : 'mail'} size="0.875rem" />
        </Button>
      </Tip>
      {settleAvailable && (
        <Tip label={doneCopy.tip}>
          <span className="inline-flex">
            <Button
              aria-label={doneCopy.aria}
              className="size-6 rounded-md text-(--ui-text-tertiary) hover:bg-(--ui-control-active-background) hover:text-foreground focus-visible:bg-(--ui-control-active-background) focus-visible:text-foreground"
              disabled={!settleable}
              onClick={event => onSettleOne(event, item)}
              size="icon"
              variant="ghost"
            >
              <Check className={iconSize.sm} />
            </Button>
          </span>
        </Tip>
      )}
    </div>
  )
}

export function InboxRow({
  copy,
  fallbackChatTitle,
  item,
  locale,
  now,
  onOpen,
  onSettleOne,
  onToggleRead,
  settleAvailable,
  showKindBadge
}: InboxRowProps) {
  const isChat = isChatInboxItem(item)
  const pendingAsk = hasPendingAsk(item)
  const displayTitle = isChat ? item.title || item.job_name || fallbackChatTitle : item.job_name
  const emphasized = item.unread || pendingAsk

  return (
    <li className="group relative" data-inbox-kind={isChat ? 'chat' : 'scheduled'}>
      <RowButton
        className="flex w-full items-start gap-2.5 rounded-(--portal-radius-settings-card,var(--radius-xl)) bg-(--ui-bg-card) px-4 py-3 text-left group-hover:bg-[image:linear-gradient(var(--portal-surface-row-hover,var(--chrome-action-hover)),var(--portal-surface-row-hover,var(--chrome-action-hover)))] hover:bg-[image:linear-gradient(var(--portal-surface-row-hover,var(--chrome-action-hover)),var(--portal-surface-row-hover,var(--chrome-action-hover)))] focus-visible:bg-[image:linear-gradient(var(--portal-surface-row-hover,var(--chrome-action-hover)),var(--portal-surface-row-hover,var(--chrome-action-hover)))] focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring/40"
        onClick={() => onOpen(item)}
      >
        <span
          aria-label={item.unread ? copy.unread : undefined}
          className={cn('mt-1.5 size-1.5 shrink-0 rounded-full', dotToneClass(item.unread, pendingAsk))}
          role={item.unread ? 'status' : undefined}
        />
        <span className="flex min-w-0 flex-1 flex-col gap-0.5">
          <span className="flex min-w-0 items-center gap-2">
            <span
              className={cn(
                'min-w-0 truncate text-[0.8125rem]',
                emphasized ? 'font-semibold text-foreground' : 'font-medium text-(--ui-text-secondary)'
              )}
            >
              {displayTitle}
            </span>
            <InboxRowBadges
              copy={copy}
              isChat={isChat}
              item={item}
              pendingAsk={pendingAsk}
              showKindBadge={showKindBadge}
            />
            <span className="ml-auto min-w-14 shrink-0 text-right text-[0.6875rem] text-(--ui-text-tertiary) tabular-nums transition-opacity group-hover:opacity-0 group-focus-within:opacity-0">
              {relativeTime(item.delivered_at * 1000, now, locale)}
            </span>
          </span>
          <span className="line-clamp-2 text-xs leading-relaxed text-(--ui-text-tertiary)">
            {item.preview || copy.noPreview}
          </span>
        </span>
      </RowButton>
      <InboxRowActions
        copy={copy}
        item={item}
        onSettleOne={onSettleOne}
        onToggleRead={onToggleRead}
        pendingAsk={pendingAsk}
        settleAvailable={settleAvailable}
      />
    </li>
  )
}
