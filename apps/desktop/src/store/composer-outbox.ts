import { onListedSubmissions } from './admitted-submissions'
import { type ComposerAttachment, isTileDraftScope, revokeAttachmentPreviewUrls, draftKey as scopeKey } from './composer'
import { draftAddress } from './composer-draft-owner'
import { type ComposerDraftRetry, draftRetryTextMatches } from './composer-draft-retry'
import { sendLanded } from './composer-outbox-landed'
import type { ReplyTarget } from './reply-target'
import { submissionJournal } from './submission-journal'

// Enter clears the composer and hands the words to an async send chain (session resume or create,
// attachment sync, the prepared journal) before `prompt.submit` is written. Closing or reloading the
// window inside that gap ended the page with the words only in JS memory: nothing reached the
// backend, and the emptied draft is what persisted. Each send is journaled here synchronously at
// Enter and retired once the composer knows its outcome (accepted, or given back by the rejection
// path). An entry no live page holds is a send its page never finished: the next load of its draft
// scope restores it as the draft with its retry identity, so sending it again is the explicit retry
// under the same submission id and the owner never runs it twice. Restored, never re-sent on its
// own: like the prepared journal, this is not an automatic outbox. An entry whose send the owner
// already admitted (the window closed after the frame left but before the ack came back) is in the
// owner's pending snapshot or stored transcript under its submission id: it is dropped instead, so
// a send is never both shown and offered again.
//
// The saved draft can already hold the same words (main's draft persistence wrote them before the
// send cleared the composer). Then the entry hands that draft its identity instead of being offered
// later beside it: two copies of one send, each with its own id, would both run.
const PREFIX = 'hermes:composer-outbox:v1:'
// An entry older than this is no longer a send the user is waiting on: dropped, never offered. A week,
// so a send cut off before a weekend away still comes back.
const ENTRY_TTL_MS = 7 * 24 * 60 * 60_000

interface OutboxEntry {
  scope: string
  retry: ComposerDraftRetry
  /** When Enter journaled it (ms): bounds the transcript search for its stored row and its lifetime. */
  at: number
}

// Journal keys of sends this page has in flight: key -> release of the Web Lock that marks the
// entry as owned by a live page for every other window of the origin.
const ownedHere = new Map<string, () => void>()

// A refused send can be parked behind newer edits. Keep its live file handles and
// quote excerpts in this page only (File objects and reply quotes never go to storage).
// A durable journal stays authoritative across windows. Only a send we could not
// journal can use its in-memory copy without a stored record.
const deferred = new Map<
  string,
  { entry: OutboxEntry; attachments: ComposerAttachment[]; replyTo?: ReplyTarget; localOnly: boolean }
>()

const entryKey = (scope: string, id: string) => `${PREFIX}${JSON.stringify([scope, id])}`
const scopePrefix = (scope: string) => `${PREFIX}[${JSON.stringify(scope)},`
const lockName = (key: string) => `${key}:owner`

const locks = () => (typeof navigator === 'undefined' ? undefined : navigator.locks)

function read(key: string, raw?: string | null): OutboxEntry | undefined {
  const held = deferred.get(key)
  try {
    const text = held?.localOnly ? null : (raw !== undefined ? raw : submissionJournal.read(key))
    const entry: OutboxEntry | null = held?.localOnly ? held.entry : JSON.parse(text || 'null')

    if (held && (entry?.at !== held.entry.at || Date.now() - held.entry.at >= ENTRY_TTL_MS)) {
      // Expired, replaced or consumed by a different window.
      releaseDeferred(key)
    }

    return entry &&
      typeof entry.scope === 'string' &&
      typeof entry.retry?.text === 'string' &&
      typeof entry.retry.id === 'string' &&
      entryKey(entry.scope, entry.retry.id) === key &&
      typeof entry.at === 'number' &&
      Date.now() - entry.at < ENTRY_TTL_MS
      ? entry
      : undefined
  } catch {
    return undefined
  }
}

function releaseDeferred(key: string, discard = true) {
  const held = deferred.get(key)
  if (held && discard) { revokeAttachmentPreviewUrls(held.attachments) }
  deferred.delete(key)
}

function remove(key: string, discard = true) {
  if (!deferred.get(key)?.localOnly) { write(key, undefined) }
  releaseDeferred(key, discard)
}

