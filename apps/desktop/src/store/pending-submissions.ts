import { type CanonicalDetachedHold, JsonRpcGatewayError } from '@hermes/shared'

import type { ClientSessionState } from '@/app/types'
import type { SessionRuntimeInfo } from '@/types/hermes'

import { noteListedSubmissions } from './admitted-submissions'
import { draftAddress, draftStorageKey } from './composer-draft-owner'
import {
  projectSessionQueue,
  queueCardForDraft,
  type QueuedPromptEntry,
  queuedSubmissionId,
  reconcileOwnerQueueHold
} from './composer-queue'
import { recordSessionWriteVerdict } from './read-only-transcript'
import { captureSessionControlScope, sessionControlKey, sessionControlLineage, sessionControlOwnerKey, type SessionControlScope } from './session-control-scope'
import type { SessionOwnerScope } from './session-request-router'
import { submissionJournal } from './submission-journal'

// One localStorage key per (session, admission). Every Desktop window of the origin shares this
// storage with last-writer-wins per KEY, so a single journal blob let one window's
// read-modify-write silently drop an entry another window had just tracked. Per-entry keys make
// each write touch only the record it owns.
const ENTRY_PREFIX = 'hermes.desktop.pendingSubmissions.v2:'
// The pre-v2 single blob, read for upgrade and drained per session as entries are rewritten.
const LEGACY_KEY = 'hermes.desktop.pendingSubmissions.v1'
interface PendingSubmission {
  id: string
  text: string
  displayText?: string
  displayKind?: 'hidden'
  status?: string
  detachedHold?: QueuedPromptEntry['detachedHold']
  /** Where in the session's event order the owner last listed this admission as pending. */
  seen?: PendingSnapshotFence
  /** Actual served controls, retained with their owner, never inferred from status. */
  controls?: string[]
  controlsOwnerKey?: string
  executionGeneration?: number
  observedUnknown?: QueuedPromptEntry['observedUnknown']
  /** This bridge's already-rendered input, not content read from observed-only metadata. */
  submittedInput?: Pick<QueuedPromptEntry, 'text' | 'displayText' | 'displayKind' | 'attachments' | 'submissionId' | 'queuedAt'>
  /** Presentation acknowledgement only, under the exact owner/lineage journal identity. */
  localReceiptAcknowledgement?: QueuedPromptEntry['queueReceipt']
  /** The snapshot's `automation` flag; carried to the card only, never journaled. */
  automatic?: boolean
  /** When this record was last tracked or retired (ms); a record nothing waits on expires by it. */
  at?: number
}

/** A canonical pending snapshot's place in its session's event order: the replay epoch and the
 *  event sequence it reflects (a live `session.info` frame's own seq, or a resume snapshot's
 *  `last_sequence`, both read under the owner's event-stream lock). */
export interface PendingSnapshotFence {
  epoch: string
  sequence: number
}

const entryKey = (session: string, id: string) => `${ENTRY_PREFIX}${JSON.stringify([session, id])}`
// What every entryKey of one session starts with, so a read picks its keys without parsing the rest.
const sessionPrefix = (session: string) => `${ENTRY_PREFIX}${JSON.stringify([session]).slice(0, -1)},`

const parse = <T>(raw: null | string, fallback: T): T => {
  try {
    return raw ? (JSON.parse(raw) as T) : fallback
  } catch {
    return fallback
  }
}

/** Every tracked/observed pending submission of one session, keyed by id. */
function readEntries(session: string): Record<string, PendingSubmission> {
  const entries: Record<string, PendingSubmission> = { ...parse(submissionJournal.read(LEGACY_KEY), {} as Record<string, Record<string, PendingSubmission>>)[session] }

  const prefix = sessionPrefix(session)

  for (const key of submissionJournal.keys()) {
    // Queue snapshots run on the renderer. Foreign keys never need their payloads read or parsed.
    if (!key.startsWith(prefix)) { continue }
    const [, id] = parse(key.slice(ENTRY_PREFIX.length), [] as unknown[])
    const entry = parse<null | PendingSubmission>(submissionJournal.read(key), null)

    if (typeof id === 'string' && entry) { entries[id] = entry }
  }

  return entries
}

// The owner still holds (or may still hold) this admission; only its snapshots settle it.
const isUnsettled = (entry: null | PendingSubmission | undefined) => Boolean(entry?.status && entry.status !== 'retired')

// A retired record only stops a late snapshot from repainting its card, and a never-listed one only
// lends its text to a first listing. Both matter for minutes; a day covers a sleeping laptop.
const SETTLED_MAX_AGE_MS = 24 * 60 * 60 * 1000
const SWEEP_INTERVAL_MS = 60 * 60 * 1000
// When a sweep first met settled records that carry no time. Only older builds wrote those, so one
// time serves them all, and the sweep never rewrites a record another window may be updating.
const UNTIMED_SINCE_KEY = 'hermes.desktop.pendingSubmissionsUntimedSince.v1'
let sweptAt = -Infinity

/** Drop records nothing waits on any more, in every chat: without this each send left one behind
 *  for good. At most hourly, so a window left open for weeks stays bounded too. */
