import { atom } from 'nanostores'

import {
  currentAuthCacheEpoch,
  currentIdbGeneration,
  ensureAuthCacheAccess,
  isGatedBrowserHostMode,
  type MacCacheScope,
  macCacheScopeKey,
  readAuthCacheLifecycleState,
  readCacheScopeCookie,
  readMacCacheScope,
  registerAuthBoundCacheWiper,
  retireIdbGeneration,
  subscribeAuthCacheWipe
} from '@/lib/auth-cache-lifecycle'
import type { ChatMessage } from '@/lib/chat-messages'
import { withUniqueToolCallIdsWithinMessage } from '@/lib/chat-messages'
import { saveTranscriptTail, type TranscriptTailScope } from '@/store/transcript-tail-cache'
import type { SessionInfo } from '@/types/hermes'

export const SWR_IDB_DB_PREFIX = 'hermes-swr-v1-g'
export const SWR_IDB_VERSION = 1
export const SWR_IDB_KV_STORE = 'kv'
export const SWR_IDB_TAILS_STORE = 'tails'
export const SWR_IDB_DEFAULT_BLOCKED_TIMEOUT_MS = 1_500

export const L1_HOT_BOOT_SHELL_KEY = 'hermes.swr.l1-shell.v1'
export const L1_HOT_BOOT_SHELL_MAX_BYTES = 30 * 1024

const SWR_IDB_PENDING_DELETE_KEY = 'hermes.swr.pending-delete-dbs.v1'
const LEGACY_TAIL_STORAGE_PREFIXES = [
  'hermes.transcript-tail.v2:',
  'hermes.transcript-tail.v2-index',
  'hermes.transcript-tail.v1'
] as const
const TAIL_MESSAGES_LIMIT = 40
const MAX_IDB_TAIL_ENTRIES = 120

/** True once the `<30 KB` L1 hot-boot shell has painted cached data on cold boot,
 *  allowing `GatewayConnectingOverlay` to stay non-blocking. */
export const $hotBootShellPainted = atom(false)

export interface SwrIdbPrincipalBinding {
  accountIdentity: null | string
  idbGeneration: number
  loginGeneration: null | string
  logoutEpoch: number
  scopeToken: string
}

interface SwrIdbEnvelope<T> {
  v: 1
  accountIdentity: null | string
  idbGeneration: number
  key: string
  loginGeneration: null | string
  logoutEpoch: number
  savedAt: number
  scopeToken: string
  value: T
}

export type HotBootShellRow = Pick<
  SessionInfo,
  'connection_id' | 'id' | 'last_active' | 'pinned' | 'profile' | 'started_at' | 'title' | 'unread'
>

export interface HotBootShellPayload {
  activeSessionId?: null | string
  connectionId?: string
  profile?: string
  savedAt: number
  sidebarRows?: HotBootShellRow[]
}

interface L1HotBootShellEnvelope {
  v: 1
  accountIdentity: null | string
  idbGeneration: number
  loginGeneration: null | string
  logoutEpoch: number
  payload: HotBootShellPayload
  scopeToken: string
}

export type SwrIdbDeleteStatus = 'blocked-retired' | 'deleted' | 'error' | 'unavailable'

export interface SwrIdbDeleteResult {
  dbName: string
  retiredGeneration: number
  status: SwrIdbDeleteStatus
}

const openHandles = new Map<string, IDBDatabase>()
const knownDbNames = new Set<string>()
let swrIdbActivated = false
let legacyTailsRetired = false

function safeLocalStorage(): Storage | null {
  if (typeof window === 'undefined') {
    return null
  }

  try {
    return window.localStorage
  } catch {
    return null
  }
}

function getIdbFactory(): IDBFactory | null {
  if (typeof globalThis === 'undefined') {
    return null
  }

  try {
    const factory = (globalThis as { indexedDB?: IDBFactory }).indexedDB

    return factory && typeof factory.open === 'function' && typeof factory.deleteDatabase === 'function'
      ? factory
      : null
  } catch {
    return null
  }
}

export function isSwrIdbAvailable(): boolean {
  return getIdbFactory() !== null
}

export function isSwrIdbActivated(): boolean {
  return swrIdbActivated
}

export function swrIdbDatabaseName(generation: number): string {
  return `${SWR_IDB_DB_PREFIX}${Math.max(1, Math.floor(generation))}`
}