function write(key: string, entry: OutboxEntry | undefined): 'ok' | 'quota' | 'blocked' {
  try {
    if (submissionJournal.write(key, entry ? JSON.stringify(entry) : null, true)) {
      return 'ok'
    }

    return 'blocked'
  } catch (error) {
    // Best-effort like the draft text itself (quota/private mode never blocks a send).
    return error instanceof DOMException && error.name === 'QuotaExceededError' ? 'quota' : 'blocked'
  }
}

/** Prefer keeping the old record until the new one exists. Near quota there
 *  may only be room for one. Retry in that slot and put it back on failure. */
function transfer(from: string, to: string, entry: OutboxEntry): boolean {
  const status = write(to, entry)
  if (status === 'ok') {
    write(from, undefined)

    return true
  }

  // Some read-only stores report quota on *every* set, even on the old slot.
  const original = status === 'quota' && read(from)
  if (!original || write(from, original) !== 'ok' || write(from, undefined) !== 'ok') {
    return false
  }

  if (write(to, entry) === 'ok') {
    return true
  }

  write(from, original)

  return false
}

function hold(key: string): void {
  ownedHere.set(key, () => undefined)
  void locks()?.request(lockName(key), () =>
    ownedHere.has(key) ? new Promise<void>(release => ownedHere.set(key, release)) : undefined
  )
}

export interface OutgoingSend {
  /** The send's draft scope changed (a fresh chat's create handoff assigned its session). */
  move: (scope: string | null) => void
  /** New edits occupy this composer. Offer the interrupted intent on a
   *  later empty load, after checking whether the owner already admitted it. */
  defer: (attachments?: ComposerAttachment[], replyTo?: ReplyTarget) => void
  /** The composer knows the outcome: drop the entry and release its owner lock. */
  retire: () => void
}

/** Journal one send synchronously, before any await of the send chain can be cut by unload. */
export function journalOutgoingSend(scope: string | null, retry: ComposerDraftRetry): OutgoingSend {
  const entry = { at: Date.now(), scope: scopeKey(scope), retry }
  let key = entryKey(entry.scope, retry.id)
  let saved = key
  let localOnly = write(key, entry) !== 'ok'
  hold(key)

  const release = (held: string) => {
    const unlock = ownedHere.get(held)
    ownedHere.delete(held)
    unlock?.()
  }

  const saveAssignment = () => {
    if (saved !== key && transfer(saved, key, entry)) {
      localOnly = false
      release(saved)
      saved = key
    }
  }

  const finish = (retire: boolean, attachments: ComposerAttachment[] = [], replyTo?: ReplyTarget) => {
    if (retire) {
      if (!localOnly) { write(saved, undefined) }
      releaseDeferred(key)
    } else if (ownedHere.has(key)) {
      saveAssignment()
      if (attachments.length || replyTo || localOnly) {
        const retainedKey = localOnly ? key : saved
        deferred.set(retainedKey, { entry, attachments, replyTo, localOnly })
      }
    }
    release(key)
    if (saved !== key) {
      release(saved)
    }
  }

  return {
    defer: (attachments, replyTo) => finish(false, attachments, replyTo),
    move: next => {
      const nextScope = scopeKey(next)
      const destination = entryKey(nextScope, retry.id)
      if (!ownedHere.has(key) || destination === key) {
        return
      }

      // Keep the assigned scope live even when only its old record fits.
      if (saved !== key) {
        release(key)
      }
      key = destination
      entry.scope = nextScope
      if (key !== saved) {
        hold(key)
        saveAssignment()
      }
    },
    retire: () => finish(true)
  }
}

// A snapshot can list the admission only after the draft was offered (the owner committed the dead
// page's frame after this page's resume, or the snapshot came late). The owner's listing is the
// answer: `withdraw` takes the offered draft back if the composer still holds it untouched.
const WITHDRAW_WATCH_MS = 120_000

function withdrawOnceListed(entry: OutboxEntry, { current, withdraw }: InterruptedSendHandlers): void {
  let stop = () => {}
  const timer = setTimeout(() => stop(), WITHDRAW_WATCH_MS)

  stop = onListedSubmissions(entry.scope, ids => {
    if (ids.has(entry.retry.id)) {
      clearTimeout(timer)
      stop()
      if (current()) {
        withdraw(entry.retry)
      }
    }
  })
}

/** Outbox keys no live page of this window holds. Sweep expired entries
 *  only when opening that exact scope. A global inventory is read-only. */