function sweepSettledSubmissions(now = Date.now()): void {
  // A clock set back makes the last sweep look like the future: sweep again instead of waiting.
  if (now >= sweptAt && now - sweptAt < SWEEP_INTERVAL_MS) { return }
  sweptAt = now
  const stored = parse<null | number>(submissionJournal.read(UNTIMED_SINCE_KEY), null)
  const untimedSince = stored !== null && stored <= now ? stored : now
  let untimedLeft = false

  for (const key of submissionJournal.keys()) {
    // An unsaved value is this window's own; another window may have saved a newer one on disk.
    if (!key.startsWith(ENTRY_PREFIX) || submissionJournal.needsMirror(key)) { continue }
    const entry = parse<null | PendingSubmission>(submissionJournal.read(key), null)

    // `terminal`: the owner answered that this send was already admitted; no turn follows it.
    if (isUnsettled(entry) && entry?.status !== 'terminal') { continue }

    if (now - (entry?.at ?? untimedSince) > SETTLED_MAX_AGE_MS) { submissionJournal.write(key, null) }
    else if (entry?.at === undefined) { untimedLeft = true }
  }

  const since = untimedLeft ? untimedSince : null

  // Also retry a time a full store refused, or every launch would start the day again.
  if (since !== stored || submissionJournal.needsMirror(UNTIMED_SINCE_KEY)) {
    submissionJournal.write(UNTIMED_SINCE_KEY, since === null ? null : String(since))
  }
}

/** Forget every record of deleted chats: their text must not outlive the chat. */
export function dropPendingSubmissions(sessions: readonly (null | string | undefined)[]): void {
  const deleted = sessions.filter((id): id is string => Boolean(id))

  for (const session of deleted) {
    persistEntries(session, readEntries(session), {})
    const scoped = draftFor(session, captureSessionControlScope(session))
    if (scoped !== session) {
      persistEntries(scoped, readEntries(scoped), {})
    }
  }
}

/** Sessions the journal still holds an unsettled admission for (queued, started or unknown when
 *  last observed): the ones whose owner may have moved on while no window was watching. */
const draftFor = (session: string, scope: SessionControlScope) => draftStorageKey(session, scope.profile, scope.connectionId)

export function readPendingSubmissions(session: string, scope = captureSessionControlScope(session)) {
  return readEntries(draftFor(session, scope))
}

export function journaledPendingSessions(): string[] {
  const sessions = new Set<string>()
  const unsettled = (entry: null | PendingSubmission | undefined) => Boolean(isUnsettled(entry) && !entry?.observedUnknown)

  for (const [session, entries] of Object.entries(parse(submissionJournal.read(LEGACY_KEY), {} as Record<string, Record<string, PendingSubmission>>))) {
    if (Object.values(entries ?? {}).some(unsettled)) { sessions.add(session) }
  }

  for (const key of submissionJournal.keys()) {
    if (!key?.startsWith(ENTRY_PREFIX)) { continue }
    const [owner] = parse(key.slice(ENTRY_PREFIX.length), [] as unknown[])

    if (typeof owner === 'string' && unsettled(parse<null | PendingSubmission>(submissionJournal.read(key), null))) { sessions.add(owner) }
  }

  // Never put a renderer storage key on the wire. A foreign owner will
  // reconcile its own cards when its connection is available again.
  return [...sessions].flatMap(key => {
    const sid = draftAddress(key)?.sessionId
    return sid && draftFor(sid, captureSessionControlScope(sid)) === key ? [sid] : []
  })
}

/** One admission's record without enumerating the journal: its v2 key, else the legacy blob. */
function readPendingSubmission(session: string, id: string): PendingSubmission | undefined {
  return parse<null | PendingSubmission>(submissionJournal.read(entryKey(session, id)), null) ??
    parse(submissionJournal.read(LEGACY_KEY), {} as Record<string, Record<string, PendingSubmission>>)[session]?.[id]
}

// Commit every entry even when a previous mirror write failed. A migration
// may drain the old durable copy only once the new one is complete.
function persistEntries(session: string, before: Record<string, PendingSubmission>, after: Record<string, PendingSubmission>): boolean {
  const legacy = parse(submissionJournal.read(LEGACY_KEY), {} as Record<string, unknown>)
  let saved = true
  for (const id of Object.keys(before)) {
    if (!(id in after)) { saved = submissionJournal.write(entryKey(session, id), null) && saved }
  }
  for (const [id, entry] of Object.entries(after)) {
    const key = entryKey(session, id)
    const value = JSON.stringify(entry)
    if (session in legacy || submissionJournal.needsMirror(key) || JSON.stringify(before[id]) !== value) {
      saved = submissionJournal.write(key, value) && saved
    }
  }
  if (saved && session in legacy) {
    delete legacy[session]
    return submissionJournal.write(LEGACY_KEY, Object.keys(legacy).length ? JSON.stringify(legacy) : null)
  }
  return saved
}

const writeEntries = persistEntries

// An admission only moves forward: queued -> started -> (unknown after an owner restart) ->
// retired (gone from the pending set: terminal). Snapshots can arrive out of order (a resume
// result racing the live fanout, a replayed session.info), so a receipt weaker than the strongest
// state already observed for its admission is stale and never repaints the queue.
const STATUS_RANK: Record<string, number> = { queued: 0, started: 1, unknown: 2, retired: 3 }

