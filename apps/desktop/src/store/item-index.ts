/**
 * THE ITEM INDEX — the images, files and links of an owner's recent chats, shared by the Library
 * and the chat items panel (Figma 1198:10627 "Read me": keep results between visits, check only
 * chats that changed, record items as chats happen).
 *
 * - Owner: a connection (`ownerKeyOf`). Each chat inside is keyed by the connection that owns its
 *   row, its profile and its id, so a chat of another machine or profile never shares an entry.
 * - Kept between visits: each owner's snapshot lives in localStorage
 *   (`hermes:item-index:v1:<owner>`) and paints before any request. Only extracted records are
 *   stored, bounded per chat and per snapshot (item-index-snapshot.ts); at most
 *   {@link MAX_STORED_OWNERS} owners are kept, least recently used dropped first.
 * - Incremental refresh: the session list (one cheap request) carries each chat's `last_active` and
 *   `message_count`; only chats whose pair changed since they were read have their transcript read.
 *   Chats that left the list window (deleted, archived, aged out) leave the index, remembered as
 *   removed so the stored copy a write merges with cannot bring them back.
 * - Live: while a chat streams in this window, its new items enter the index from the gateway
 *   events (`recordChatMessages`), with no transcript read. The chat's marker is left as it was, so
 *   the next refresh still reads that one chat once and the transcript stays the authority.
 * - Windows: a write merges with what another window stored (newest entry per chat wins, a deletion
 *   beats older entries), and a `storage` event from another window is adopted. Storage still
 *   holding exactly what this window last wrote or read is not decoded again: only another
 *   window's write needs a merge.
 */
import { atom } from 'nanostores'

import {
  artifactIdentity,
  type ArtifactLoadFailure,
  type ArtifactRecord,
  artifactSessionTitle,
  collectArtifactsForSession,
  readSessionArtifacts
} from '@/app/artifacts/artifact-utils'
import {
  capChatItems,
  chatKey,
  decodeSnapshot,
  emptySnapshot,
  encodeSnapshot,
  type IndexedChat,
  type ItemIndexSnapshot,
  MAX_CONSECUTIVE_INCREMENTAL_READS,
  MAX_ITEMS_PER_CHAT,
  mergeChatItems,
  mergeSnapshots,
  sessionMarker
} from '@/app/artifacts/item-index-snapshot'
import { getSessionMessages, listAllProfileSessions } from '@/hermes'
import { readJson, readKey, writeJson, writeKey } from '@/lib/storage'
import type { SessionInfo, SessionMessage } from '@/types/hermes'

import { $activeConnectionId } from './connections'
import {
  $removedSessionIds,
  captureSessionTombstoneGenerations,
  tombstoneLifecycleChanged,
  tombstoneRowIds
} from './session-removal'

/** The recent chats the index follows (Figma 1163:17707: "Data: 30 latest chats"). */
export const INDEXED_CHAT_WINDOW = 30

export const MAX_STORED_OWNERS = 3

const KEY_PREFIX = 'hermes:item-index:v1:'
const OWNERS_KEY = 'hermes:item-index:owners'

/** Writes coalesce: a streaming turn records many items in a burst, so a write waits for a quiet
 *  spell, but never longer than the max wait after the first unsaved change. A hidden or closing
 *  window writes at once. */
const PERSIST_QUIET_MS = 1_000
const PERSIST_MAX_WAIT_MS = 5_000

export const ownerKeyOf = (connectionId: null | string | undefined) => connectionId?.trim() || 'local'

export const activeItemIndexOwner = () => ownerKeyOf($activeConnectionId.get())

export interface OwnerIndex {
  snapshot: ItemIndexSnapshot
  /** A refresh is running for this owner. */
  refreshing: boolean
  /** The last refresh failed before it could check the list (null once one succeeds). */
  error: unknown
  /** Chats the last refresh could not read (their previous items stay). */
  failures: ArtifactLoadFailure[]
}

