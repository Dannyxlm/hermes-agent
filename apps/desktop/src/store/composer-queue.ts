import { randomUuid, SLASH_COMMAND_RE } from '@hermes/shared'
import { atom } from 'nanostores'

import type { BlockingUnknownAdmission } from '../../../shared/src/gateway-contract.generated'

import {
  type ComposerAttachment,
  draftHasTerminalChips,
  isFreshDraftScope,
  revokeAttachmentPreviewUrls,
  revokeDiscardedAttachmentPreviews
} from './composer'
import { draftAddress, draftStorageKey } from './composer-draft-owner'
import { connectionWire } from './connection-wire'
import { acknowledgeLocalQueueReceipt } from './pending-submissions'
import { $activeGatewayProfile } from './profile'
import type { ReplyTarget } from './reply-target'
import { $connection, getSessionOwnerHints, sessionOwnerAmbiguous } from './session'
import type { SessionControlScope } from './session-control-scope'
import { ambientGatewayOwnsEverySession } from './session-owner-resolution'
import { knownOwnerForSession } from './session-states'

/** The owner's connection admits queued input, attachments and rewinds when it negotiated the
 *  canonical session wire, local or remote; a legacy peer's queue stays in the renderer. */
export function serverOwnsComposerQueue(sessionId: string | null | undefined): boolean {
  const owner = knownOwnerForSession(sessionId)
  const route = owner && typeof owner === 'object' ? owner : null
  const connection = $connection.get()
  const wire = connectionWire(route ?? connection)

  if (wire) { return wire === 'canonical' }

  // Before the owner's socket is ready: a local owner is a native dial, and so is a window whose
  // own socket carries the native-dial marker.
  if (route?.mode === 'local') { return true }

  if (route && route.connectionId !== connection?.connectionId) { return false }

  return Boolean(connection?.wsUrl && new URL(connection.wsUrl).searchParams.has('native_dial'))
}

export interface RemoveQueuedPromptOptions {
  /**
   * When true, leave blob: preview URLs alive because submit/optimistic now
   * owns the snapshot (drain handoff). Default false = entry discarded.
   */
  retainPreviewUrls?: boolean
  /** A late acknowledgement must retire only the exact local send, even after a profile switch. */
  expected?: QueuedPromptEntry
}

export interface QueuedPromptEntry {
  id: string
  // Random handle only. Survives a queue move, never contains the terminal selection.
  transportId?: string
  /** Renderer-only provenance. Absent on old rows, null when ownership was ambiguous. */
  localDraftKey?: string | null
  /** A restored row stays paused across windows and reloads until its own Send is clicked. */
  manualOnly?: boolean
  serverStatus?: string
  serverExecutionGeneration?: number
  /** Metadata observed on another viewer's barrier, never a submitted input. */
  observedUnknown?: { ref: BlockingUnknownAdmission['ref']; scope: SessionControlScope }
  /** Process-local queue receipt: never a replayable input or a forwarded admission. */
  queueReceipt?: { status: 'queued' | 'terminal' | 'unknown'; outcome: string | null; reason?: string; ownerKey?: string }
  /** Owner check window translated once to this viewer's clock. Expiry never releases the hold. */
  detachedHold?: { deadline: number; duration: number; firstDetectedAt: number }
  /** The queued-row verbs the owner serves for a server row (`steer`, `replace`); none from an
   *  owner that predates them. Projected from the pending snapshot, never set locally. */
  serverControls?: string[]
  /** The owner queued this itself (a background-process result, a plugin or bot wake): not the user's words. */
  automatic?: boolean
  text: string
  /** What the queue panel and the sent bubble show, when it differs from the
   *  text the agent receives. A queued `/skill` invocation carries the whole
   *  expanded skill body as `text` — the UI shows the invocation instead.
   *  A queued `@terminal:` chip keeps the chip form here (and in `text`); the
   *  fenced selection payload lives only in the runtime map. */
  displayText?: string
  /** A hidden note (a setup line for the model) parked while the turn ran. The panel
   *  shows a neutral label and the drain submits it hidden again. */
  displayKind?: 'hidden'
  /** Opaque backend reference for a generated resume, resolved only when this turn drains. */
  goalResume?: string
  /** Consecutive auto-drain attempts that rejected this entry, persisted with
   *  the queue so a restart does not replay the whole retry ladder (and its
   *  exhaustion notice) for a session that is just as dead as before (#98015).
   *  A user gesture — manual send, redirect, queueing a fresh prompt — clears
   *  it, exactly like the composer's in-process counter. */
  drainFailures?: number
  /** The submission id a local entry drains under once its words or attachments were edited (else
   *  `id`). The first drain may already be admitted with its ack lost: under that id the edit would
   *  read as the original's retry and settle as delivered without ever running. */
  submissionId?: string
  /** On a batch head: the members' submission ids (head first) its first send went out with. A retry
   *  whose ack was lost resends that exact batch, so an entry queued after it never changes it. */
  drainBatch?: string[]
  interruptTurn?: boolean
  /** The message this queued prompt replies to; sent as `reply_to` when it drains. */
  replyTo?: ReplyTarget
  attachments: ComposerAttachment[]
  queuedAt: number
}