// The one journal identity for tracking and reconciliation: the key the queue panel reads. After
// compression that is the lineage root, not the tip a submit targets or the runtime reports.
const journalKey = (storedId: string, scope: SessionControlScope) => draftFor(sessionControlLineage(storedId, scope), scope)

// Within one numbering the later sequence; across epochs they cannot be compared, keep the first.
const laterFence = (a?: PendingSnapshotFence, b?: PendingSnapshotFence) =>
  a && b && a.epoch === b.epoch && b.sequence > a.sequence ? b : (a ?? b)

/** Two records of one admission as one: the stronger status (the newer on a tie), the text and
 *  display text either knows, and the later fence. A retirement stays bare. */
function mergeReceipt(held: PendingSubmission | undefined, next: PendingSubmission): PendingSubmission {
  if (!held || (held.controlsOwnerKey && held.controlsOwnerKey !== next.controlsOwnerKey)) {
    return next
  }

  // An undrained tip and the root use the same ordering as incoming snapshots.
  const stale = staleStatus(held, next.status, Boolean(next.detachedHold), next.seen)
  const [strong, weak] = stale ? [held, next] : [next, held]

  if (strong.status === 'retired') {
    return strong
  }

  const seen = laterFence(strong.seen, weak.seen)

  return {
    ...weak,
    ...strong,
    detachedHold: strong.detachedHold,
    text: strong.text || weak.text,
    displayText: strong.displayText ?? weak.displayText,
    ...(seen ? { seen } : {})
  }
}

/** Fold a journal kept under `from` into `to` once `from` resolves there (a tip journaled before
 *  its lineage row loaded), so its status, display text and fences keep guarding the card. */
function adoptJournal(from: string, to: string): boolean {
  const stray = from === to ? {} : readEntries(from)

  if (!Object.keys(stray).length) {
    return true
  }

  const before = readEntries(to)
  const merged = { ...before }

  for (const [id, entry] of Object.entries(stray)) {
    merged[id] = mergeReceipt(merged[id], entry)
  }

  // A failed copy still guards the root in memory. Only drain the source after a durable copy.
  return persistEntries(to, before, merged) && persistEntries(from, stray, {})
}

// Tip->root lineages whose tip journal tracking already folded. Adoption enumerates the journal,
// so a send pays for it only when it first observes the lineage; reconciliation still adopts
// whatever another window journals under the tip afterwards.
const adoptedLineages = new Set<string>()

// Not an outbox: an uncertain accepted input must never be replayed automatically.
export function trackPendingSubmission(storedId: string, entry: PendingSubmission, scope = captureSessionControlScope(storedId)): void {
  const from = draftFor(storedId, scope)
  const key = journalKey(storedId, scope)
  const lineage = JSON.stringify([from, key])

  if (from !== key && !adoptedLineages.has(lineage) && adoptJournal(from, key)) {
    adoptedLineages.add(lineage)
  }

  const held = readPendingSubmission(key, entry.id)
  const owned = { ...entry, controlsOwnerKey: sessionControlOwnerKey(scope), at: Date.now() }
  submissionJournal.write(entryKey(key, entry.id), JSON.stringify(mergeReceipt(held, owned)))
}

type RawReceipts = any[]

// Retired identities are remembered per session only as long as a late snapshot can matter.
const RETIRED_MEMORY = 200

function isStale(raw: { admission_id: string; status: string; detached_hold?: CanonicalDetachedHold },
  known: Record<string, PendingSubmission>, fence?: PendingSnapshotFence) {
  return staleStatus(known[raw.admission_id], raw.status, Boolean(raw.detached_hold), fence)
}

function staleReceiptControls(entry: PendingSubmission, ownerKey: string): string[] {
  return entry.controlsOwnerKey === ownerKey ? entry.controls ?? [] : []
}

const sameOwnerPayload = (entry: PendingSubmission | undefined, ownerKey: string) =>
  entry?.controlsOwnerKey && entry.controlsOwnerKey !== ownerKey ? undefined : entry

function staleStatus(previous: PendingSubmission | undefined, status: string | undefined, held: boolean, fence?: PendingSnapshotFence) {
  // A verified worker is the one unknown -> started transition. A late snapshot must
  // neither lose a held card's protection nor resurrect it after reattachment.
  if (previous?.detachedHold || held) {
    if (predates(fence, previous?.seen)) { return true }
    if (previous?.detachedHold && status === 'started' && fence) { return false }
  }

  return (STATUS_RANK[status ?? ''] ?? -1) < (STATUS_RANK[previous?.status ?? ''] ?? -1)
}

function checkWindow(hold: CanonicalDetachedHold | null | undefined, previous?: PendingSubmission) {
  if (!hold) { return undefined }

  const prior = previous?.detachedHold
  const deadline = Date.now() + hold.remaining_s * 1000

  return {
    firstDetectedAt: hold.first_detected_at,
    duration: (hold.check_deadline_at - hold.first_detected_at) * 1000,
    deadline: prior?.firstDetectedAt === hold.first_detected_at ? Math.min(prior.deadline, deadline) : deadline
  }
}