/** Every owner this window has opened, by owner key. */
export const $itemIndex = atom<Record<string, OwnerIndex>>({})

const storageKey = (owner: string) => `${KEY_PREFIX}${owner}`

function setOwner(owner: string, patch: Partial<OwnerIndex>): void {
  const current = $itemIndex.get()[owner] ?? { snapshot: emptySnapshot(), refreshing: false, error: null, failures: [] }

  $itemIndex.set({ ...$itemIndex.get(), [owner]: { ...current, ...patch } })
}

/** Snapshots read from storage but not yet published, so a render can paint them without
 *  updating the atom mid-render; the next `ownerIndex` call publishes. */
const hydrated = new Map<string, OwnerIndex>()

/** The owner's index for a render: memory, else storage, without publishing. */
export function peekOwnerIndex(owner: string): OwnerIndex {
  const held = $itemIndex.get()[owner] ?? hydrated.get(owner)

  if (held) {
    return held
  }

  const stored = readKey(storageKey(owner))

  lastStored.set(owner, stored)

  const read: OwnerIndex = {
    snapshot: decodeSnapshot(stored),
    refreshing: false,
    error: null,
    failures: []
  }

  hydrated.set(owner, read)

  return read
}

/** The owner's index, loaded from storage (and published) the first time it is asked for. */
export function ownerIndex(owner: string): OwnerIndex {
  installListeners()

  const held = $itemIndex.get()[owner]

  if (held) {
    return held
  }

  const read = peekOwnerIndex(owner)

  hydrated.delete(owner)
  $itemIndex.set({ ...$itemIndex.get(), [owner]: read })

  return read
}

function setSnapshot(owner: string, update: (snapshot: ItemIndexSnapshot) => ItemIndexSnapshot): void {
  const current = ownerIndex(owner).snapshot
  const snapshot = update(current)

  if (snapshot === current) {
    return
  }

  setOwner(owner, { snapshot })
  schedulePersist(owner)
}

// ── Persistence ────────────────────────────────────────────────────────────

interface PendingPersist {
  timer: ReturnType<typeof setTimeout>
  /** When the oldest unsaved change was made (ms). */
  since: number
}

const pendingPersists = new Map<string, PendingPersist>()

/** Per owner, the stored text this window last wrote or read: storage still holding it means no
 *  other window wrote since, so there is nothing to decode and merge. */
const lastStored = new Map<string, null | string>()

function cancelPersist(owner: string): void {
  const pending = pendingPersists.get(owner)

  if (pending) {
    clearTimeout(pending.timer)
    pendingPersists.delete(owner)
  }
}

function schedulePersist(owner: string): void {
  const now = Date.now()
  const since = pendingPersists.get(owner)?.since ?? now
  const delay = Math.max(0, Math.min(PERSIST_QUIET_MS, since + PERSIST_MAX_WAIT_MS - now))

  cancelPersist(owner)
  pendingPersists.set(owner, { since, timer: setTimeout(() => persistOwner(owner), delay) })
}

/** Write every owner's unsaved changes now (the window is hidden or closing). */
function flushPersists(): void {
  for (const owner of [...pendingPersists.keys()]) {
    persistOwner(owner)
  }
}

/** Write the owner's snapshot now, merged with whatever another window stored meanwhile. */
export function persistOwner(owner: string): void {
  cancelPersist(owner)

  const held = $itemIndex.get()[owner]

  if (!held) {
    return
  }

  const key = storageKey(owner)
  const stored = readKey(key)
  const theirs = stored === lastStored.get(owner) ? emptySnapshot() : decodeSnapshot(stored)
  const merged = mergeSnapshots(theirs, held.snapshot, Date.now())
  const encoded = encodeSnapshot(merged)

  if (encoded !== stored) {
    writeKey(key, encoded)
  }

  lastStored.set(owner, encoded)
  setOwner(owner, { snapshot: merged })
  touchOwner(owner)
}