function orphanKeys(scope?: string): string[] {
  const keys: string[] = []
  const dead: string[] = []
  const prefix = scope === undefined ? PREFIX : scopePrefix(scope)

  if (scope !== undefined && !draftAddress(scope)) {
    return keys
  }

  const candidates = new Set<string>(deferred.keys())
  for (const key of submissionJournal.keys()) {
    if (key?.startsWith(prefix)) { candidates.add(key) }
  }

  for (const key of candidates) {
    if (!key.startsWith(prefix) || ownedHere.has(key)) {
      continue
    }

    const held = deferred.get(key)
    // A denied read is not evidence that an interrupted draft expired.
    const raw = held?.localOnly ? null : submissionJournal.read(key)
    if (!held?.localOnly && raw === null) {
      if (held) { releaseDeferred(key) }
      continue
    }
    const entry = read(key, raw)

    if (!entry && scope !== undefined) {
      dead.push(key)
    } else if (entry && (scope !== undefined || draftAddress(entry.scope))) {
      keys.push(key)
    }
  }

  dead.forEach(key => remove(key))

  return keys.sort()
}

// A failed create or a reload can leave an earlier send behind a newer
// draft. The live assignment listener moves only sends this page still owns.
const tileTransfers = new Map<string, Promise<unknown>>()

export function migrateInterruptedTileSends(from: string, to: string): void {
  if (!isTileDraftScope(from) || from === to || !draftAddress(to)) {
    return
  }

  const move = (key: string) => {
    const entry = read(key)
    if (!entry || ownedHere.has(key)) {
      return
    }

    const destination = entryKey(to, entry.retry.id)
    if (!ownedHere.has(destination) && !read(destination)) {
      const next = { ...entry, scope: to }
      const held = deferred.get(key)
      const moved = transfer(key, destination, next)
      if (held && (moved || held.localOnly)) {
        deferred.delete(key)
        deferred.set(destination, { ...held, entry: next, localOnly: !moved })
      }
    }
  }

  try {
    const keys = orphanKeys(from)
    const manager = locks()
    if (!manager || !keys.length) {
      keys.forEach(move)

      return
    }

    // Never take an entry from a live window. A freshly mounted empty
    // composer can wait for the lock check without delaying the tab itself.
    const done = Promise.allSettled(
      keys.map(key => manager.request(lockName(key), { ifAvailable: true }, lock => (lock ? move(key) : undefined)))
    )
    tileTransfers.set(to, done)
    void done.then(() => {
      if (tileTransfers.get(to) === done) {
        tileTransfers.delete(to)
      }
    })
  } catch {
    // Blocked storage cannot prevent session creation.
  }
}

/** A fresh binding cannot inherit a different chat's in-flight or interrupted
 *  send. Unlike orphan recovery, this check never adopts or prunes entries. */
export function hasOutgoingSend(...scopes: string[]): boolean {
  const prefixes = scopes.map(scope => scopePrefix(scopeKey(scope)))
  for (const key of ownedHere.keys()) {
    if (prefixes.some(prefix => key.startsWith(prefix))) {
      return true
    }
  }
  for (const key of deferred.keys()) {
    if (prefixes.some(prefix => key.startsWith(prefix)) && read(key)) { return true }
  }

  try {
    const storage = window.localStorage
    const count = storage.length
    for (let index = 0; index < count; index += 1) {
      const key = storage.key(index)
      if (key?.startsWith(PREFIX) && prefixes.some(prefix => key.startsWith(prefix)) && read(key)) {
        return true
      }
    }
  } catch {
    // Private windows can lack localStorage. Live sends were checked above.
  }

  return false
}

/** Stored-session scopes with an interrupted send (the dead-session prune probes these). */
export function interruptedSendScopes(): string[] {
  return [...new Set(orphanKeys().flatMap(key => read(key)?.scope ?? []))]
}

/** The session is gone: its interrupted sends can never be offered again. */
export function dropInterruptedSends(scope: string): void {
  orphanKeys(scope).forEach(key => remove(key))
}