function collectReceipts(value: RawReceipts, known: Record<string, PendingSubmission>, ownerKey: string, fence?: PendingSnapshotFence) {
  const receipts = new Map<string, PendingSubmission>()
  const admissionByInput = new Map<string, string>()

  for (const raw of value) {
    if (!raw || typeof raw.admission_id !== 'string' || !['queued', 'started', 'unknown'].includes(raw.status)) {
      continue
    }

    const id = raw.admission_id
    const stale = isStale(raw, known, fence)

    // A stale status is still a listing: the admission is pending at its stronger observed state
    // (a replayed `started` keeps an `unknown` card and its Discard). A retired one stays retired.
    if (stale && known[id]?.status === 'retired') {
      continue
    }

    if (typeof raw.input_id === 'string') {
      admissionByInput.set(raw.input_id, id)
    }

    const status = stale ? known[id].status : raw.status
    const controls = stale ? staleReceiptControls(known[id], ownerKey) : raw.controls
    const executionGeneration = stale ? known[id].executionGeneration : raw.execution_generation

    const previous = sameOwnerPayload(known[id], ownerKey)
    const input = typeof raw.input_id === 'string' ? sameOwnerPayload(known[raw.input_id], ownerKey) : undefined
    // Canonical admission ids are assigned by the owner. Only the matching input knows the typed
    // slash command. Carry its label, never its controls or receipt state, across that id change.
    receipts.set(id, {
      ...previous,
      id,
      displayText: previous?.displayText ?? (input?.text === raw.user ? input?.displayText : undefined),
      displayKind: raw.display_kind === 'hidden' ? 'hidden' : previous?.displayKind,
      text: typeof raw.user === 'string' ? raw.user : (previous?.text ?? ''),
      status,
      detachedHold: stale ? known[id].detachedHold : checkWindow(raw.detached_hold, known[id]),
      automatic: raw.automation,
      executionGeneration: typeof executionGeneration === 'number' ? executionGeneration : undefined,
      controls: Array.isArray(controls) ? controls.filter((c: unknown) => typeof c === 'string') : undefined,
      controlsOwnerKey: ownerKey
    })
  }

  return { receipts, admissionByInput }
}

// Only a snapshot at least as new as the one that last listed an admission proves it left the
// pending set. An OLDER snapshot of the same numbering (a delayed resume answer, a replayed frame)
// predates it; its absence there says nothing. A different epoch is a later numbering (owner
// restart, evicted ring): sequences cannot be compared, and the current owner is authoritative.
// An unfenced snapshot (legacy shape) keeps the previous absence rule.
const predates = (fence: PendingSnapshotFence | undefined, seen: PendingSnapshotFence | undefined) =>
  Boolean(fence && seen && fence.epoch === seen.epoch && fence.sequence < seen.sequence)

function projectQueue(
  current: QueuedPromptEntry[],
  receipts: Map<string, PendingSubmission>,
  admissionByInput: Map<string, string>,
  stillPending: Set<string>,
  draft: string
): QueuedPromptEntry[] {
  // The owner lists its admissions in FIFO order: a card it lists is shown in that order, so an
  // admission back in its queue place (a steer that never reached the turn) is not shown last.
  const order = new Map([...receipts.keys()].map((id, index) => [id, index]))
  const next: QueuedPromptEntry[] = []

  for (const entry of current) {
    if (!queueCardForDraft(entry, draft)) {
      next.push(entry)
      continue
    }
    if (entry.observedUnknown) {
      next.push(entry)
      receipts.delete(entry.id)
      continue
    }

    const submissionId = queuedSubmissionId(entry)
    const receipt = receipts.get(admissionByInput.get(submissionId) ?? submissionId)

    if (receipt) {
      if (receipt.status !== 'started' || receipt.controls?.includes('interrupt')) {
        next.push({
          ...entry,
          id: receipt.id,
          submissionId,
          localDraftKey: draft,
          manualOnly: undefined,
          displayText: entry.displayText ?? receipt.displayText,
          displayKind: receipt.displayKind ?? entry.displayKind,
          detachedHold: receipt.detachedHold,
          automatic: receipt.automatic,
          serverStatus: receipt.status,
          serverControls: receipt.controls,
          serverExecutionGeneration: receipt.executionGeneration
        })
      }

      receipts.delete(receipt.id)
    } else if (entry.queueReceipt || !entry.serverStatus || stillPending.has(entry.id)) {
      next.push(entry)
    }
  }

  for (const receipt of receipts.values()) {
    if (receipt.status !== 'started' || receipt.controls?.includes('interrupt')) {
      next.push({
        id: receipt.id,
        localDraftKey: draft,
        text: receipt.text,
        displayText: receipt.displayText,
        displayKind: receipt.displayKind,
        attachments: [],
        queuedAt: Date.now(),
        detachedHold: receipt.detachedHold,
        serverStatus: receipt.status,
        serverControls: receipt.controls,
        serverExecutionGeneration: receipt.executionGeneration,
        automatic: receipt.automatic
      })
    }
  }

  return inOwnerOrder(next, order, draft)
}