/** The `submission_id` a queued entry is sent (and matched against the owner's admissions) under. */
export const queuedSubmissionId = (entry: Pick<QueuedPromptEntry, 'id' | 'submissionId'>): string =>
  entry.submissionId ?? entry.id

export interface EnqueueQueuedPromptPayload {
  interruptTurn?: boolean
  /** Stable id to reuse (a canonical submission id), else one is minted. */
  id?: string
  /** A delayed rejection belongs to the original editor, even after a switch. */
  localDraftKey?: string | null
  text: string
  attachments: ComposerAttachment[]
  displayText?: string
  displayKind?: 'hidden'
  /** Opaque backend reference for a generated resume, resolved only when this turn drains. */
  goalResume?: string
  /** Quote-reply target captured when the draft was queued (HADESK-838). */
  replyTo?: ReplyTarget
  /** Fenced `@terminal` transport. Runtime-only; never written to localStorage. */
  frozenTransport?: string
}

export type ResolvedQueuedPromptTransport =
  { ok: true; transportText: string; displayText?: string } | { ok: false; reason: 'missing-terminal-payload' }

// Different owners can enqueue the same submission id. A fresh handle per
// selection also invalidates a stale window's copy after a remote edit.
const frozenQueuedTransportById = new Map<string, string>()

export const getFrozenQueuedTransport = (entry: QueuedPromptEntry): string | undefined =>
  entry.transportId ? frozenQueuedTransportById.get(entry.transportId) : undefined

function freezeSelection(text: string | null | undefined): string | undefined {
  const trimmed = text?.trim()
  if (!trimmed) { return undefined }

  const handle = randomUuid()
  frozenQueuedTransportById.set(handle, trimmed)
  return handle
}

export const resetFrozenQueuedTransportsForTests = (): void => {
  frozenQueuedTransportById.clear()
}

export const queuedEntryHasTerminalChips = (entry: Pick<QueuedPromptEntry, 'displayText' | 'text'>): boolean =>
  draftHasTerminalChips(entry.displayText ?? '') || draftHasTerminalChips(entry.text)

export const resolveQueuedPromptTransport = (entry: QueuedPromptEntry): ResolvedQueuedPromptTransport => {
  if (!queuedEntryHasTerminalChips(entry)) {
    return {
      ok: true,
      transportText: entry.text,
      ...(entry.displayText ? { displayText: entry.displayText } : {})
    }
  }

  const frozen = getFrozenQueuedTransport(entry)?.trim()

  if (!frozen) {
    return { ok: false, reason: 'missing-terminal-payload' }
  }

  const chipText = entry.displayText ?? entry.text

  return { ok: true, transportText: frozen, displayText: chipText }
}

const dropFrozenTransportsRemovedFrom = (previous: QueuedPromptEntry[], next: QueuedPromptEntry[]) => {
  const retained = new Set(next.map(entry => entry.transportId))

  for (const entry of previous) {
    if (entry.transportId && !retained.has(entry.transportId)) {
      frozenQueuedTransportById.delete(entry.transportId)
    }
  }
}

const toPersistedEntry = (entry: QueuedPromptEntry): QueuedPromptEntry => {
  const frozen = getFrozenQueuedTransport(entry)?.trim()

  if (!frozen) {
    return entry
  }

  // Never write fenced selection CONTENTS into localStorage. Prefer the chip
  // form already on the entry; if `text` accidentally holds transport, swap it.
  const persisted: QueuedPromptEntry = { ...entry }

  if (persisted.text === frozen) {
    persisted.text = persisted.displayText ?? ''
  }

  if (persisted.displayText === frozen) {
    delete persisted.displayText
  }

  return persisted
}

/** Whether a queued entry can ride a mid-turn redirect: text-only, non-empty,
 *  not a slash command — the same gate `steerDraft` applies to the live draft
 *  (attachments can't ride a redirect; slash commands execute, not steer).
 *  A quote reply or manual-only restored row can't either. */
export const isSteerableEntry = (
  entry: Pick<QueuedPromptEntry, 'attachments' | 'manualOnly' | 'replyTo' | 'text' | 'serverStatus'>
): boolean => {
  const text = entry.text.trim()

  return (
    !entry.serverStatus &&
    !entry.manualOnly &&
    Boolean(text) &&
    entry.attachments.length === 0 &&
    !entry.replyTo &&
    !SLASH_COMMAND_RE.test(text)
  )
}

/** One queue pop: the entries it sends as ONE message, head first. */
export interface QueuedDrainBatch {
  attachments: ComposerAttachment[]
  displayKind?: 'hidden'
  /** Opaque backend reference for a generated resume, resolved only when this turn drains. */
  goalResume?: string
  displayText?: string
  entries: QueuedPromptEntry[]
  submissionId: string
  transportText: string
}

// A command executes, a hidden note is a setup line, a manual-only row waits for explicit Send,
// and a quote reply carries one target: each is a turn of its own, never joined into a batch.
const drainsAlone = (entry: QueuedPromptEntry) =>
  Boolean(entry.interruptTurn || entry.displayKind || entry.goalResume || entry.replyTo || entry.manualOnly) ||
  [entry.text, entry.displayText ?? ''].some(text => SLASH_COMMAND_RE.test(text.trimStart()))