function readPendingDeleteDbNames(): string[] {
  const store = safeLocalStorage()

  if (!store) {
    return []
  }

  try {
    const raw = store.getItem(SWR_IDB_PENDING_DELETE_KEY)

    if (!raw) {
      return []
    }

    const parsed = JSON.parse(raw) as unknown

    return Array.isArray(parsed) ? parsed.filter((name): name is string => typeof name === 'string' && name.length > 0) : []
  } catch {
    return []
  }
}

function writePendingDeleteDbNames(names: Iterable<string>): void {
  const store = safeLocalStorage()

  if (!store) {
    return
  }

  const list = [...new Set(names)].filter(Boolean)

  try {
    if (list.length === 0) {
      store.removeItem(SWR_IDB_PENDING_DELETE_KEY)
    } else {
      store.setItem(SWR_IDB_PENDING_DELETE_KEY, JSON.stringify(list))
    }
  } catch {
    // Best effort.
  }
}

function addPendingDeleteDbName(dbName: string): void {
  const existing = readPendingDeleteDbNames()

  if (!existing.includes(dbName)) {
    existing.push(dbName)
    writePendingDeleteDbNames(existing)
  }
}

function removePendingDeleteDbName(dbName: string): void {
  const existing = readPendingDeleteDbNames()
  const filtered = existing.filter(name => name !== dbName)

  if (filtered.length !== existing.length) {
    writePendingDeleteDbNames(filtered)
  }
}

/**
 * Resolve the authenticated principal binding required before any IDB or L1
 * hot-boot shell read/write.
 *
 * Fail-closed:
 * - Web gated mode requires `__Host-hermes_cache_scope` (or dev http fallback)
 *   matching `lifecycle.loginGeneration`.
 * - Mac / Desktop mode requires a non-empty `(connectionId, credentialIdentity)`.
 * - Any epoch drift (frozen tab / cross-tab logout) returns `null`.
 */
export function resolveSwrIdbPrincipalBinding(
  macScope?: MacCacheScope | null,
  expectedEpoch?: number
): SwrIdbPrincipalBinding | null {
  if (!ensureAuthCacheAccess(expectedEpoch)) {
    return null
  }

  const lifecycle = readAuthCacheLifecycleState()
  const observedEpoch = currentAuthCacheEpoch()

  if (lifecycle.logoutEpoch !== observedEpoch) {
    return null
  }

  const idbGeneration = currentIdbGeneration()

  if (isGatedBrowserHostMode()) {
    const cookie = readCacheScopeCookie()

    if (!cookie || lifecycle.loginGeneration !== cookie) {
      return null
    }

    return {
      accountIdentity: lifecycle.accountIdentity,
      idbGeneration,
      loginGeneration: lifecycle.loginGeneration,
      logoutEpoch: lifecycle.logoutEpoch,
      scopeToken: `web:${cookie}`
    }
  }

  const resolvedMac = macScope ?? readMacCacheScope()
  const connectionId = String(resolvedMac?.connectionId ?? '').trim()
  const credentialIdentity = String(resolvedMac?.credentialIdentity ?? '').trim()

  if (!connectionId || !credentialIdentity) {
    return null
  }

  return {
    accountIdentity: lifecycle.accountIdentity,
    idbGeneration,
    loginGeneration: lifecycle.loginGeneration,
    logoutEpoch: lifecycle.logoutEpoch,
    scopeToken: `mac:${macCacheScopeKey(connectionId, credentialIdentity)}`
  }
}

function bindingsMatch(a: SwrIdbPrincipalBinding, b: Pick<SwrIdbPrincipalBinding, keyof SwrIdbPrincipalBinding>): boolean {
  return (
    a.scopeToken === b.scopeToken &&
    a.loginGeneration === b.loginGeneration &&
    a.accountIdentity === b.accountIdentity &&
    a.logoutEpoch === b.logoutEpoch &&
    a.idbGeneration === b.idbGeneration
  )
}

function closeOpenHandle(dbName: string, db?: IDBDatabase): void {
  const target = db ?? openHandles.get(dbName)

  if (!target) {
    return
  }

  if (openHandles.get(dbName) === target) {
    openHandles.delete(dbName)
  }

  try {
    target.close()
  } catch {
    // Best effort: handle may already be closing.
  }
}