/** Listed cards take the owner's order among the slots they hold; every other card keeps its slot. */
function inOwnerOrder(entries: QueuedPromptEntry[], order: Map<string, number>, draft: string): QueuedPromptEntry[] {
  const slots = entries.flatMap((entry, index) =>
    entry.localDraftKey === draft && entry.serverStatus && order.has(entry.id) ? [index] : [])
  const listed = slots.map(index => entries[index]).sort((a, b) => (order.get(a.id) ?? 0) - (order.get(b.id) ?? 0))
  const next = [...entries]

  slots.forEach((slot, index) => {
    next[slot] = listed[index]
  })

  return next
}

function retireMissingReceipts(known: Record<string, PendingSubmission>, value: RawReceipts,
  ownerKey: string, fence?: PendingSnapshotFence): void {
  const listed = new Set(value.map(raw => raw?.admission_id))

  // Only observed server records may be retired by their later absence. The retirement is kept
  // (text dropped) so a stale snapshot that still lists the admission cannot resurrect its card.
  for (const [id, entry] of Object.entries(known)) {
    if (entry.status && entry.status !== 'retired' && sameOwnerPayload(entry, ownerKey) && !listed.has(id) &&
        !predates(fence, entry.seen)) {
      known[id] = { id, text: '', status: 'retired', controlsOwnerKey: ownerKey, at: Date.now() }
    }
  }

  const retired = Object.keys(known).filter(id => known[id].status === 'retired')

  for (const id of retired.slice(0, Math.max(0, retired.length - RETIRED_MEMORY))) {
    delete known[id]
  }
}

function updateKnownReceipts(known: Record<string, PendingSubmission>, value: RawReceipts, receipts: Map<string, PendingSubmission>,
  ownerKey: string, fence?: PendingSnapshotFence): void {
  retireMissingReceipts(known, value, ownerKey, fence)

  for (const raw of value) {
    if (typeof raw?.admission_id === 'string' && !isStale(raw, known, fence)) {
      const previous = sameOwnerPayload(known[raw.admission_id], ownerKey)
      const receipt = receipts.get(raw.admission_id)

      known[raw.admission_id] = {
        ...previous,
        displayText: receipt?.displayText ?? previous?.displayText,
        displayKind: receipt?.displayKind ?? previous?.displayKind,
        id: raw.admission_id,
        text: raw.user ?? previous?.text ?? '',
        detachedHold: checkWindow(raw.detached_hold, previous),
        // A steer in transfer reads `started` but can still go back to its queue place: it never
        // raises the admission's rank, so the owner's later `queued` listing repaints its card.
        status: raw.steering === true ? (previous?.status ?? 'queued') : raw.status,
        executionGeneration: typeof raw.execution_generation === 'number' ? raw.execution_generation : undefined,
        controls: Array.isArray(raw.controls) ? raw.controls.filter((control: unknown) => typeof control === 'string') : undefined,
        controlsOwnerKey: ownerKey,
        at: Date.now(),
        ...(fence && !predates(fence, previous?.seen) ? { seen: fence } : {})
      }
    }
  }
}

/** Project one pending snapshot onto the session's queue. `fence` orders canonical snapshots so a
 *  delayed older one cannot retire an admission a newer one still listed. `held` is the snapshot's
 *  `queue_held` (absent from an owner that cannot hold its queue on a Stop). `scope` is the owner the
 *  snapshot was read from; it defaults to the session's current control scope. */
export function reconcilePendingSubmissions(
  storedId: string,
  value: unknown,
  fence?: PendingSnapshotFence,
  held?: unknown,
  scope: SessionControlScope = captureSessionControlScope(storedId)
): void {
  if (!Array.isArray(value)) {
    return
  }

  // Project onto the key the queue panel reads: only snapshots projected there can retire a card
  // shown there. Receipts journaled under the tip before the lineage was known move along.
  const key = sessionControlLineage(storedId, scope)
  const draft = draftFor(key, scope)
  sweepSettledSubmissions()
  adoptJournal(draftFor(storedId, scope), draft)
  noteListedSubmissions(draft, value.flatMap(raw => (typeof raw?.input_id === 'string' ? [raw.input_id] : [])))

  const before = readEntries(draft)
  const known = { ...before }
  const ownerKey = sessionControlOwnerKey(scope)
  // The owner-verified barrier slice (including revoked grants and terminal acknowledgements)
  // wins over the same admission's ordinary pending row, even in a stale concurrent resume.
  const controlKey = sessionControlKey(storedId, scope)
  const pending = value.filter(raw => typeof raw?.admission_id !== 'string' ||
    !readPendingSubmission(controlKey, raw.admission_id)?.observedUnknown)
  const { receipts, admissionByInput } = collectReceipts(pending, known, ownerKey, fence)

  const stillPending = new Set(Object.values(known).filter(entry =>
    entry.status && entry.status !== 'retired' && predates(fence, entry.seen) &&
    !value.some(raw => raw?.admission_id === entry.id)).map(entry => entry.id))

  updateKnownReceipts(known, pending, receipts, ownerKey, fence)
  persistEntries(draft, before, known)

  projectSessionQueue(key, current => projectQueue(current, receipts, admissionByInput, stillPending, draft))
  reconcileQueueHold(key, draft, held, fence)
}