/** Most recently used first; owners past {@link MAX_STORED_OWNERS} lose their stored snapshot. */
function touchOwner(owner: string): void {
  const owners = readJson<unknown>(OWNERS_KEY)
  const known = Array.isArray(owners) ? owners.filter((entry): entry is string => typeof entry === 'string') : []
  const next = [owner, ...known.filter(entry => entry !== owner)]

  for (const evicted of next.slice(MAX_STORED_OWNERS)) {
    writeKey(storageKey(evicted), null)
    lastStored.delete(evicted)
  }

  if (next.join('\u0000') !== known.join('\u0000') || next.length > MAX_STORED_OWNERS) {
    writeJson(OWNERS_KEY, next.slice(0, MAX_STORED_OWNERS))
  }
}

/** An owner that can never be dialled again (its connection was removed): drop everything kept. */
export function forgetItemIndexOwner(connectionId: string): void {
  const owner = ownerKeyOf(connectionId)
  inFlight.delete(owner)

  for (const [id, scan] of scans) {
    if (scan.owner === owner || scan.row.connection_id === owner) {
      scans.delete(id)
    }
  }

  cancelPersist(owner)
  writeKey(storageKey(owner), null)
  lastStored.delete(owner)
  hydrated.delete(owner)

  const prefix = `${owner}\u0000`

  for (const key of chatWriteEpochs.keys()) {
    if (key.startsWith(prefix)) {
      chatWriteEpochs.set(key, (chatWriteEpochs.get(key) ?? 0) + 1)
    }
  }
  const { [owner]: _forgotten, ...rest } = $itemIndex.get()

  $itemIndex.set(rest)
}

// ── Removal, other windows ─────────────────────────────────────────────────

/** Chats deleted or archived here leave every loaded owner's index at once, remembered so another
 *  window's older copy cannot bring them back. A rolled-back deletion simply re-reads the chat. */
export function removeIndexedChats(sessionIds: Iterable<string>): void {
  const ids = new Set(sessionIds)
  const now = Date.now()

  for (const [id, scan] of scans) {
    if (tombstoneRowIds(scan.row).some(target => ids.has(target))) {
      scans.delete(id)
    }
  }

  for (const owner of Object.keys($itemIndex.get())) {
    const { snapshot } = ownerIndex(owner)
    const doomed = Object.values(snapshot.chats).filter(chat => ids.has(chat.sessionId))

    if (!doomed.length) {
      continue
    }

    for (const chat of doomed) {
      const epochKey = `${owner}\u0000${chat.key}`
      chatWriteEpochs.set(epochKey, (chatWriteEpochs.get(epochKey) ?? 0) + 1)
    }

    setSnapshot(owner, current => {
      const chats = { ...current.chats }
      const removed = { ...current.removed }

      for (const chat of doomed) {
        delete chats[chat.key]
        removed[chat.key] = now
      }

      return { ...current, chats, removed }
    })
  }
}

let listenersInstalled = false

function installListeners(): void {
  if (listenersInstalled || typeof window === 'undefined') {
    return
  }

  listenersInstalled = true

  $removedSessionIds.listen(ids => removeIndexedChats(ids))
  $activeConnectionId.listen(() => {
    for (const [id, scan] of scans) {
      if (!scan.row.connection_id) {
        scans.delete(id)
      }
    }
  })

  window.addEventListener('storage', event => {
    const owner = event.key?.startsWith(KEY_PREFIX) ? event.key.slice(KEY_PREFIX.length) : null
    const held = owner ? $itemIndex.get()[owner] : undefined

    if (owner) {
      hydrated.delete(owner)
    }

    if (owner && held) {
      setOwner(owner, { snapshot: mergeSnapshots(held.snapshot, decodeSnapshot(event.newValue), Date.now()) })
    }
  })

  // Electron can tear the renderer down before a pagehide write lands (see the draft store).
  window.addEventListener('beforeunload', flushPersists)
  window.addEventListener('pagehide', flushPersists)
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') {
      flushPersists()
    }
  })
}

