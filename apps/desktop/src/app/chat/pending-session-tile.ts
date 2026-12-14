import { randomUuid } from '@hermes/shared'
import { atom, type WritableAtom } from 'nanostores'

import { findGroupOfPane } from '@/components/pane-shell/tree/model'
import {
  $layoutTree,
  focusedSessionTabAnchor,
  noteActiveTreeGroup,
  revealTreePane
} from '@/components/pane-shell/tree/store'
import { migrateSessionDraft, requestComposerDraftSync, takeSessionDraft } from '@/store/composer'
import { draftStorageKey } from '@/store/composer-draft-owner'
import { matchingDraftRetry, readDraftRetry, writeDraftRetry } from '@/store/composer-draft-retry'
import { migrateInterruptedTileSends } from '@/store/composer-outbox'
import { migrateQueuedPrompts } from '@/store/composer-queue'
import { $focusedTreePaneId } from '@/store/session-focus'
import {
  $sessionTiles,
  focusOpenSession,
  openSessionTile,
  patchSessionTile,
  type SessionTileWorkspaceScope,
  type TileDock
} from '@/store/session-states'

import { rememberPendingTab } from './pending-session-recovery'

interface Binding {
  storedSessionId: string
  runtimeId: string
}

type DraftPhase = 'creating' | 'failed' | 'interrupted' | 'bound' | { preview: string }

export interface DraftPlacement {
  anchor?: string
  before?: null | string
  cwd: string
  dir: TileDock
  generic: boolean
  canReuse?: () => boolean
  profile: string
  scope: SessionTileWorkspaceScope
}

/** A local layout contribution, never a stored session or a runtime. Only the
 *  owner that creates this draft can satisfy its first submit. */
export interface PendingSessionTile extends DraftPlacement {
  key: string
  pane: string
  $phase: WritableAtom<DraftPhase>
  retry: () => void
  /** Synchronous proof for sends still in asynchronous composer middleware. */
  $binding: WritableAtom<Binding | null>
  failures: number
  claimed?: boolean
  waiting?: (binding: Binding | null) => void
}

export const $pendingSessionTiles = atom<PendingSessionTile[]>([])

export function frontPendingSessionTile(draft: PendingSessionTile) {
  revealTreePane(draft.pane)
  const tree = $layoutTree.get()
  const group = tree && findGroupOfPane(tree, draft.pane)

  if (group) {
    noteActiveTreeGroup(group.id)
  }
}

export function openPendingSessionTile(placement: DraftPlacement, retry: () => void, restoredKey?: string) {
  const key = restoredKey ?? `__new__:tile:${randomUuid()}`
  const draft: PendingSessionTile = {
    ...placement,
    anchor: placement.anchor ?? focusedSessionTabAnchor() ?? undefined,
    $phase: atom<DraftPhase>(restoredKey ? 'interrupted' : 'creating'),
    $binding: atom<Binding | null>(null),
    failures: 0,
    key,
    pane: `session-draft:${key}`,
    retry: () => {
      const phase = draft.$phase.get()

      if ((phase === 'failed' || phase === 'interrupted') && pendingTileOpen(draft)) {
        draft.$phase.set('creating')
        retry()
      }
    }
  }

  $pendingSessionTiles.set([...$pendingSessionTiles.get(), draft])

  if (!restoredKey) {
    frontPendingSessionTile(draft)
  }

  return draft
}

export const pendingTileOpen = (draft: PendingSessionTile) => $pendingSessionTiles.get().includes(draft)

function retire(draft: PendingSessionTile, binding: Binding | null) {
  rememberPendingTab(draft.key)
  $pendingSessionTiles.set($pendingSessionTiles.get().filter(candidate => candidate !== draft))
  draft.waiting?.(binding)
  draft.waiting = undefined
}

export function closePendingSessionTile(key: string) {
  const draft = $pendingSessionTiles.get().find(candidate => candidate.key === key)

  if (draft) {
    retire(draft, null)
  }
}

export function failPendingSessionTile(draft: PendingSessionTile) {
  if (!pendingTileOpen(draft)) {
    return
  }

  draft.failures += 1
  draft.$phase.set('failed')
  draft.claimed = false
  draft.waiting?.(null)
  draft.waiting = undefined
}

/** Enter can beat session.create. Wait only for this exact pane, never a
 *  subsequent active session. A failed attempt returns the draft to the
 *  composer and requires another explicit send. */
export function awaitPendingSessionTile(draft: PendingSessionTile, preview = '') {
  const binding = draft.$binding.get()

  if (draft.claimed || (!binding && !pendingTileOpen(draft))) {
    return null
  }

  draft.claimed = true

  // A middleware hook may have yielded across the create reply. Only the
  // still-mounted matching runtime can use this late assignment.
  if (binding) {
    return binding
  }

  return new Promise<Binding | null>(resolve => {
    draft.waiting = resolve
    draft.retry()

    // A changed ambient host can reject a retry synchronously.
    if (draft.waiting === resolve) {
      draft.$phase.set({ preview })
    }
  })
}

/** Place the real pane immediately after its placeholder so closing the
 *  placeholder preserves the exact split, slot and selection, even after
 *  a switch, drag or out-of-order acknowledgement. */
export function bindPendingSessionTile(draft: PendingSessionTile, binding: Binding): boolean {
  if (!pendingTileOpen(draft)) {
    return false
  }

  const { storedSessionId, runtimeId } = binding
  const tree = $layoutTree.get()
  const group = tree && findGroupOfPane(tree, draft.pane)
  const focused = !group || $focusedTreePaneId.get() === draft.pane

  requestComposerDraftSync('flush', `tile:${draft.key}`)

  if (group) {
    openSessionTile(
      storedSessionId,
      'center',
      draft.pane,
      group.panes[group.panes.indexOf(draft.pane) + 1],
      draft.scope
    )
  } else {
    openSessionTile(storedSessionId, draft.dir, draft.anchor, draft.before, draft.scope)
  }

  if (!$sessionTiles.get().some(tile => tile.storedSessionId === storedSessionId)) {
    failPendingSessionTile(draft)

    return false
  }

  const destination = draftStorageKey(storedSessionId, draft.scope.ownerRoute ?? draft.scope.ownerProfile ?? draft.profile)
  if (migrateSessionDraft(draft.key, destination)) {
    const { text, attachments } = takeSessionDraft(destination)
    const retry = matchingDraftRetry(readDraftRetry(draft.key), text, attachments)

    if (retry) {
      writeDraftRetry(destination, retry)
      writeDraftRetry(draft.key, undefined)
    }
  }

  migrateInterruptedTileSends(draft.key, destination)
  migrateQueuedPrompts(draft.key, storedSessionId, destination)
  draft.$binding.set(binding)
  retire(draft, binding)
  patchSessionTile(storedSessionId, {
    anchor: draft.anchor,
    before: draft.before,
    dir: draft.dir,
    draftKey: draft.key,
    runtimeId
  })

  if (focused) {
    focusOpenSession(storedSessionId, draft.scope)
  }

  return focused
}