// The newest snapshot fence each queue's hold was read from: the hold has no per-row fence, so a
// delayed older snapshot must not lift (or set) the pause a newer one reported.
const holdFences = new Map<string, PendingSnapshotFence>()

function reconcileQueueHold(key: string, draft: string, held: unknown, fence?: PendingSnapshotFence): void {
  if (typeof held !== 'boolean' || predates(fence, holdFences.get(draft))) {
    return
  }

  if (fence) {
    holdFences.set(draft, fence)
  }

  reconcileOwnerQueueHold(key, held, draft)
}

/** Project a runtime info snapshot's pending set (and its queue hold) onto `storedId`'s queue. */
export function reconcileRuntimeInfoPending(storedId: string, info: SessionRuntimeInfo, scope?: SessionControlScope): void {
  reconcilePendingSubmissions(
    storedId,
    info.pending_submissions,
    pendingSnapshotFence(info.replay_epoch, info.last_sequence),
    info.queue_held,
    scope
  )
}

/** Only a served capability for the exact execution observed on the live stream may target Stop. */
export function pendingExecutionControl(storedId: string, live: ClientSessionState['streamExecutionControl']): { admission_id: string; execution_generation: number } | undefined {
  const scope = captureSessionControlScope(storedId)
  if (!live || live.ownerKey !== sessionControlOwnerKey(scope)) { return undefined }
  const known = readPendingSubmission(journalKey(storedId, scope), live.admission_id)

  return known?.status === 'started' && known.controlsOwnerKey === live.ownerKey && known.controls?.includes('interrupt') && known.executionGeneration === live.execution_generation
    ? { admission_id: live.admission_id, execution_generation: live.execution_generation } : undefined
}

/** Session-scoped control facts shared by primary and tiled successful resumes. */
export function reconcileSessionControlInfo(info: SessionRuntimeInfo, owner?: SessionOwnerScope, capturedScope?: SessionControlScope): void {
  if (!info.stored_session_id) { return }
  const scope = capturedScope ?? captureSessionControlScope(info.stored_session_id, owner)
  recordSessionWriteVerdict(info.stored_session_id, info.writable, scope)
  reconcileLocalQueueReceipts(info.stored_session_id, info.queue_receipts, scope)
  reconcilePendingSubmissions(info.stored_session_id, info.pending_submissions,
    pendingSnapshotFence(info.replay_epoch, info.last_sequence), info.queue_held, scope)
  reconcileBlockingUnknown(info.stored_session_id, info.blocking_unknown, scope, pendingSnapshotFence(info.replay_epoch, info.last_sequence), true, info)
}

/** Reuse the bounded retired journal, not a new profile-keyed persistence family or server verb. */
export function acknowledgeLocalQueueReceipt(entry: QueuedPromptEntry): void {
  const receipt = entry.queueReceipt

  if (!receipt?.ownerKey || receipt.status === 'queued') { return }
  const before = readEntries(receipt.ownerKey)
  const after = { ...before }
  delete after[entry.id]
  after[entry.id] = { id: entry.id, text: '', status: 'retired', localReceiptAcknowledgement: receipt }
  const retained = Object.fromEntries(Object.entries(after).slice(-RETIRED_MEMORY))
  writeEntries(receipt.ownerKey, before, retained)
}

function isLocalQueueReceiptAcknowledged(id: string, receipt: NonNullable<QueuedPromptEntry['queueReceipt']>): boolean {
  if (!receipt.ownerKey) { return false }
  const acknowledged = readPendingSubmission(receipt.ownerKey, id)?.localReceiptAcknowledgement

  return Boolean(acknowledged && (receipt.status === 'queued' || JSON.stringify(acknowledged) === JSON.stringify(receipt)))
}

function localQueueReceiptMatches(raw: RawReceipts[number], key: string, scope: SessionControlScope): boolean {
  return Boolean(raw && typeof raw.input_id === 'string' && typeof raw.session_id === 'string' &&
    sessionControlLineage(raw.session_id, scope) === key && ['queued', 'transferred', 'terminal', 'unknown'].includes(raw.status))
}

/** Durable local-queue dispositions are observations, never an outbox to drain. */
export function reconcileLocalQueueReceipts(storedId: string, value: unknown, scope: SessionControlScope = captureSessionControlScope(storedId)): void {
  if (!Array.isArray(value)) { return }
  const key = sessionControlLineage(storedId, scope)
  const ownerKey = sessionControlKey(storedId, scope)
  const draft = draftStorageKey(key, scope.profile, scope.connectionId)
  if (value.length) {
    projectSessionQueue(key, current => projectLocalReceipts(current, value, key, ownerKey, draft, scope))
  }
}