/** Close all open IDB handles in this tab (used on `onversionchange`, cross-tab
 *  wipe broadcast, logout, and gateway switch). */
export function closeAllOpenSwrIdbHandles(): void {
  for (const [dbName, db] of [...openHandles.entries()]) {
    closeOpenHandle(dbName, db)
  }
}

function openSwrDatabase(
  binding: SwrIdbPrincipalBinding,
  blockedTimeoutMs = SWR_IDB_DEFAULT_BLOCKED_TIMEOUT_MS
): Promise<IDBDatabase | null> {
  const factory = getIdbFactory()

  if (!factory) {
    return Promise.resolve(null)
  }

  const dbName = swrIdbDatabaseName(binding.idbGeneration)
  knownDbNames.add(dbName)

  const existing = openHandles.get(dbName)

  if (existing) {
    return Promise.resolve(existing)
  }

  return new Promise(resolve => {
    let settled = false
    let blockedTimer: ReturnType<typeof setTimeout> | null = null

    const finish = (db: IDBDatabase | null) => {
      if (settled) {
        if (db) {
          try {
            db.close()
          } catch {
            // ignore
          }
        }

        return
      }

      settled = true

      if (blockedTimer !== null) {
        clearTimeout(blockedTimer)
        blockedTimer = null
      }

      resolve(db)
    }

    let request: IDBOpenDBRequest

    try {
      request = factory.open(dbName, SWR_IDB_VERSION)
    } catch {
      finish(null)

      return
    }

    request.onupgradeneeded = () => {
      const db = request.result

      if (!db.objectStoreNames.contains(SWR_IDB_KV_STORE)) {
        db.createObjectStore(SWR_IDB_KV_STORE, { keyPath: 'key' })
      }

      if (!db.objectStoreNames.contains(SWR_IDB_TAILS_STORE)) {
        const store = db.createObjectStore(SWR_IDB_TAILS_STORE, { keyPath: 'key' })
        store.createIndex('savedAt', 'savedAt', { unique: false })
      }
    }

    request.onblocked = () => {
      if (blockedTimer !== null) {
        return
      }

      blockedTimer = setTimeout(() => {
        blockedTimer = null
        finish(null)
      }, Math.max(1, blockedTimeoutMs))
    }

    request.onerror = () => {
      finish(null)
    }

    request.onsuccess = () => {
      const db = request.result

      // Always handle `onversionchange` so a sibling tab's `deleteDatabase`
      // never blocks on this tab's open handle.
      db.onversionchange = () => {
        closeOpenHandle(dbName, db)
      }

      db.onclose = () => {
        if (openHandles.get(dbName) === db) {
          openHandles.delete(dbName)
        }
      }

      // Re-validate auth/epoch/generation after async open: if a wipe occurred
      // while opening (e.g. frozen tab woke up), close immediately and fail closed.
      if (!ensureAuthCacheAccess(binding.logoutEpoch) || currentIdbGeneration() !== binding.idbGeneration) {
        try {
          db.close()
        } catch {
          // ignore
        }

        finish(null)

        return
      }

      openHandles.set(dbName, db)
      finish(db)
    }
  })
}

function idbReadRecord<T>(
  db: IDBDatabase,
  storeName: string,
  key: string
): Promise<SwrIdbEnvelope<T> | null> {
  return new Promise(resolve => {
    try {
      const tx = db.transaction(storeName, 'readonly')
      const store = tx.objectStore(storeName)
      const req = store.get(key)

      req.onsuccess = () => {
        resolve((req.result as SwrIdbEnvelope<T> | undefined) ?? null)
      }

      req.onerror = () => {
        resolve(null)
      }
    } catch {
      resolve(null)
    }
  })
}