// 53-bit string hash: names a batch by its members, so a retry of the same batch keeps its id.
const hashIds = (ids: string[]) => {
  let h1 = 0xdeadbeef
  let h2 = 0x41c6ce57

  for (const char of ids.join('\n')) {
    const code = char.codePointAt(0)!
    h1 = Math.imul(h1 ^ code, 2654435761)
    h2 = Math.imul(h2 ^ code, 1597334677)
  }

  h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909)
  h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909)

  return (4294967296 * (2097151 & h2) + (h1 >>> 0)).toString(36)
}

/**
 * Compile one pop of a local queue: the head and every local entry waiting behind it, FIFO, joined
 * into one message (`\n\n`, the gateway's batch shape) with all their attachments. The run ends at
 * an owner's row (it runs in its own FIFO slot), at `stopAt` (the row being edited), at a command or
 * hidden note, and before a follower whose `@terminal` payload is gone (it fails on its own as a
 * head). A run of one is that entry's send, unchanged. A head whose earlier send of a batch may have
 * been admitted (`drainBatch`) resends exactly that batch while its members still lead the queue.
 * Null: the head is missing or cannot resolve its own payload.
 */
export function compileQueuedDrainBatch(
  queue: QueuedPromptEntry[],
  headId: string,
  stopAt?: null | string
): null | QueuedDrainBatch {
  const start = queue.findIndex(entry => entry.id === headId)
  const head = queue[start]
  const headResolved = head && !head.serverStatus ? resolveQueuedPromptTransport(head) : null

  if (!head || !headResolved?.ok) {
    return null
  }

  const members: { entry: QueuedPromptEntry; text: string; display?: string }[] = [
    { entry: head, text: headResolved.transportText, display: headResolved.displayText }
  ]

  const pinned = head.drainBatch
  const pinnedRun = pinned?.length && queue.slice(start, start + pinned.length).map(queuedSubmissionId)
  const followPin = Boolean(pinnedRun && pinnedRun.length === pinned!.length && pinnedRun.every((id, i) => id === pinned![i]))

  for (const entry of drainsAlone(head) ? [] : queue.slice(start + 1, followPin ? start + pinned!.length : undefined)) {
    if (entry.serverStatus || entry.id === stopAt || drainsAlone(entry)) {
      break
    }

    const resolved = resolveQueuedPromptTransport(entry)

    if (!resolved.ok) {
      break
    }

    members.push({ entry, text: resolved.transportText, display: resolved.displayText })
  }

  if (members.length === 1) {
    return {
      attachments: head.attachments,
      ...(head.displayKind ? { displayKind: head.displayKind } : {}),
      ...(head.goalResume ? { goalResume: head.goalResume } : {}),
      ...(headResolved.displayText ? { displayText: headResolved.displayText } : {}),
      entries: [head],
      submissionId: queuedSubmissionId(head),
      transportText: headResolved.transportText
    }
  }

  const ids = members.map(member => queuedSubmissionId(member.entry))
  const transportText = members.map(member => member.text).join('\n\n')
  const displayText = members.map(member => member.display ?? member.text).join('\n\n')

  return {
    attachments: members.flatMap(member => member.entry.attachments),
    ...(displayText !== transportText ? { displayText } : {}),
    entries: members.map(member => member.entry),
    // The head's id names its run: a different membership is a different message.
    submissionId: `${ids[0]}+${ids.length - 1}.${hashIds(ids)}`,
    transportText
  }
}

type QueueState = Record<string, QueuedPromptEntry[]>

const STORAGE_KEY = 'hermes.desktop.composerQueue.v1'

const load = (): QueueState => {
  if (typeof window === 'undefined') {
    return {}
  }

  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    const parsed = raw ? JSON.parse(raw) : null

    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? (parsed as QueueState) : {}
  } catch {
    return {}
  }
}

// Cleared when a save throws (quota, unavailable storage): storage then lags
// the atom, so mutations build on the atom instead and the queue keeps working
// in-memory for this window.
let storageCurrent = typeof window !== 'undefined'

const persistableState = (state: QueueState): QueueState => {
  const out: QueueState = {}

  for (const [sid, queue] of Object.entries(state)) {
    out[sid] = queue.map(toPersistedEntry)
  }

  return out
}

const save = (state: QueueState) => {
  if (typeof window === 'undefined') {
    return
  }

  try {
    if (Object.keys(state).length === 0) {
      window.localStorage.removeItem(STORAGE_KEY)
    } else {
      window.localStorage.setItem(STORAGE_KEY, JSON.stringify(persistableState(state)))
    }

    storageCurrent = true
  } catch {
    storageCurrent = false
  }
}

export const $queuedPromptsBySession = atom<QueueState>(load())

/** A lost (`unknown`) owner card: the turn a restart lost, holding the owner FIFO until Discard. */
export const isLostQueueEntry = (entry: Pick<QueuedPromptEntry, 'serverStatus'>): boolean =>
  entry.serverStatus === 'unknown'

/** Whether the owner FIFO behind this composer queue key is paused on a lost turn. */
export function queuePausedOnLostTurn(queueKey: string): boolean {
  const target = queueDraftKey(queueKey)
  return ($queuedPromptsBySession.get()[queueKey] ?? []).some(entry => isLostQueueEntry(entry) && queueCardForDraft(entry, target))
}