function projectLocalReceipts(current: QueuedPromptEntry[], value: RawReceipts, key: string, ownerKey: string, draft: string, scope: SessionControlScope) {
  let next = [...current]

  for (const raw of value) {
    if (!localQueueReceiptMatches(raw, key, scope)) { continue }

    const id = `local-queue:${raw.input_id}`
    const held = next.find(entry => entry.id === id && entry.queueReceipt?.ownerKey === ownerKey)
    if (held) { next = next.filter(entry => entry !== held) }

    // A delayed queue/transfer heartbeat cannot undo the restart's cancellation or uncertainty.
    if (held?.queueReceipt && held.queueReceipt.ownerKey === ownerKey && held.queueReceipt.status !== 'queued' &&
        (raw.status === 'queued' || raw.status === 'transferred')) {
      next.push(held)

      continue
    }

    if (raw.status === 'transferred' || (raw.status === 'terminal' && raw.outcome === 'completed')) { continue }
    const status: 'queued' | 'terminal' | 'unknown' = raw.status

    const queueReceipt = { status, outcome: typeof raw.outcome === 'string' ? raw.outcome : null,
      ...(typeof raw.reason === 'string' ? { reason: raw.reason } : {}), ownerKey }

    if (isLocalQueueReceiptAcknowledged(id, queueReceipt)) { continue }
    next.push({ id, localDraftKey: draft, text: typeof raw.user === 'string' ? raw.user : '', attachments: [],
      queuedAt: held?.queuedAt ?? Date.now(), serverStatus: `local_${status}`, serverControls: [], queueReceipt })
  }

  return next
}

/** Validate the exact owner reference independently of the admission's scalar metadata. */
function blockingUnknownRef(ref: unknown, storedId: string, scope: SessionControlScope): NonNullable<QueuedPromptEntry['observedUnknown']> | undefined {
  if (!ref || typeof ref !== 'object' || !('profile_id' in ref) || !('session_id' in ref) ||
      typeof ref.profile_id !== 'string' || !ref.profile_id || typeof ref.session_id !== 'string' ||
      sessionControlKey(ref.session_id, scope) !== sessionControlKey(storedId, scope)) { return undefined }

  return { ref: { profile_id: ref.profile_id, session_id: ref.session_id }, scope }
}

/** Parse the owner's metadata-only contract; no input_id or user body is read. */
function blockingUnknownReceipt(value: unknown, storedId: string, scope: SessionControlScope): PendingSubmission | undefined {
  if (!value || typeof value !== 'object') { return undefined }
  const raw = value as Record<string, unknown>
  const { admission_id: id, status, execution_generation: generation, controls } = raw
  const observedUnknown = blockingUnknownRef(raw.ref, storedId, scope)

  if (!observedUnknown || typeof id !== 'string' || !id || (status !== 'unknown' && status !== 'terminal') || typeof generation !== 'number' ||
      !Number.isSafeInteger(generation) || generation < 0 || !Array.isArray(controls) ||
      controls.some(control => control !== 'resolve_unknown')) { return undefined }

  return { id, text: '', status: status === 'terminal' ? 'retired' : controls.length ? 'unknown' : 'unavailable', executionGeneration: generation, controls: status === 'unknown' && controls.length ? ['resolve_unknown'] : [],
    controlsOwnerKey: sessionControlOwnerKey(scope), observedUnknown }
}

/** Only the typed pre-admission unknown refusal may publish recovery controls from an error. */
export function recordBlockingUnknownRefusal(error: unknown, storedId: string | null, runtimeId: string, scope: SessionControlScope): void {
  if (!(error instanceof JsonRpcGatewayError) || !error.data || typeof error.data !== 'object') { return }
  const data = error.data as Record<string, unknown>

  if (data.reason === 'SESSION_NOT_OWNED' && data.ownership_reason === 'outcome_unknown') {
    reconcileBlockingUnknown(storedId ?? runtimeId, data.blocking_unknown, scope)
  }
}

/** Visibility/control always rechecks this card's captured owner against the current route. */
export function observedUnknownMatches(storedId: string, entry: QueuedPromptEntry): boolean {
  const observed = entry.observedUnknown

  return !observed || (sessionControlOwnerKey(observed.scope) === sessionControlOwnerKey(captureSessionControlScope(storedId)) &&
    sessionControlKey(observed.ref.session_id, observed.scope) === sessionControlKey(storedId, observed.scope))
}

/** A successful resolve retires only the exact observed barrier, not a newer generation or local input. */
export function retireObservedUnknown(storedId: string, entry: QueuedPromptEntry, result: unknown): boolean {
  if (!entry.observedUnknown || !result || typeof result !== 'object') { return false }
  const receipt = result as Record<string, unknown>
  const scope = entry.observedUnknown.scope
  const ownerKey = sessionControlKey(storedId, scope)
  const before = readEntries(ownerKey)
  const held = before[entry.id]
  const ref = blockingUnknownRef(receipt.ref, storedId, scope)

  if (receipt.admission_id !== entry.id || receipt.status !== 'terminal' ||
      receipt.execution_generation !== entry.serverExecutionGeneration ||
      ref?.ref.session_id !== entry.observedUnknown.ref.session_id || ref.ref.profile_id !== entry.observedUnknown.ref.profile_id ||
      held?.observedUnknown?.ref.profile_id !== ref.ref.profile_id || held.executionGeneration !== entry.serverExecutionGeneration) { return false }

  writeEntries(ownerKey, before, { ...before, [entry.id]: { ...held, status: 'retired', controls: [], submittedInput: undefined } })
  projectSessionQueue(sessionControlLineage(storedId, scope), queue => queue.filter(current =>
    !current.observedUnknown || current.id !== entry.id || current.serverExecutionGeneration !== entry.serverExecutionGeneration ||
    sessionControlOwnerKey(current.observedUnknown.scope) !== sessionControlOwnerKey(scope)))

  return true
}