function idbWriteRecord<T>(
  db: IDBDatabase,
  storeName: string,
  envelope: SwrIdbEnvelope<T>,
  maxEntries?: number
): Promise<boolean> {
  return new Promise(resolve => {
    try {
      const tx = db.transaction(storeName, 'readwrite')
      const store = tx.objectStore(storeName)
      store.put(envelope)

      if (maxEntries && storeName === SWR_IDB_TAILS_STORE && store.indexNames.contains('savedAt')) {
        const countReq = store.count()

        countReq.onsuccess = () => {
          const overflow = countReq.result - maxEntries

          if (overflow <= 0) {
            return
          }

          let remaining = overflow
          const cursorReq = store.index('savedAt').openCursor()

          cursorReq.onsuccess = () => {
            const cursor = cursorReq.result

            if (!cursor || remaining <= 0) {
              return
            }

            cursor.delete()
            remaining -= 1
            cursor.continue()
          }
        }
      }

      tx.oncomplete = () => resolve(true)
      tx.onerror = () => resolve(false)
      tx.onabort = () => resolve(false)
    } catch {
      resolve(false)
    }
  })
}

/**
 * Delete a single IndexedDB database with bounded `onblocked` timeout and
 * fail-closed generation retirement so a stuck/blocked deletion NEVER hangs
 * logout or leaks stale principal data.
 */
export function deleteSwrIdbDatabase(
  dbName: string,
  options?: { blockedTimeoutMs?: number }
): Promise<SwrIdbDeleteResult> {
  const factory = getIdbFactory()
  const blockedTimeoutMs = Math.max(1, options?.blockedTimeoutMs ?? SWR_IDB_DEFAULT_BLOCKED_TIMEOUT_MS)

  closeOpenHandle(dbName)

  if (!factory) {
    return Promise.resolve({
      dbName,
      retiredGeneration: currentIdbGeneration(),
      status: 'unavailable'
    })
  }

  return new Promise(resolve => {
    let settled = false
    let blockedTimer: ReturnType<typeof setTimeout> | null = null

    const finish = (status: SwrIdbDeleteStatus, retiredGeneration: number) => {
      if (settled) {
        return
      }

      settled = true

      if (blockedTimer !== null) {
        clearTimeout(blockedTimer)
        blockedTimer = null
      }

      resolve({ dbName, retiredGeneration, status })
    }

    let req: IDBOpenDBRequest

    try {
      req = factory.deleteDatabase(dbName)
    } catch {
      addPendingDeleteDbName(dbName)
      const retiredGeneration = retireIdbGeneration()
      finish('error', retiredGeneration)

      return
    }

    req.onsuccess = () => {
      knownDbNames.delete(dbName)
      removePendingDeleteDbName(dbName)
      finish('deleted', currentIdbGeneration())
    }

    req.onerror = () => {
      addPendingDeleteDbName(dbName)
      const retiredGeneration = retireIdbGeneration()
      finish('error', retiredGeneration)
    }

    req.onblocked = () => {
      // Close any local handle that might still be open.
      closeOpenHandle(dbName)

      if (blockedTimer !== null) {
        return
      }

      blockedTimer = setTimeout(() => {
        blockedTimer = null
        // Fail-closed generation retirement: bump generation so no tab can
        // ever open or paint from the blocked DB, and queue for future cleanup.
        addPendingDeleteDbName(dbName)
        const retiredGeneration = retireIdbGeneration()
        finish('blocked-retired', retiredGeneration)
      }, blockedTimeoutMs)
    }
  })
}

/**
 * Wipe all known & pending IndexedDB SWR databases, close open handles, clear
 * the `<30 KB` L1 hot-boot shell, and return per-DB deletion outcomes.
 */
export async function wipeSwrIdb(options?: { blockedTimeoutMs?: number }): Promise<SwrIdbDeleteResult[]> {
  clearHotBootShell()
  closeAllOpenSwrIdbHandles()

  const currentGen = currentIdbGeneration()
  const targets = new Set<string>([
    ...knownDbNames,
    ...readPendingDeleteDbNames(),
    swrIdbDatabaseName(currentGen),
    ...(currentGen > 1 ? [swrIdbDatabaseName(currentGen - 1)] : [])
  ])

  const results: SwrIdbDeleteResult[] = []

  for (const dbName of targets) {
    const result = await deleteSwrIdbDatabase(dbName, options)
    results.push(result)
  }

  return results
}

function triggerSwrIdbWipe(): void {
  void wipeSwrIdb()
}

/** Opportunistically retry deleting any previously `onblocked` DBs at boot. */
export async function cleanupPendingRetiredSwrDbs(options?: { blockedTimeoutMs?: number }): Promise<void> {
  const pending = readPendingDeleteDbNames()

  for (const dbName of pending) {
    await deleteSwrIdbDatabase(dbName, options)
  }
}

