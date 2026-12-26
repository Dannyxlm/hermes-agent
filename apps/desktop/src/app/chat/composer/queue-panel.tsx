import { useState } from 'react'

import { StatusRow } from '@/components/chat/status-row'
import { StatusSection } from '@/components/chat/status-section'
import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'
import { Tip } from '@/components/ui/tooltip'
import { type Translations, useI18n } from '@/i18n'
import { CornerDownLeft, iconSize, Pencil, SteeringWheel } from '@/lib/icons'
import { cn } from '@/lib/utils'
import { isSteerableEntry, type QueuedPromptEntry } from '@/store/composer-queue'

export interface QueueRecovery {
  count: number
  restore?: () => void
}

interface QueuePanelProps {
  recovery?: QueueRecovery
  busy: boolean
  editingId: null | string
  entries: QueuedPromptEntry[]
  onDelete: (id: string) => void
  /** Acknowledge a turn the gateway lost across a restart (`unknown` row) so
   *  the queued turns behind it flow again. Absent on non-canonical hosts. */
  onDiscardLost?: (id: string) => void
  onRefresh?: (id: string) => void
  onEdit: (entry: QueuedPromptEntry) => void
  /** Lift a park (explicit Stop/Esc halt) and let the queue flow again. */
  onResume: () => void
  onSendNow: (id: string) => void
  /** Deliver an entry as a mid-turn redirect (no interrupt). Absent when the
   *  host has no steer path — the affordance hides rather than dead-clicks. */
  onSteerNow?: (id: string) => void
  /** True after an explicit halt: entries wait until resumed / sent / edited. */
  parked: boolean
}

const entryPreview = (entry: QueuedPromptEntry, c: Translations['composer']) =>
  entry.observedUnknown && !entry.text && !entry.attachments.length ? c.queueUpdates : entry.displayKind === 'hidden'
    ? c.hiddenQueued
    : (entry.displayText ?? entry.text).trim() || (entry.attachments.length > 0 ? c.attachmentOnly : c.emptyTurn)

/** A preview long enough (or multiline enough) that two lines may still hide
 *  part of it — the entry gets an in-place expand/collapse toggle (#45664). */
const shouldOfferExpandedPreview = (preview: string) => preview.length > 140 || preview.includes('\n')

const queueDismissible = (entry: QueuedPromptEntry) =>
  entry.queueReceipt?.status !== 'queued' && !(entry.serverStatus === 'unknown' && entry.serverControls?.length === 0)

const queueNeedsAttention = (entry: QueuedPromptEntry) =>
  entry.manualOnly || entry.serverStatus === 'unknown' || entry.serverStatus === 'started' ||
  Boolean(entry.queueReceipt && entry.queueReceipt.status !== 'queued')

function queueCanSteer(entry: QueuedPromptEntry): boolean {
  return entry.serverStatus ? Boolean(entry.serverControls?.includes('steer')) : isSteerableEntry(entry)
}

function QueueReceiptNote({ entry, c }: { entry: QueuedPromptEntry; c: Translations['composer'] }) {
  const note = entry.queueReceipt?.status === 'terminal' ? c.queueRestartCancelled
    : entry.queueReceipt?.status === 'unknown' ? c.queueRestartUnknown : null

  return note ? <p className="text-xs text-muted-foreground">{note}</p> : null
}