/** Drop runtime payloads and rehydrate the atom from localStorage (renderer restart). */
export const simulateComposerQueueReloadForTests = (): void => {
  frozenQueuedTransportById.clear()
  $queuedPromptsBySession.set(load())
}

/**
 * Sessions whose queue the user explicitly halted (Stop button / Esc). A parked
 * queue is skipped by both auto-drain paths until the user acts on it again —
 * resume, send-now, a manual drain, queueing a fresh prompt, or emptying the
 * queue all unpark. Deliberately in-memory only: a fresh app process starts
 * unparked, so restored-entry semantics stay a separate concern.
 */
export const $parkedQueueSessions = atom<Record<string, number>>({})
let parkSequence = 0

// Stop may arrive while an explicit resume is waiting for a claim or an
// acknowledgement. Only the park seen by that gesture can be released.
export const queueParkVersion = (target: string | null) => target ? ($parkedQueueSessions.get()[target] ?? 0) : 0

const setParked = (sid: string, parked: boolean, renewed = false) => {
  const current = $parkedQueueSessions.get()

  if (!renewed && Boolean(current[sid]) === parked) {
    return
  }

  const next = { ...current }

  if (parked) {
    next[sid] = ++parkSequence
  } else {
    delete next[sid]
  }

  $parkedQueueSessions.set(next)
}

const current = (): QueueState => (storageCurrent ? load() : $queuedPromptsBySession.get())

// Apply `op` to the LIVE persisted queue, not to one derived from the in-memory
// atom: another window may have written since our last storage event, into any
// session including this one, and saving our stale snapshot would drop its
// entries (#46732). `op` returns the next queue, or null for no change.
const mutateSession = (sid: string, op: (queue: QueuedPromptEntry[]) => null | QueuedPromptEntry[]): boolean => {
  const live = current()
  const previous = live[sid] ?? []
  const queue = op(previous)

  if (!queue) {
    return false
  }

  dropFrozenTransportsRemovedFrom(previous, queue)

  const next: QueueState = { ...live }

  if (queue.length === 0) {
    delete next[sid]
  } else {
    next[sid] = queue
  }

  $queuedPromptsBySession.set(next)
  save(next)

  // Emptying one destination must not release another destination's hold.
  const parks = $parkedQueueSessions.get()
  if (Object.keys(parks).length) {
    for (const destination of new Set(previous.map(row => row.localDraftKey ?? sid))) {
      if (parks[destination] && !queue.some(row => queueCardForDraft(row, destination))) {
        setParked(destination, false)
      }
    }
  }

  return true
}

// Read inside the mutation so a pending storage event cannot hide another
// window's enqueue. Projection must leave its input untouched.
export const projectSessionQueue = (sid: string, project: (queue: QueuedPromptEntry[]) => QueuedPromptEntry[]) =>
  mutateSession(sid, current => {
    const next = project(current)
    return JSON.stringify(current) === JSON.stringify(next) ? null : next
  })

if (typeof window !== 'undefined') {
  // Cross-window sync (#46732): every desktop window boots the queue atom from
  // the same localStorage key. The `storage` event fires in every window EXCEPT
  // the writer, so there is no self-echo to guard — adopting the fresh map here
  // keeps the other windows' entries from vanishing (their writes clobbered
  // ours) or resurrecting (our stale snapshot re-queued what they drained).
  // `event.key === null` is the full-clear signal (localStorage.clear()).
  window.addEventListener('storage', event => {
    if (event.key !== null && event.key !== STORAGE_KEY) {
      return
    }

    $queuedPromptsBySession.set(load())
  })
}

const sidOf = (key: string | null | undefined): null | string => {
  const trimmed = key?.trim()

  return trimmed ? trimmed : null
}

const queueFor = (sid: string) => $queuedPromptsBySession.get()[sid] ?? []

/** A shared queue bucket is indexed by the stored id for gateway reconciliation.
 * Local prompts also belong to one Webapp mount, connection and backend. */
export function queueDraftKey(sid: string, runtimeId?: string | null): string | null {
  if (isFreshDraftScope(sid)) { return sid }

  const owner = knownOwnerForSession(sid)
  if (!owner && (sessionOwnerAmbiguous(sid) || !ambientGatewayOwnsEverySession())) { return null }

  const connection = $connection.get()?.connectionId
  const key = draftStorageKey(sid, owner ?? $activeGatewayProfile.get(), connection)
  const runtimeOwner = runtimeId && runtimeId !== sid ? knownOwnerForSession(runtimeId) : undefined

  return runtimeOwner && draftStorageKey(sid, runtimeOwner, connection) !== key ? null : key
}

/** Projection and editing share one owner check. Observed barriers carry
 * their own exact scope, checked by observedUnknownMatches at the slot. */
export function queueCardForDraft(entry: QueuedPromptEntry, key: string | null): boolean {
  if (entry.observedUnknown) {
    const { profile, connectionId } = entry.observedUnknown.scope
    const sid = key && draftAddress(key)?.sessionId
    return !!sid && draftStorageKey(sid, profile, connectionId) === key
  }
  if (!key) { return false }
  if (entry.localDraftKey !== undefined) { return entry.localDraftKey === key }

  const address = draftAddress(key)

  return !!address && (isFreshDraftScope(key) ||
    (!address.owner && ambientGatewayOwnsEverySession() && getSessionOwnerHints(address.sessionId).length < 2))
}