// ── Refresh ────────────────────────────────────────────────────────────────

interface SingleFlightOutcome {
  failures: ArtifactLoadFailure[]
  status: 'discarded' | 'failed' | 'written'
}

interface ChatScan {
  owner: string
  key: string
  row: SessionInfo
  request: number
  reconcileFull: boolean
  /** No set means an explicit read or the Library needs the whole result. */
  readers?: Set<AbortSignal>
  done: Promise<SingleFlightOutcome>
}

const inFlight = new Map<string, Promise<void>>()
const scans = new Map<string, ChatScan>()
let requestId = 0
const chatWriteEpochs = new Map<string, number>()

function chatFromRow(owner: string, row: SessionInfo): Pick<IndexedChat, 'connectionId' | 'key' | 'profile'> {
  const connectionId = ownerKeyOf(row.connection_id ?? owner)
  const profile = row.profile || 'default'

  return { connectionId, key: chatKey(connectionId, profile, row.id), profile }
}

/** Read one chat's transcript (incrementally when continuity cursor exists), pinned to its row's connection. */
async function readChat(
  row: SessionInfo,
  current: () => boolean,
  previous?: Pick<IndexedChat, 'indexedCount' | 'lastRowId'>
) {
  const profile = row.profile || 'default'
  const scope = row.connection_id ? { connectionId: row.connection_id, profile } : profile

  return readSessionArtifacts(
    row,
    (session, page) => {
      // An unpinned, superseded, or abandoned page must never continue on a new machine or after readers leave.
      if (!current()) {
        throw new Error('Item index read superseded')
      }

      return getSessionMessages(session.id, scope, { ...page, includeCompacted: true, order: 'oldest' })
    },
    { cursor: previous }
  )
}

const lastActiveMs = (row: SessionInfo) => (row.last_active ?? 0) * 1000

function indexedFromRow(
  owner: string,
  row: SessionInfo,
  items: ArtifactRecord[],
  marker: null | string,
  cursor?: { incrementalReads?: number; indexedCount?: number; lastRowId?: number; needsFullRead?: boolean }
): IndexedChat {
  return {
    ...chatFromRow(owner, row),
    sessionId: row.id,
    title: artifactSessionTitle(row),
    lastActive: lastActiveMs(row),
    marker,
    ...(cursor?.indexedCount !== undefined ? { indexedCount: cursor.indexedCount } : {}),
    ...(cursor?.lastRowId !== undefined ? { lastRowId: cursor.lastRowId } : {}),
    ...(cursor?.incrementalReads ? { incrementalReads: cursor.incrementalReads } : {}),
    ...(cursor?.needsFullRead ? { needsFullRead: true } : {}),
    updatedAt: Date.now(),
    items: capChatItems(items)
  }
}

function joinScan(scan: ChatScan, reader?: AbortSignal): Promise<SingleFlightOutcome> {
  const readers = scan.readers

  if (!reader) {
    scan.readers = undefined
  } else if (readers && !readers.has(reader)) {
    readers.add(reader)
    reader.addEventListener('abort', () => readers.delete(reader), { once: true })
  }

  return scan.done
}

/** Shared per-conversation single-flight indexing coordinator used by both `ensureChatIndexed`
 *  and `refreshItemIndex`. Shares one complete scan across Overview, Items and Library,
 *  collapses bursts of row changes into one trailing read, applies incremental tail reads
 *  when append-only continuity holds, and stops cleanly on abort, switch, or deletion. */