/** Read a principal-scoped KV entry from IndexedDB. Returns `null` on any
 *  auth, principal, epoch, or generation mismatch (fail-closed). */
export async function readSwrIdbValue<T>(
  key: string,
  options?: { macScope?: MacCacheScope | null }
): Promise<T | null> {
  const binding = resolveSwrIdbPrincipalBinding(options?.macScope)

  if (!binding) {
    return null
  }

  const db = await openSwrDatabase(binding)

  if (!db) {
    return null
  }

  const record = await idbReadRecord<T>(db, SWR_IDB_KV_STORE, key)

  // Re-verify principal binding after async read to prevent frozen-tab / race leaks.
  const bindingAfter = resolveSwrIdbPrincipalBinding(options?.macScope, binding.logoutEpoch)

  if (!record || !bindingAfter || !bindingsMatch(binding, bindingAfter) || record.v !== 1) {
    return null
  }

  if (!bindingsMatch(bindingAfter, record)) {
    return null
  }

  return record.value
}

/** Write a principal-scoped KV entry to IndexedDB. Drops silently if the tab's
 *  epoch or principal changed before or during the async write. */
export async function writeSwrIdbValue<T>(
  key: string,
  value: T,
  options?: { expectedEpoch?: number; macScope?: MacCacheScope | null }
): Promise<boolean> {
  const binding = resolveSwrIdbPrincipalBinding(options?.macScope, options?.expectedEpoch)

  if (!binding) {
    return false
  }

  const db = await openSwrDatabase(binding)

  if (!db) {
    return false
  }

  // Re-check before opening readwrite transaction (blocks frozen-tab late writes).
  const bindingBeforeWrite = resolveSwrIdbPrincipalBinding(options?.macScope, binding.logoutEpoch)

  if (!bindingBeforeWrite || !bindingsMatch(binding, bindingBeforeWrite)) {
    return false
  }

  const ok = await idbWriteRecord(db, SWR_IDB_KV_STORE, {
    v: 1,
    accountIdentity: binding.accountIdentity,
    idbGeneration: binding.idbGeneration,
    key,
    loginGeneration: binding.loginGeneration,
    logoutEpoch: binding.logoutEpoch,
    savedAt: Date.now(),
    scopeToken: binding.scopeToken,
    value
  })

  if (ok) {
    swrIdbActivated = true
    retireLegacyLocalStorageTails()
  }

  return ok
}

function transcriptTailIdbKey(storedSessionId: string, scope?: TranscriptTailScope): string {
  const id = (storedSessionId ?? '').trim()

  if (typeof scope === 'string') {
    return JSON.stringify(['', scope.trim() || 'default', id])
  }

  if (!scope) {
    return id
  }

  return JSON.stringify([String(scope.connectionId ?? '').trim(), String(scope.profile ?? '').trim() || 'default', id])
}

/** Read a principal-scoped transcript tail from IndexedDB. */
export async function readSwrIdbTranscriptTail(
  storedSessionId: string,
  scope?: TranscriptTailScope,
  options?: { macScope?: MacCacheScope | null }
): Promise<ChatMessage[] | null> {
  const id = (storedSessionId ?? '').trim()

  if (!id) {
    return null
  }

  const binding = resolveSwrIdbPrincipalBinding(options?.macScope)

  if (!binding) {
    return null
  }

  const db = await openSwrDatabase(binding)

  if (!db) {
    return null
  }

  const key = transcriptTailIdbKey(id, scope)
  const record = await idbReadRecord<ChatMessage[]>(db, SWR_IDB_TAILS_STORE, key)
  const bindingAfter = resolveSwrIdbPrincipalBinding(options?.macScope, binding.logoutEpoch)

  if (
    !record ||
    !bindingAfter ||
    !bindingsMatch(binding, bindingAfter) ||
    record.v !== 1 ||
    !bindingsMatch(bindingAfter, record) ||
    !Array.isArray(record.value) ||
    record.value.length === 0
  ) {
    return null
  }

  return record.value.map(withUniqueToolCallIdsWithinMessage)
}