export function queuedForDraft(entry: QueuedPromptEntry, key: string | null): boolean {
  return !entry.serverStatus && queueCardForDraft(entry, key)
}

export const queueRetryKey = (entry: QueuedPromptEntry) =>
  JSON.stringify([entry.localDraftKey, queuedSubmissionId(entry)])

const sameLocalSend = (entry: QueuedPromptEntry, expected: QueuedPromptEntry) =>
  !entry.serverStatus && !expected.serverStatus && entry.id === expected.id && entry.queuedAt === expected.queuedAt &&
  queuedSubmissionId(entry) === queuedSubmissionId(expected)

/** Claim exactly the unassigned row confirmed by the user. A renderer that
 * has already claimed, changed, or removed it wins. This never dispatches. */
export function restoreQueuedPrompt(
  sid: string,
  expected: QueuedPromptEntry,
  target: string,
  runtimeId?: string | null
): boolean {
  if (queueDraftKey(sid, runtimeId) !== target || expected.localDraftKey != null || queuedForDraft(expected, target)) {
    return false
  }

  return mutateSession(sid, queue => {
    const entry = queue.find(row => row.localDraftKey == null && sameLocalSend(row, expected))
    if (!entry || queue.some(row => row.id === entry.id && queuedForDraft(row, target))) { return null }

    return queue.map(row => row === entry ? { ...row, localDraftKey: target, manualOnly: true } : row)
  })
}

const nextId = () => `queued-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`

const cloneAttachments = (attachments: ComposerAttachment[]) => attachments.map(a => ({ ...a }))

const attachmentKeys = (attachments: ComposerAttachment[]) => JSON.stringify(attachments.map(a => a.id))

function editedSelection(entry: QueuedPromptEntry, frozen: string | null | undefined, text: string, displayText?: string) {
  if (frozen !== undefined) {
    return frozen?.trim() && getFrozenQueuedTransport(entry) === frozen.trim() ? entry.transportId : freezeSelection(frozen)
  }
  return queuedEntryHasTerminalChips({ text, displayText }) ? entry.transportId : undefined
}

// An edited local entry is a new message: it drains under a fresh submission id (see `submissionId`).
// The frozen `@terminal` transport is part of what is sent: a new selection behind the same chip text
// changes the payload, so under the old id it would read as the original's retry and be dropped.
const editedSubmission = (
  entry: QueuedPromptEntry,
  text: string,
  attachments: ComposerAttachment[],
  transportId: string | undefined
) =>
  !entry.serverStatus &&
  (entry.text !== text ||
    attachmentKeys(entry.attachments) !== attachmentKeys(attachments) ||
    transportId !== entry.transportId)
    ? { submissionId: randomUuid() }
    : {}

export const getQueuedPrompts = (key: string | null | undefined): QueuedPromptEntry[] => {
  const sid = sidOf(key)

  return sid ? queueFor(sid) : []
}

/**
 * Run one drain of a session's queue while holding its cross-window claim, with
 * `task` given that queue read fresh INSIDE the claim. Every idle window
 * auto-drains the shared queue, so a renderer-local flag cannot stop two of
 * them submitting the same entry — and the gateway runs the second copy as its
 * own turn. Web Locks are arbitrated by the browser across windows and freed if
 * the holder closes; a waiting window then finds an entry the holder sent
 * already gone. Web Locks exist only in secure contexts: the Webapp served over
 * plain HTTP to a non-loopback address has none, nothing here excludes its other
 * tabs, and two of them can submit one entry. Both copies carry the entry id as
 * their submission id, and the Webapp always dials the canonical gateway, which
 * answers a repeated request id carrying the same payload with the first
 * admission, not a second turn.
 */
export const withQueueDrainClaim = <T>(sid: string, task: (queue: QueuedPromptEntry[]) => Promise<T>): Promise<T> => {
  const run = () => task(current()[sid] ?? [])
  const locks = typeof navigator === 'undefined' ? undefined : navigator.locks

  return locks ? locks.request(`${STORAGE_KEY}.drain.${sid}`, run) : run()
}

export const enqueueQueuedPrompt = (
  key: string | null | undefined,
  payload: EnqueueQueuedPromptPayload
): null | QueuedPromptEntry => {
  const sid = sidOf(key)

  if (!sid) {
    return null
  }

  const entry: QueuedPromptEntry = {
    id: payload.id ?? nextId(),
    localDraftKey: payload.localDraftKey === undefined ? queueDraftKey(sid) : payload.localDraftKey,
    ...(payload.interruptTurn && { interruptTurn: true }),
    text: payload.text,
    ...(payload.displayText ? { displayText: payload.displayText } : {}),
    ...(payload.displayKind ? { displayKind: payload.displayKind } : {}),
    ...(payload.goalResume ? { goalResume: payload.goalResume } : {}),
    ...(payload.replyTo ? { replyTo: payload.replyTo } : {}),
    attachments: cloneAttachments(payload.attachments),
    queuedAt: Date.now()
  }

  if (payload.frozenTransport?.trim()) {
    entry.transportId = freezeSelection(payload.frozenTransport)
  }

  // Queueing a fresh prompt is fresh intent to keep the conversation
  // moving — lift the persisted drain-failure budget off the entries
  // already waiting there, exactly like the park (#98015). The op runs
  // against the live persisted queue (mutateSession), so a same-session
  // write from another window that has not fired its storage event yet
  // is merged, not clobbered (#123249).
  mutateSession(sid, queue => [...queue.map(e =>
    e.drainFailures && queuedForDraft(e, entry.localDraftKey ?? null) ? { ...e, drainFailures: undefined } : e
  ), entry])
  // Queueing a new prompt is fresh intent to keep the conversation moving —
  // a park from an earlier Stop must not hold this (or the entries ahead of
  // it) back.
  if (entry.localDraftKey) { setParked(entry.localDraftKey, false) }

  return entry
}