function revokeUnlistedBlockingUnknown(known: Record<string, PendingSubmission>, receipts: (PendingSubmission | undefined)[] | null, fence?: PendingSnapshotFence): void {
  if (!receipts) { return }

  for (const [id, held] of Object.entries(known)) {
    if (held.observedUnknown && held.status !== 'retired' && !receipts.some(receipt => receipt?.id === id) && !predates(fence, held.seen)) {
      // A listing can be unavailable or show only the earliest barrier. Neither proves terminal.
      known[id] = { ...held, status: 'unavailable', controls: [], ...(fence ? { seen: fence } : {}) }
    }
  }

  const retired = Object.keys(known).filter(id => known[id].status === 'retired')

  for (const id of retired.slice(0, Math.max(0, retired.length - RETIRED_MEMORY))) { delete known[id] }
}

function mergeBlockingUnknownReceipt(held: PendingSubmission | undefined, receipt: PendingSubmission,
  current: QueuedPromptEntry[], fence?: PendingSnapshotFence): PendingSubmission {
  if (held && (predates(fence, held.seen) || (held.executionGeneration ?? -1) > (receipt.executionGeneration ?? -1) ||
      held.observedUnknown?.ref.profile_id !== receipt.observedUnknown?.ref.profile_id ||
      (receipt.status === 'retired' && held.executionGeneration !== receipt.executionGeneration) ||
      (held.status === 'retired' && held.executionGeneration === receipt.executionGeneration))) { return held }

  const own = current.find(entry => entry.id === receipt.id && !entry.observedUnknown && entry.serverStatus)

  const submittedInput = receipt.status === 'retired' ? undefined : held?.submittedInput ?? (own ? {
    text: own.text, displayText: own.displayText, displayKind: own.displayKind, attachments: own.attachments,
    submissionId: own.submissionId, queuedAt: own.queuedAt
  } : undefined)

  return { ...receipt, submittedInput, ...(fence ? { seen: fence } : {}) }
}

function projectBlockingUnknownQueue(current: QueuedPromptEntry[], after: Record<string, PendingSubmission>, scope: SessionControlScope, draft: string): QueuedPromptEntry[] {
  const next = current.filter(entry => entry.observedUnknown
    ? sessionControlOwnerKey(entry.observedUnknown.scope) !== sessionControlOwnerKey(scope)
    : !entry.serverStatus || !after[entry.id]?.observedUnknown || !queueCardForDraft(entry, draft))

  for (const receipt of Object.values(after)) {
    if (!receipt.observedUnknown || receipt.status !== 'unknown') { continue }
    next.push({ text: '', attachments: [], queuedAt: Date.now(), ...receipt.submittedInput, id: receipt.id, serverStatus: 'unknown',
      serverControls: receipt.controls, serverExecutionGeneration: receipt.executionGeneration, observedUnknown: receipt.observedUnknown })
  }

  return next
}

/** Observed barriers use the existing journal, in a route-owned slice separate from submitted inputs. */
export function reconcileBlockingUnknown(storedId: string, value: unknown, scope = captureSessionControlScope(storedId), fence?: PendingSnapshotFence, complete = true, ownerInfo?: Pick<SessionRuntimeInfo, 'profile_id' | 'profile_name'>): void {
  if (!Array.isArray(value) || sessionControlOwnerKey(scope) !== sessionControlOwnerKey(captureSessionControlScope(storedId))) { return }
  const key = sessionControlLineage(storedId, scope)
  const ownerKey = sessionControlKey(storedId, scope)
  const before = readEntries(ownerKey)
  const after = { ...before }

  if (typeof ownerInfo?.profile_name === 'string' && ownerInfo.profile_name !== scope.profile) { return }
  const receipts = value.map(raw => blockingUnknownReceipt(raw, storedId, scope))

  // A malformed listing cannot prove absence, nor acquire controls.
  if (receipts.some(receipt => !receipt || (typeof ownerInfo?.profile_id === 'string' &&
      receipt.observedUnknown?.ref.profile_id !== ownerInfo.profile_id))) { return }

  revokeUnlistedBlockingUnknown(after, complete ? receipts : null, fence)
  const draft = draftFor(key, scope)
  projectSessionQueue(key, current => {
    const own = current.filter(entry => queueCardForDraft(entry, draft))
    for (const receipt of receipts) {
      if (!receipt) { continue }
      after[receipt.id] = mergeBlockingUnknownReceipt(before[receipt.id], receipt, own, fence)
    }
    writeEntries(ownerKey, before, after)
    return projectBlockingUnknownQueue(current, after, scope, draft)
  })
}

/** The fence of a canonical frame or snapshot, when it carries a usable one. */
export function pendingSnapshotFence(epoch: unknown, sequence: unknown): PendingSnapshotFence | undefined {
  return typeof epoch === 'string' && epoch && typeof sequence === 'number' && Number.isFinite(sequence)
    ? { epoch, sequence }
    : undefined
}