function indexChatSingleFlight(
  owner: string,
  row: SessionInfo,
  options: { reader?: AbortSignal; reconcileFull?: boolean; request?: number } = {}
): Promise<SingleFlightOutcome> {
  const { reader, reconcileFull = false, request = ++requestId } = options

  if (reader?.aborted) {
    return Promise.resolve({ failures: [], status: 'discarded' })
  }

  if (!row.connection_id && activeItemIndexOwner() !== owner) {
    return Promise.resolve({ failures: [], status: 'discarded' })
  }

  if (tombstoneRowIds(row).some(id => $removedSessionIds.get().has(id))) {
    return Promise.resolve({ failures: [], status: 'discarded' })
  }

  const { key } = chatFromRow(owner, row)
  const id = `${owner}\u0000${key}`
  const running = scans.get(id)

  if (running) {
    // A slow Library list can predate the pane request it is joining.
    if (request > running.request) {
      running.row = row
      running.request = request
    }

    if (reconcileFull) {
      running.reconcileFull = true
    }

    return joinScan(running, reader)
  }

  const heldBeforeRead = ownerIndex(owner).snapshot.chats[key]
  const marker = sessionMarker(row)

  if (!reconcileFull && heldBeforeRead?.marker === marker && !heldBeforeRead.needsFullRead) {
    return Promise.resolve({ failures: [], status: 'written' })
  }

  const scan: ChatScan = {
    owner,
    key,
    row,
    request,
    reconcileFull,
    readers: reader ? new Set() : undefined,
    done: null as unknown as Promise<SingleFlightOutcome>
  }

  scans.set(id, scan)
  // Automatic readers (mounted panes) defer by a microtask so an immediate unmount leaves no scan.
  // Explicit / Library reads start on the calling turn so concurrent waiters share the in-flight page.
  if (reader) {
    scan.readers!.add(reader)
    reader.addEventListener('abort', () => scan.readers?.delete(reader), { once: true })
    scan.done = Promise.resolve().then(() => runScan(id, key, scan))
  } else {
    scan.done = runScan(id, key, scan)
  }

  return scan.done
}

async function runScan(id: string, key: string, scan: ChatScan): Promise<SingleFlightOutcome> {
  const { owner } = scan
  const current = () => scans.get(id) === scan
  const wanted = () => current() && (!scan.readers || scan.readers.size > 0)

  if (!current()) {
    return { failures: [], status: 'discarded' }
  }

  try {
    while (wanted()) {
      const { row, reconcileFull } = scan
      const marker = sessionMarker(row)
      const before = ownerIndex(owner).snapshot
      const prior = before.chats[key]

      if (
        (!row.connection_id && activeItemIndexOwner() !== owner) ||
        tombstoneRowIds(row).some(target => $removedSessionIds.get().has(target)) ||
        (!reconcileFull && prior?.marker === marker && !prior.needsFullRead)
      ) {
        return { failures: [], status: 'discarded' }
      }

      const readStartedAt = Date.now()
      const readEpoch = (chatWriteEpochs.get(id) ?? 0) + 1
      chatWriteEpochs.set(id, readEpoch)
      const removalSnapshot = captureSessionTombstoneGenerations()
      const cursorBefore = incrementalCursorFor(prior, reconcileFull)

      const requested = () =>
        marker === sessionMarker(scan.row) &&
        row.connection_id === scan.row.connection_id &&
        (!scan.reconcileFull || reconcileFull)
      let superseded = false
      const result = await readChat(
        row,
        () => {
          // Check at page boundaries. A shared consumer may still need the current request.
          superseded = !wanted() || !requested() || (!row.connection_id && activeItemIndexOwner() !== owner)

          return !superseded
        },
        cursorBefore
      )

      if (!wanted()) {
        return { failures: [], status: 'discarded' }
      }

      if (superseded || !requested()) {
        continue
      }

      if (result.failures.length) {
        return { failures: result.failures, status: 'failed' }
      }

      if (shouldDiscardInFlightRead({ id, owner, readEpoch, removalSnapshot, row })) {
        return { failures: [], status: 'discarded' }
      }

      const snapshot = ownerIndex(owner).snapshot
      const held = snapshot.chats[key]

      // Honor a removal or a newer completed read from another window.
      if (snapshot.removed[key] !== before.removed[key] || (held?.marker ?? null) !== (prior?.marker ?? null)) {
        return { failures: [], status: 'discarded' }
      }

      return commitSingleFlightResult({ key, marker, owner, prior, readStartedAt, result, row: scan.row })
    }

    return { failures: [], status: 'discarded' }
  } finally {
    if (current()) {
      scans.delete(id)
    }
  }
}