export const dequeueQueuedPrompt = (key: string | null | undefined): null | QueuedPromptEntry => {
  const sid = sidOf(key)

  if (!sid) {
    return null
  }

  let head: null | QueuedPromptEntry = null

  // Caller takes ownership of head.attachments (including any blob: previews).
  const target = queueDraftKey(sid)
  mutateSession(sid, queue => {
    head = queue.find(row => queuedForDraft(row, target)) ?? null

    return head ? queue.filter(row => row !== head) : null
  })

  return head
}

export const removeQueuedPrompt = (
  key: string | null | undefined,
  id: string,
  options?: RemoveQueuedPromptOptions
): boolean => {
  const sid = sidOf(key)

  if (!sid) {
    return false
  }

  let removed: QueuedPromptEntry | undefined

  // Server-owned (admitted) rows retire through the gateway, never locally.

  const expected = options?.expected
  const target = expected ? null : queueDraftKey(sid)
  mutateSession(sid, queue => {
    removed = queue.find(e => {
      if (e.id !== id) { return false }
      if (!expected) { return queueCardForDraft(e, target) && (!e.serverStatus || (e.queueReceipt && e.queueReceipt.status !== 'queued')) }

      return sameLocalSend(e, expected) && (e.localDraftKey === expected.localDraftKey ||
        (expected.localDraftKey && isFreshDraftScope(expected.localDraftKey)))
    })

    return removed ? queue.filter(e => e !== removed) : null
  })

  if (!removed) {
    return false
  }

  acknowledgeLocalQueueReceipt(removed)

  if (!options?.retainPreviewUrls) {
    revokeAttachmentPreviewUrls(removed.attachments)
  }

  return true
}

/**
 * Remove an entry its send has delivered. A new chat's queue (a fresh draft key) moves to the chat's
 * stored id the moment `session.create` assigns it (use-composer-draft's announced handoff), while the
 * send that creates the session is still in flight. When that send is the queue's own entry, the
 * entry has moved too: it is removed from whichever queue holds it now, or it would be sent again.
 */
export const removeSentQueuedPrompt = (drainedFrom: string, sent: QueuedPromptEntry[]): void => {
  // Remove the accepted snapshot in one write. A concurrent edit retains its entry id but
  // gets a new submission id, so it must survive the acknowledgement of the previous text.
  const submissions = new Set(sent.map(queuedSubmissionId))
  const sessions = isFreshDraftScope(drainedFrom) ? Object.keys(current()) : [drainedFrom]

  for (const sid of sessions) {
    mutateSession(sid, queue => {
      const next = queue.filter(entry => entry.serverStatus || !submissions.has(queuedSubmissionId(entry)))

      return next.length === queue.length ? null : next
    })
  }
}

/** Count one more rejected auto-drain attempt against a queued entry and
 *  persist it with the queue (#98015). The in-process retry ladder stays
 *  identical; only its budget survives restarts, so a session that is dead in
 *  this process is not retried four more times on every future launch. */
export const noteQueuedPromptDrainFailure = (key: string | null | undefined, id: string, expected?: QueuedPromptEntry): void => {
  const sid = sidOf(key)

  if (!sid) {
    return
  }

  const target = expected ? null : queueDraftKey(sid)
  mutateSession(sid, queue => {
    const row = queue.find(e => e.id === id && (expected
      ? sameLocalSend(e, expected) && e.localDraftKey === expected.localDraftKey
      : queuedForDraft(e, target)))
    return row ? queue.map(e => e === row ? { ...e, drainFailures: (e.drainFailures ?? 0) + 1 } : e) : null
  })
}

/** Clear a queued entry's persisted drain-failure budget — the queue-panel
 *  sibling of the composer's in-process counter reset. Called on the user
 *  gestures that express fresh intent to send (manual send, redirect, and
 *  implicitly by removal on success). */
export const clearQueuedPromptDrainFailures = (key: string | null | undefined, id: string): void => {
  const sid = sidOf(key)

  if (!sid) {
    return
  }

  const target = queueDraftKey(sid)
  mutateSession(sid, queue => {
    const row = queue.find(e => e.id === id && e.drainFailures && queuedForDraft(e, target))
    return row ? queue.map(e => e === row ? { ...e, drainFailures: undefined } : e) : null
  })
}