export function QueuePanel({
  busy,
  editingId,
  entries,
  onDelete,
  onDiscardLost,
  onRefresh,
  onEdit,
  onResume,
  onSendNow,
  onSteerNow,
  parked,
  recovery
}: QueuePanelProps) {
  const { t } = useI18n()
  const c = t.composer
  const [expandedIds, setExpandedIds] = useState<ReadonlySet<string>>(() => new Set())

  const toggleExpanded = (id: string) => {
    setExpandedIds(current => {
      const next = new Set(current)

      if (next.has(id)) {
        next.delete(id)
      } else {
        next.add(id)
      }

      return next
    })
  }

  if (entries.length === 0 && !recovery) {
    return null
  }

  const recoveryRow = recovery && (
    <StatusRow
      trailing={recovery.restore
        ? <Button onClick={recovery.restore} size="micro" type="button" variant="text">{t.zones.restore}</Button>
        : <span>{t.desktop.sessionUnavailable}</span>}
      trailingVisible
    >
      {c.queuedPaused(recovery.count)}
    </StatusRow>
  )

  const renderRow = (entry: QueuedPromptEntry) => {
    const isEditing = editingId === entry.id
    const attachmentsCount = entry.attachments.length
    const [icon, tone] = entry.automatic ? ['robot', 'text-muted-foreground/75'] : ['comment', 'text-foreground/92']

    // Steer only surfaces where it can actually deliver: a live turn to
    // redirect and an entry the redirect can carry (text-only, no slash).
    // A server row can be steered only when its owner serves the verb for it.
    const canSteer = busy && Boolean(onSteerNow) && queueCanSteer(entry)

    // The owner died mid-turn and recovered this row as `unknown`: the
    // FIFO behind it is paused until someone acknowledges the loss.
    const lost = entry.serverStatus === 'unknown'
    const preview = entryPreview(entry, c)
    const canExpand = shouldOfferExpandedPreview(preview)
    const isExpanded = expandedIds.has(entry.id)

    return (
      <StatusRow
        className={cn(
          isEditing &&
            'ring-1 ring-inset ring-[color-mix(in_srgb,var(--dt-composer-ring)_40%,transparent)] bg-accent/25'
        )}
        dismiss={!queueDismissible(entry) ? undefined : { label: entry.serverStatus === 'started' ? c.stop : c.queueDelete, onDismiss: () => onDelete(entry.id) }}
        key={entry.id}
        leading={<Codicon className="text-muted-foreground/70" name={icon} size="0.8rem" />}
        trailing={
          <>
            {canExpand && (
              <Tip label={isExpanded ? c.queueCollapse : c.queueExpand}>
                <Button
                  aria-expanded={isExpanded}
                  aria-label={isExpanded ? c.queueCollapse : c.queueExpand}
                  className="size-5 rounded-md"
                  onClick={() => toggleExpanded(entry.id)}
                  size="icon-xs"
                  type="button"
                  variant="ghost"
                >
                  <Codicon
                    className={cn('transition-transform', isExpanded && 'rotate-180')}
                    name="chevron-down"
                    size={iconSize.xs}
                  />
                </Button>
              </Tip>
            )}
            {renderEntryActions({
              busy,
              c,
              editingId,
              entry,
              isEditing,
              lost,
              onDiscardLost,
              onRefresh,
              refreshLabel: t.common.refresh,
              onEdit,
              onSendNow,
              onSteerNow,
              canSteer
            })}
          </>
        }
        trailingVisible={isEditing || lost}
      >
        <div className="min-w-0 flex-1">
          <p
            className={cn(
              'text-[0.73rem] leading-4',
              tone,
              isExpanded ? 'max-h-40 overflow-y-auto whitespace-pre-wrap pr-1' : 'line-clamp-2 break-words'
            )}
          >
            {preview}
          </p>
          <QueueReceiptNote c={c} entry={entry} />
          {(entry.automatic || attachmentsCount > 0 || isEditing || lost || entry.manualOnly) && (
            <div className="mt-0.5 flex items-center gap-1.5 text-[0.64rem] text-muted-foreground/75">
              {entry.automatic && <span>{c.queueAutomaticNote}</span>}
              {lost && <span data-slot="queue-lost-note">{c.queueLostNote}</span>}
              {entry.manualOnly && <span>{c.queuedPaused(1)}</span>}
              {attachmentsCount > 0 && <span>{c.attachments(attachmentsCount)}</span>}
              {isEditing && (
                <span className="text-[color-mix(in_srgb,var(--dt-composer-ring)_78%,var(--muted-foreground))]">
                  {c.editingInComposer}
                </span>
              )}
            </div>
          )}
        </div>
      </StatusRow>
    )
  }

  // A lost (`unknown`) turn pauses the FIFO until someone acknowledges it: its card and Discard
  // must be on screen without expanding the section, and the header names the pause (#134889 NF2).
  const attentionEntries = entries.filter(queueNeedsAttention)
  const paused = parked || entries.some(entry => entry.serverStatus === 'unknown')
  const automaticCount = entries.filter(entry => entry.automatic).length
  const baseLabel =
    recovery || entries.some(entry => entry.manualOnly || entry.queueReceipt || entry.serverStatus === 'started')
      ? c.queueUpdates
      : paused
        ? c.queuedPaused(entries.length)
        : c.queued(entries.length)
  const label = automaticCount > 0 ? `${baseLabel} · ${c.queuedAutomatic(automaticCount)}` : baseLabel

  return (
    <StatusSection
      accessory={
        parked ? (
          <Tip label={c.queueResumeTip}>
            <Button
              className="text-muted-foreground/75 hover:text-foreground/90"
              onClick={onResume}
              size="micro"
              type="button"
              variant="text"
            >
              {c.queueResume}
            </Button>
          </Tip>
        ) : undefined
      }
      icon={<Codicon className="text-muted-foreground/70" name={paused ? 'debug-pause' : 'layers'} size="0.8rem" />}
      label={label}
      preview={recovery || attentionEntries.length > 0 ? <>{recoveryRow}{attentionEntries.map(renderRow)}</> : undefined}
    >
      {recoveryRow}
      {entries.map(renderRow)}
    </StatusSection>
  )
}