/** Write a principal-scoped transcript tail to IndexedDB (bounded LRU). */
export async function writeSwrIdbTranscriptTail(
  storedSessionId: string,
  messages: ChatMessage[],
  scope?: TranscriptTailScope,
  options?: { expectedEpoch?: number; macScope?: MacCacheScope | null }
): Promise<boolean> {
  const id = (storedSessionId ?? '').trim()

  if (!id || !Array.isArray(messages) || messages.length === 0) {
    return false
  }

  const binding = resolveSwrIdbPrincipalBinding(options?.macScope, options?.expectedEpoch)

  if (!binding) {
    return false
  }

  const db = await openSwrDatabase(binding)

  if (!db) {
    return false
  }

  const bindingBeforeWrite = resolveSwrIdbPrincipalBinding(options?.macScope, binding.logoutEpoch)

  if (!bindingBeforeWrite || !bindingsMatch(binding, bindingBeforeWrite)) {
    return false
  }

  const ok = await idbWriteRecord(
    db,
    SWR_IDB_TAILS_STORE,
    {
      v: 1,
      accountIdentity: binding.accountIdentity,
      idbGeneration: binding.idbGeneration,
      key: transcriptTailIdbKey(id, scope),
      loginGeneration: binding.loginGeneration,
      logoutEpoch: binding.logoutEpoch,
      savedAt: Date.now(),
      scopeToken: binding.scopeToken,
      value: messages.slice(-TAIL_MESSAGES_LIMIT)
    },
    MAX_IDB_TAIL_ENTRIES
  )

  if (ok) {
    swrIdbActivated = true
    retireLegacyLocalStorageTails()
  }

  return ok
}

/** Schedule an async IDB tail write after the current paint frame, capturing
 *  the tab's auth epoch synchronously so a logout/switch drops the deferred write. */
export function scheduleSwrIdbTranscriptTailWrite(
  storedSessionId: string,
  messages: ChatMessage[],
  scope?: TranscriptTailScope,
  options?: { macScope?: MacCacheScope | null }
): void {
  if (!isSwrIdbAvailable() || !messages.length) {
    return
  }

  const expectedEpoch = currentAuthCacheEpoch()
  const snapshot = messages.slice(-TAIL_MESSAGES_LIMIT)

  queueMicrotask(() => {
    void writeSwrIdbTranscriptTail(storedSessionId, snapshot, scope, {
      expectedEpoch,
      macScope: options?.macScope
    })
  })
}

/** Persist a settled transcript tail to `localStorage` fallback and schedule
 *  its async principal-scoped IDB write after paint. */
export function persistTranscriptTailWithIdb(
  storedSessionId: string,
  messages: ChatMessage[],
  scope?: TranscriptTailScope
): void {
  if (!swrIdbActivated) {
    saveTranscriptTail(storedSessionId, messages, scope)
  }

  scheduleSwrIdbTranscriptTailWrite(storedSessionId, messages, scope)
}

/** Once IDB activates, retire the legacy 50-chat `localStorage` tails cleanly,
 *  leaving only the `<30 KB` L1 hot-boot shell. */
export function retireLegacyLocalStorageTails(): void {
  if (legacyTailsRetired) {
    return
  }

  const store = safeLocalStorage()

  if (!store) {
    return
  }

  try {
    const doomed: string[] = []

    for (let index = 0; index < store.length; index += 1) {
      const key = store.key(index)

      if (key && LEGACY_TAIL_STORAGE_PREFIXES.some(prefix => key.startsWith(prefix))) {
        doomed.push(key)
      }
    }

    for (const key of doomed) {
      store.removeItem(key)
    }

    legacyTailsRetired = true
  } catch {
    // Best effort.
  }
}

function utf8ByteLength(text: string): number {
  if (typeof TextEncoder !== 'undefined') {
    return new TextEncoder().encode(text).byteLength
  }

  return text.length * 2
}

/**
 * Persist the `<30 KB` L1 hot-boot shell in `localStorage`, strictly bound to
 * the current `scopeToken` + `loginGeneration` + `accountIdentity` + `logoutEpoch`
 * + `idbGeneration`.
 */