function incrementalCursorFor(
  heldBefore: IndexedChat | undefined,
  reconcileFull: boolean
): { indexedCount: number; lastRowId: number } | undefined {
  if (
    reconcileFull ||
    !heldBefore ||
    heldBefore.marker === null ||
    heldBefore.indexedCount === undefined ||
    heldBefore.lastRowId === undefined ||
    (heldBefore.incrementalReads ?? 0) >= MAX_CONSECUTIVE_INCREMENTAL_READS ||
    heldBefore.needsFullRead ||
    heldBefore.items.length >= MAX_ITEMS_PER_CHAT
  ) {
    return undefined
  }

  return { indexedCount: heldBefore.indexedCount, lastRowId: heldBefore.lastRowId }
}

function shouldDiscardInFlightRead(args: {
  id: string
  owner: string
  readEpoch: number
  removalSnapshot: ReturnType<typeof captureSessionTombstoneGenerations>
  row: SessionInfo
}): boolean {
  const { id, owner, readEpoch, removalSnapshot, row } = args

  return (
    (!row.connection_id && activeItemIndexOwner() !== owner) ||
    tombstoneRowIds(row).some(sessionId => $removedSessionIds.get().has(sessionId)) ||
    tombstoneLifecycleChanged(removalSnapshot, tombstoneRowIds(row)) ||
    chatWriteEpochs.get(id) !== readEpoch
  )
}

function commitSingleFlightResult(args: {
  key: string
  marker: string
  owner: string
  prior: IndexedChat | undefined
  readStartedAt: number
  result: Awaited<ReturnType<typeof readChat>>
  row: SessionInfo
}): SingleFlightOutcome {
  const { key, marker, owner, prior, readStartedAt, result, row } = args
  let discarded = false

  setSnapshot(owner, current => {
    if ((current.removed[key] ?? -1) >= readStartedAt) {
      discarded = true
      return current
    }

    const held = current.chats[key]

    // Never commit an incremental tail delta as a complete chat if the base entry vanished mid-read.
    if (result.incremental && !held) {
      discarded = true
      return current
    }

    const title = artifactSessionTitle(row)
    let items: ArtifactRecord[]
    let liveAugmented = false

    if (result.incremental && held) {
      const baseItems =
        held.title !== title ? held.items.map(item => ({ ...item, sessionTitle: title })) : held.items
      items = mergeChatItems(baseItems, result.artifacts)
    } else if (held && held !== prior) {
      // Only items that arrived during this read augment the authoritative transcript.
      const known = new Set(prior?.items.map(item => item.id))
      const streamedDuringRead = held.items.filter(item => !known.has(item.id))
      liveAugmented = streamedDuringRead.length > 0
      items = liveAugmented ? mergeChatItems(result.artifacts, streamedDuringRead) : result.artifacts
    } else {
      items = result.artifacts
    }

    // If provisional live items invalidated the base cursor mid-flight (or arrived during a full
    // read), record that a full read is still owed: the marker now matches the row, so only
    // `needsFullRead` makes the next refresh reconcile from offset 0 instead of trusting an
    // append-only tail read.
    const baseCursorInvalidated =
      liveAugmented ||
      (result.incremental && held && (held.indexedCount === undefined || held.lastRowId === undefined))
    const chat = indexedFromRow(
      owner,
      row,
      items,
      marker,
      baseCursorInvalidated
        ? { needsFullRead: true }
        : {
            incrementalReads: result.incremental && held ? (held.incrementalReads ?? 0) + 1 : 0,
            indexedCount: result.indexedCount,
            lastRowId: result.lastRowId
          }
    )

    return { ...current, chats: { ...current.chats, [chat.key]: chat } }
  })

  return discarded ? { failures: [], status: 'discarded' } : { failures: [], status: 'written' }
}
/** Profiles the list could not read this time keep their chats rather than losing them. */
function failedProfiles(errors: undefined | Array<{ profile: string }>): Set<string> {
  return new Set((errors ?? []).map(error => error.profile || 'default'))
}