/** Record a batch on its head before its first send (`QueuedPromptEntry.drainBatch`). */
export const pinQueuedDrainBatch = (key: string | null | undefined, batch: QueuedDrainBatch): void => {
  const sid = sidOf(key)
  const [head] = batch.entries

  if (!sid || !head || batch.entries.length < 2) {
    return
  }

  const drainBatch = batch.entries.map(queuedSubmissionId)

  mutateSession(sid, queue =>
    queue.some(entry => entry.id === head.id && entry.drainBatch?.join('\n') !== drainBatch.join('\n'))
      ? queue.map(entry => (entry.id === head.id ? { ...entry, drainBatch } : entry))
      : null
  )
}

export const promoteQueuedPrompt = (key: string | null | undefined, id: string): boolean => {
  const sid = sidOf(key)

  if (!sid) {
    return false
  }

  const target = queueDraftKey(sid)
  return mutateSession(sid, queue => {
    const rows = queue.filter(e => queuedForDraft(e, target))
    const index = rows.findIndex(e => e.id === id)
    if (index <= 0) { return null }

    rows.unshift(...rows.splice(index, 1))
    let i = 0
    return queue.map(e => queuedForDraft(e, target) ? rows[i++]! : e)
  })
}

export const updateQueuedPrompt = (
  key: string | null | undefined,
  id: string,
  update: {
    text: string
    attachments?: ComposerAttachment[]
    displayText?: string | null
    /** Replace (`string`), clear (`null`/empty), or leave (`undefined`) runtime transport. */
    frozenTransport?: string | null
  }
): boolean => {
  const sid = sidOf(key)

  if (!sid) {
    return false
  }

  const target = queueDraftKey(sid)
  return mutateSession(sid, queue => {
    let changed = false

    const next = queue.map(entry => {
      if (entry.id !== id || !queuedForDraft(entry, target)) {
        return entry
      }

      const attachments = update.attachments ? cloneAttachments(update.attachments) : entry.attachments

      const nextDisplay =
        update.displayText === undefined ? undefined : update.displayText === null ? undefined : update.displayText

      if (
        entry.text === update.text &&
        !update.attachments &&
        (update.displayText === undefined || nextDisplay === entry.displayText) &&
        update.frozenTransport === undefined
      ) {
        return entry
      }

      if (update.attachments) {
        revokeDiscardedAttachmentPreviews(entry.attachments, attachments)
      }

      changed = true
      const transportId = editedSelection(entry, update.frozenTransport, update.text, nextDisplay)
      // The user rewrote the text, so any display projection it carried (a
      // `/skill` invocation standing in for the expanded body) no longer
      // describes it — unless the caller froze a new chip/display pair.
      const { displayText: _dropped, goalResume: _resume, ...rest } = entry

      return {
        ...rest,
        ...(entry.goalResume && entry.text === update.text && { goalResume: entry.goalResume }),
        ...editedSubmission(entry, update.text, attachments, transportId),
        transportId,
        text: update.text,
        attachments,
        ...(nextDisplay ? { displayText: nextDisplay } : {})
      }
    })

    return changed ? next : null
  })
}

export const updateQueuedPromptText = (key: string | null | undefined, id: string, text: string): boolean =>
  updateQueuedPrompt(key, id, { text })

export const clearQueuedPrompts = (
  key: string | null | undefined,
  options?: { target?: string; verifiedDead?: boolean }
) => {
  const sid = sidOf(key)

  if (!sid) {
    return
  }

  const target = options?.target ?? queueDraftKey(sid)
  mutateSession(sid, queue => {
    const clearUnassigned = options?.verifiedDead && !sessionOwnerAmbiguous(sid) &&
      !queue.some(row => row.localDraftKey != null && row.localDraftKey !== target)
    const remaining = queue.filter(entry => {
      if (!queueCardForDraft(entry, target) && !(clearUnassigned && entry.localDraftKey == null)) {
        return true
      }
      revokeAttachmentPreviewUrls(entry.attachments)
      return false
    })

    return remaining.length === queue.length ? null : remaining
  })
}

/**
 * Move pending entries from a dead session key onto a live one, preserving FIFO
 * (existing target entries first, migrated entries appended). A backend bounce /
 * resume can mint a fresh runtime session id for the *same* conversation; the
 * entries enqueued under the old id would otherwise be stranded under a key
 * nothing reads anymore. No-op unless both keys resolve and differ.
 */