export function saveHotBootShell(
  payload: HotBootShellPayload,
  options?: { macScope?: MacCacheScope | null }
): boolean {
  const store = safeLocalStorage()
  const binding = resolveSwrIdbPrincipalBinding(options?.macScope)

  if (!store || !binding) {
    return false
  }

  const rows = payload.sidebarRows ? [...payload.sidebarRows] : undefined
  const buildEnvelope = (trimmedRows: HotBootShellRow[] | undefined): L1HotBootShellEnvelope => ({
    v: 1,
    accountIdentity: binding.accountIdentity,
    idbGeneration: binding.idbGeneration,
    loginGeneration: binding.loginGeneration,
    logoutEpoch: binding.logoutEpoch,
    payload: {
      activeSessionId: payload.activeSessionId ?? null,
      connectionId: payload.connectionId,
      profile: payload.profile,
      savedAt: payload.savedAt,
      ...(trimmedRows ? { sidebarRows: trimmedRows } : {})
    },
    scopeToken: binding.scopeToken
  })

  let serialized = JSON.stringify(buildEnvelope(rows))

  if (utf8ByteLength(serialized) > L1_HOT_BOOT_SHELL_MAX_BYTES && rows) {
    // Trim sidebarRows progressively until strictly within the 30 KB budget.
    let limit = rows.length

    while (limit > 0 && utf8ByteLength(serialized) > L1_HOT_BOOT_SHELL_MAX_BYTES) {
      limit = Math.floor(limit / 2)
      serialized = JSON.stringify(buildEnvelope(rows.slice(0, limit)))
    }
  }

  if (utf8ByteLength(serialized) > L1_HOT_BOOT_SHELL_MAX_BYTES) {
    return false
  }

  try {
    store.setItem(L1_HOT_BOOT_SHELL_KEY, serialized)

    return true
  } catch {
    return false
  }
}

/** Load the `<30 KB` L1 hot-boot shell if and only if its principal binding
 *  matches the active session; purges on mismatch or corruption. */
export function loadHotBootShell(options?: { macScope?: MacCacheScope | null }): HotBootShellPayload | null {
  const store = safeLocalStorage()
  const binding = resolveSwrIdbPrincipalBinding(options?.macScope)

  if (!store || !binding) {
    return null
  }

  let raw: null | string = null

  try {
    raw = store.getItem(L1_HOT_BOOT_SHELL_KEY)
  } catch {
    return null
  }

  if (!raw) {
    return null
  }

  try {
    const parsed = JSON.parse(raw) as Partial<L1HotBootShellEnvelope> | null

    if (
      !parsed ||
      parsed.v !== 1 ||
      !parsed.payload ||
      typeof parsed.scopeToken !== 'string' ||
      typeof parsed.logoutEpoch !== 'number' ||
      typeof parsed.idbGeneration !== 'number'
    ) {
      store.removeItem(L1_HOT_BOOT_SHELL_KEY)

      return null
    }

    if (
      !bindingsMatch(binding, {
        accountIdentity: parsed.accountIdentity ?? null,
        idbGeneration: parsed.idbGeneration,
        loginGeneration: parsed.loginGeneration ?? null,
        logoutEpoch: parsed.logoutEpoch,
        scopeToken: parsed.scopeToken
      })
    ) {
      store.removeItem(L1_HOT_BOOT_SHELL_KEY)

      return null
    }

    return parsed.payload
  } catch {
    try {
      store.removeItem(L1_HOT_BOOT_SHELL_KEY)
    } catch {
      // ignore
    }

    return null
  }
}

export function clearHotBootShell(): void {
  $hotBootShellPainted.set(false)
  const store = safeLocalStorage()

  if (!store) {
    return
  }

  try {
    store.removeItem(L1_HOT_BOOT_SHELL_KEY)
  } catch {
    // Best effort.
  }
}

export function markHotBootShellPainted(painted: boolean): void {
  $hotBootShellPainted.set(painted)
}

/** Test-only: reset module-local bookkeeping without deleting IDB externally. */
export function _resetSwrIdbForTests(): void {
  closeAllOpenSwrIdbHandles()
  knownDbNames.clear()
  swrIdbActivated = false
  legacyTailsRetired = false
  $hotBootShellPainted.set(false)
}

registerAuthBoundCacheWiper({
  id: 'swr-idb',
  wipeMemory: () => {
    $hotBootShellPainted.set(false)
    closeAllOpenSwrIdbHandles()
  },
  wipeStorage: triggerSwrIdbWipe
})

subscribeAuthCacheWipe(() => {
  $hotBootShellPainted.set(false)
  closeAllOpenSwrIdbHandles()
})