async function runRefresh(owner: string, isCurrent: () => boolean, request: number): Promise<void> {
  const stillOwner = () => isCurrent() && activeItemIndexOwner() === owner
  let outcome: Partial<OwnerIndex> = {}

  try {
    if (!stillOwner()) {
      return
    }

    setOwner(owner, { refreshing: true })
    const before = ownerIndex(owner).snapshot
    const list = await listAllProfileSessions(INDEXED_CHAT_WINDOW, 1)

    if (!stillOwner()) {
      return
    }

    const rows = list.sessions
    const listed = new Set(rows.map(row => chatFromRow(owner, row).key))
    const keep = failedProfiles(list.errors)

    // Drop what left the window; carry each listed chat's title and activity; queue changed chats.
    setSnapshot(owner, current => {
      const chats: Record<string, IndexedChat> = {}
      const removed = { ...current.removed }
      const now = Date.now()

      for (const chat of Object.values(current.chats)) {
        if (listed.has(chat.key) || keep.has(chat.profile)) {
          chats[chat.key] = chat
        } else {
          removed[chat.key] = now
        }
      }

      for (const row of rows) {
        const key = chatFromRow(owner, row).key
        const held = chats[key]
        const title = artifactSessionTitle(row)

        if (!held || held.marker !== before.chats[key]?.marker) {
          continue
        }

        if (held.title !== title || held.lastActive !== lastActiveMs(row)) {
          chats[key] = {
            ...held,
            title,
            lastActive: lastActiveMs(row),
            items: held.items.map(item => ({ ...item, sessionTitle: title })),
            updatedAt: Date.now()
          }
        }
      }

      return { ...current, chats, removed, checkedAt: now }
    })

    const failures: ArtifactLoadFailure[] = []

    for (const row of rows) {
      // A switch of machine mid-refresh stops reading: later reads would dial the new one.
      if (!stillOwner()) {
        return
      }

      const key = chatFromRow(owner, row).key
      const snapshot = ownerIndex(owner).snapshot
      const held = snapshot.chats[key]
      const unchanged = (held?.marker ?? null) === (before.chats[key]?.marker ?? null)

      if (!unchanged || snapshot.removed[key] !== before.removed[key]) {
        continue
      }

      const reconcileFull =
        held?.marker === sessionMarker(row) && ((held.incrementalReads ?? 0) > 0 || held.needsFullRead === true)

      if (held?.marker === sessionMarker(row) && !reconcileFull) {
        continue
      }

      const readOutcome = await indexChatSingleFlight(owner, row, { reconcileFull, request })

      failures.push(...readOutcome.failures)
    }

    outcome = { error: null, failures }
  } catch (error) {
    outcome = { error }
  } finally {
    if (isCurrent()) {
      inFlight.delete(owner)
      setOwner(owner, { ...outcome, refreshing: false })
    }
  }
}

/** Bring the active owner's index up to date, reading only chats that changed. Concurrent calls
 *  share one run. */
export function refreshItemIndex(): Promise<void> {
  const owner = activeItemIndexOwner()

  ownerIndex(owner)

  const running = inFlight.get(owner)

  if (running) {
    return running
  }

  const request = ++requestId
  const run: Promise<void> = Promise.resolve().then(() => runRefresh(owner, () => inFlight.get(owner) === run, request))

  inFlight.set(owner, run)

  return run
}