export interface InterruptedSendHandlers {
  /** Invalidated on unmount and on a switch of either session or owner. */
  current: () => boolean
  /** Put the send in the (empty) composer; false leaves the entry for a later load. */
  offer: (retry: ComposerDraftRetry, attachments?: ComposerAttachment[], replyTo?: ReplyTarget) => boolean
  /** The owner already holds an adopted send: drop a draft that still is exactly those words. */
  landed: (retry: ComposerDraftRetry) => void
  /** The owner listed it after it was offered: take the offered draft back if untouched. */
  withdraw: (retry: ComposerDraftRetry) => void
}

// Offered or adopted: the composer now holds the send under its identity. Its landed check still
// runs, so a copy of a send the owner holds is taken back instead of inviting a second Enter.
async function settleTaken(entry: OutboxEntry, handlers: InterruptedSendHandlers): Promise<void> {
  const held = await sendLanded(entry.scope, entry.retry.id, entry.at, handlers.current)
  if (!handlers.current()) {
    return
  }

  if (held) {
    handlers.landed(entry.retry)
  } else {
    withdrawOnceListed(entry, handlers)
  }
}

/** The saved draft `text` (written at `savedAt`) already brought an interrupted send of `scope` back:
 *  it was persisted before the send cleared the composer. `adopt` hands that send's identity to the
 *  draft (false: the composer changed meanwhile, the entry stays for a later load) and the entry is
 *  retired so it is never offered beside it.
 *
 *  Only a draft saved before the send counts: equal words typed again later are a new message. And
 *  only under the entry's Web Lock, like `restoreInterruptedSend`: a held lock is a live window's send
 *  still in flight, never a copy this draft may take over. */
export async function adoptInterruptedSend(
  scope: string | null | undefined,
  text: string,
  savedAt: number | undefined,
  handlers: InterruptedSendHandlers & { adopt: (retry: ComposerDraftRetry) => boolean }
): Promise<void> {
  if (!text.trim() || savedAt === undefined || !handlers.current()) {
    return
  }

  const transfer = tileTransfers.get(scopeKey(scope))
  if (transfer) {
    await transfer
  }

  const savedBefore = (entry: OutboxEntry | undefined): entry is OutboxEntry =>
    Boolean(entry && savedAt <= entry.at && draftRetryTextMatches(entry.retry, text))

  const take = (key: string) => {
    const entry = read(key)

    // A send explicitly deferred by this page already has a different draft in front of it.
    if (handlers.current() && !ownedHere.has(key) && !deferred.has(key) &&
        savedBefore(entry) && handlers.adopt(entry.retry)) {
      remove(key)
      void settleTaken(entry, handlers)

      return true
    }

    return false
  }

  const available = locks()

  for (const key of orphanKeys(scopeKey(scope)).filter(key => savedBefore(read(key)))) {
    const taken = available
      ? await available.request(lockName(key), { ifAvailable: true }, lock => Boolean(lock && take(key)))
      : take(key)

    if (taken) {
      return
    }
  }
}

/** Offer `scope`'s interrupted sends (ones no live page owns) to an empty composer: an entry is
 *  removed when its send already landed in the stored transcript or when `offer` took it, so a
 *  composer the user already typed into leaves it for the next load. */
export async function restoreInterruptedSend(
  scope: string | null | undefined,
  handlers: InterruptedSendHandlers
): Promise<void> {
  const transfer = tileTransfers.get(scopeKey(scope))
  if (transfer) {
    await transfer
  }

  const take = async (key: string) => {
    const entry = read(key)

    if (!entry || ownedHere.has(key) || !handlers.current()) {
      return
    }

    const held = await sendLanded(entry.scope, entry.retry.id, entry.at, handlers.current)
    if (!handlers.current() || ownedHere.has(key) || read(key)?.at !== entry.at) {
      return
    }

    if (held) {
      remove(key)
      return
    }

    const parked = deferred.get(key)
    const attachments = parked?.attachments
    const offered =
      attachments?.length || parked?.replyTo
        ? handlers.offer(entry.retry, attachments ?? [], parked?.replyTo)
        : handlers.offer(entry.retry)
    if (offered) {
      remove(key, false)
      withdrawOnceListed(entry, handlers)
    }
  }

  const available = locks()

  for (const key of orphanKeys(scopeKey(scope))) {
    if (!available) {
      await take(key)
    } else {
      // A held lock is another live window's send still in flight: never adopted from here. The
      // lock stays held across the transcript read, so two windows never both adopt one entry.
      await available.request(lockName(key), { ifAvailable: true }, lock => (lock ? take(key) : undefined))
    }
  }
}