interface EntryActionsArgs {
  refreshLabel: string
  busy: boolean
  c: Translations['composer']
  canSteer: boolean
  editingId: null | string
  entry: QueuedPromptEntry
  isEditing: boolean
  lost: boolean
  onDiscardLost?: (id: string) => void
  onRefresh?: (id: string) => void
  onEdit: (entry: QueuedPromptEntry) => void
  onSendNow: (id: string) => void
  onSteerNow?: (id: string) => void
}

/** Per-row trailing actions: discard for a lost row, else edit/steer/send for a local one. A
 *  server row gets only the edit/steer its owner serves, never send-next: reordering it would
 *  break the owner's one FIFO. */
function renderEntryActions({
  refreshLabel,
  busy,
  c,
  canSteer,
  editingId,
  entry,
  isEditing,
  lost,
  onDiscardLost,
  onRefresh,
  onEdit,
  onSendNow,
  onSteerNow
}: EntryActionsArgs) {
  return lost && onDiscardLost && (!entry.serverControls || entry.serverControls.includes('resolve_unknown')) ? (
    <Tip label={c.queueLostDiscardTip}>
      <Button
        aria-label={c.queueLostDiscard}
        className="h-5 rounded-md px-1.5 text-[0.66rem]"
        data-slot="queue-lost-discard"
        onClick={() => onDiscardLost(entry.id)}
        size="micro"
        type="button"
        variant="text"
      >
        {c.queueLostDiscard}
      </Button>
    </Tip>
  ) : (
    <>
      {onRefresh && entry.serverExecutionGeneration !== undefined && (
        <Button aria-label={refreshLabel} onClick={() => onRefresh(entry.id)} size="micro" type="button" variant="text">
          {refreshLabel}
        </Button>
      )}
      {(!entry.serverStatus || entry.serverControls?.includes('replace')) && (
        <Tip label={c.queueEdit}>
          <Button
            aria-label={c.queueEdit}
            className="size-5 rounded-md"
            disabled={Boolean(editingId) && !isEditing}
            onClick={() => onEdit(entry)}
            size="icon-xs"
            type="button"
            variant="ghost"
          >
            <Pencil className={iconSize.xs} />
          </Button>
        </Tip>
      )}
      {canSteer && (
        <Tip label={c.queueSteer}>
          <Button
            aria-label={c.queueSteer}
            className="size-5 rounded-md"
            disabled={isEditing}
            onClick={() => onSteerNow?.(entry.id)}
            size="icon-xs"
            type="button"
            variant="ghost"
          >
            <SteeringWheel className={iconSize.xs} />
          </Button>
        </Tip>
      )}
      {!entry.serverStatus && (
        <Tip label={busy ? c.queueSendNext : c.queueSend}>
          <Button
            aria-label={busy ? c.queueSendNext : c.queueSend}
            className="size-5 rounded-md"
            disabled={isEditing || Boolean(busy && entry.manualOnly)}
            onClick={() => onSendNow(entry.id)}
            size="icon-xs"
            type="button"
            variant="ghost"
          >
            <CornerDownLeft className={iconSize.xs} />
          </Button>
        </Tip>
      )}
    </>
  )
}