/** Index one chat now (the items panel opened on a chat outside the Library's window, or one the
 *  index has not read yet) into `owner`'s index. A no-op when its marker is current. */
export async function ensureChatIndexed(
  row: SessionInfo,
  owner = activeItemIndexOwner(),
  reader?: AbortSignal
): Promise<boolean> {
  if (reader?.aborted) {
    return false
  }

  const outcome = await indexChatSingleFlight(owner, row, { reader })

  return outcome.status !== 'failed'
}

// ── Live recording ─────────────────────────────────────────────────────────

export interface LiveChatRef {
  connectionId: string
  profile: string
  sessionId: string
  title?: string
}

/** Records the streamed messages of a chat into its owner's index. A named profile must never
 *  inherit the items of a namesake chat on another profile. */
export function recordChatMessages(chat: LiveChatRef, messages: SessionMessage[]): void {
  const owner = ownerKeyOf(chat.connectionId)
  const chats = ownerIndex(owner).snapshot.chats

  const held = chat.profile
    ? chats[chatKey(owner, chat.profile, chat.sessionId)]
    : Object.values(chats).find(entry => entry.sessionId === chat.sessionId && entry.connectionId === owner)

  const profile = held?.profile ?? (chat.profile || 'default')
  const title = held?.title ?? chat.title ?? ''
  const nowSeconds = Date.now() / 1000

  const session = {
    id: chat.sessionId,
    profile,
    title,
    last_active: nowSeconds,
    started_at: nowSeconds
  } as SessionInfo

  const items = collectArtifactsForSession(session, messages)

  if (!items.length) {
    return
  }
  const liveKey = held?.key ?? chatKey(owner, profile, chat.sessionId)

  setSnapshot(owner, current => {
    const key = liveKey
    const base = current.chats[key]
    // Invalidate any cached row position so the transcript stays the authority: a streamed item that
    // the transcript never confirms must not survive the next append-only tail read, and the entry
    // keeps the row's marker, so `needsFullRead` alone forces that next read from offset 0.
    const next: IndexedChat = base
      ? {
          ...base,
          incrementalReads: undefined,
          indexedCount: undefined,
          lastRowId: undefined,
          needsFullRead: true,
          items: mergeChatItems(base.items, items),
          lastActive: Date.now(),
          updatedAt: Date.now()
        }
      : {
          key,
          sessionId: chat.sessionId,
          profile,
          connectionId: owner,
          title: artifactSessionTitle(session),
          lastActive: Date.now(),
          marker: null,
          updatedAt: Date.now(),
          items: capChatItems(items)
        }

    return { ...current, chats: { ...current.chats, [key]: next } }
  })
}

// ── Reads ──────────────────────────────────────────────────────────────────

/** Every item of the owner's indexed chats, newest first, one row per file or link: a file the agent
 *  made in one chat and named again in another lists once, at its newest mention. */
export function ownerItems(snapshot: ItemIndexSnapshot): ArtifactRecord[] {
  const seen = new Set<string>()

  return Object.values(snapshot.chats)
    .flatMap(chat =>
      chat.items.map(item => {
        const identity = artifactIdentity(item.value)

        // The same path on two machines is two files; a web address is one page everywhere.
        return { item, key: /^(?:https?|data):/i.test(identity) ? identity : `${chat.connectionId}\n${identity}` }
      })
    )
    .sort((left, right) => right.item.timestamp - left.item.timestamp)
    .filter(({ key }) => {
      const fresh = !seen.has(key)

      seen.add(key)

      return fresh
    })
    .map(({ item }) => item)
}

export function _resetItemIndexForTests(): void {
  for (const owner of [...pendingPersists.keys()]) {
    cancelPersist(owner)
  }

  pendingPersists.clear()
  lastStored.clear()
  inFlight.clear()
  scans.clear()
  chatWriteEpochs.clear()
  hydrated.clear()
  $itemIndex.set({})
}