export const migrateQueuedPrompts = (
  fromKey: string | null | undefined,
  toKey: string | null | undefined,
  destination?: string
): boolean => {
  const from = sidOf(fromKey)
  const to = sidOf(toKey)

  if (!from || !to || from === to) {
    return false
  }

  // Both queues come from the live persisted map (see mutateSession) so the
  // migration can't clobber entries another window queued meanwhile.
  const live = current()
  const pending = live[from] ?? []

  if (pending.length === 0) {
    return false
  }

  const next: QueueState = { ...live }
  const target = live[to] ?? []
  // An entry re-mirrored under the old key after an earlier migration keeps
  // its one row on the target: same id, same submission (#138934).
  const targetKey = destination ?? queueDraftKey(to)
  const address = targetKey && draftAddress(targetKey)
  const sourceKey = isFreshDraftScope(from) ? from : address
    ? draftStorageKey(from, address.owner?.profile ?? 'default', address.owner?.connectionId)
    : null
  const moving = pending.filter(entry => queueCardForDraft(entry, sourceKey))

  if (!moving.length) { return false }

  const remaining = pending.filter(entry => !moving.includes(entry))
  if (remaining.length) { next[from] = remaining } else { delete next[from] }

  const onTarget = new Set(target.filter(entry => queueCardForDraft(entry, targetKey)).map(entry => entry.id))
  next[to] = [...target, ...moving.filter(entry => !onTarget.has(entry.id)).map(entry =>
    entry.observedUnknown ? entry : { ...entry, localDraftKey: targetKey }
  )]

  $queuedPromptsBySession.set(next)
  save(next)

  // The park is a property of the entries the user halted — it re-homes with
  // them. Without this, a backend bounce right after Stop would shed the park
  // and auto-send the exact prompts the user just held back.
  if (sourceKey && targetKey && $parkedQueueSessions.get()[sourceKey]) {
    setParked(sourceKey, false)
    setParked(targetKey, true)
  }

  return true
}

// Sessions whose owner reports `queue_held` in its pending snapshots: it holds its own FIFO on a
// Stop (`session.interrupt` `hold_queue`), so a server row can be shown paused. Sessions it holds now
// are also in `ownerHeld`, so the owner's release (Resume or new input from any window) unparks here.
const ownerHoldsQueue = new Set<string>()
const ownerHeld = new Set<string>()

/** Whether the session's owner holds its queue on a Stop (it has said so in a pending snapshot). */
export const ownerHoldsQueueOf = (key: string | null | undefined): boolean => {
  const sid = sidOf(key)

  const target = sid && queueDraftKey(sid)
  return Boolean(target && ownerHoldsQueue.has(target))
}

/**
 * Park a session's queue after an explicit user halt (Stop / Esc): entries stay
 * visible in the panel but neither auto-drain path sends them. No-op for a
 * session with nothing queued — parking exists to hold back queued turns, and
 * a park with no queue would only linger as a stale gate. Also a no-op when
 * every entry is an owner's queued row and that owner cannot hold its queue:
 * it runs the next one after the Stop, and the panel must not say "paused".
 */
export const parkQueuedPrompts = (key: string | null | undefined): boolean => {
  const sid = sidOf(key)
  const target = sid && queueDraftKey(sid)
  if (!sid || !target) { return false }
  const queue = queueFor(sid).filter(entry => queueCardForDraft(entry, target))
  if (queue.length === 0 || (!ownerHoldsQueue.has(target) && queue.every(entry => entry.serverStatus))) {
    return false
  }

  setParked(target, true, true)

  return true
}

/** Mirror the owner's `queue_held` (pending snapshots): its hold parks the panel, its release
 *  lifts a park it made. A park this window made for local entries is left alone. */
export const reconcileOwnerQueueHold = (key: string | null | undefined, held: unknown, destination?: string): void => {
  const sid = sidOf(key)
  const target = destination ?? (sid && queueDraftKey(sid))
  if (!target || typeof held !== 'boolean') { return }
  ownerHoldsQueue.add(target)
  if (held) {
    ownerHeld.add(target)
    setParked(target, true)
  } else if (ownerHeld.delete(target)) {
    setParked(target, false)
  }
}

export const unparkQueuedPrompts = (key: string | null | undefined, captured?: string | null, expected?: number): void => {
  const sid = sidOf(key)
  const target = captured === undefined ? sid && queueDraftKey(sid) : captured
  if (target && (expected === undefined || expected === queueParkVersion(target))) { setParked(target, false) }
}

export const isQueueParked = (key: string | null | undefined): boolean => {
  const sid = sidOf(key)
  const target = sid && queueDraftKey(sid)
  return Boolean(target && $parkedQueueSessions.get()[target])
}

/** Inputs to {@link shouldAutoDrain}. */
export interface AutoDrainInput {
  isBusy: boolean
  /** The user explicitly halted this session's queue (Stop / Esc). */
  parked?: boolean
  queueLength: number
}

/**
 * Decide whether the composer should auto-drain the next queued prompt.
 *
 * Edge-independent on purpose: the queue must advance whenever the session is
 * idle and has pending entries, NOT only on an observed busy true → false edge.
 * A backend bounce / websocket reconnect remounts the composer and resets the
 * busy ref to the current value, swallowing the settle edge — an edge-gated
 * drain would then strand the entry forever. The caller's drain lock
 * (`drainingQueueRef`) serializes sends so being edge-free can't double-submit.
 *
 * `parked` is the one deliberate exception: an explicit Stop/Esc is the user
 * saying HALT, and immediately firing the next queued prompt contradicts the
 * instruction they just gave. Parked entries stay in the panel until the user
 * resumes, sends, edits, or deletes them. Interrupts that exist to reach the
 * queue faster (send-now-while-busy) never park, so they keep draining through
 * this same gate.
 */
export const shouldAutoDrain = ({ isBusy, parked, queueLength }: AutoDrainInput): boolean =>
  !isBusy && !parked && queueLength > 0

/** Auto-drain attempts for one entry before we stop retrying and toast. The
 * entry stays queued for a manual send; a remount/reconnect resets the count. */
export const MAX_AUTO_DRAIN_ATTEMPTS = 4
