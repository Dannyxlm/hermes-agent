import { normalizeBasePath } from '@hermes/shared'

import { readWebappSession } from '@/lib/browser-launch-session'
import { type BrowserHostGlobals, hasBrowserHostBootstrap } from '@/lib/platform'

export const AUTH_CACHE_LIFECYCLE_STORAGE_KEY = 'hermes.auth-cache-lifecycle.v1'
export const AUTH_CACHE_BROADCAST_CHANNEL = 'hermes.auth-cache-lifecycle.v1'
export const CACHE_SCOPE_COOKIE_BARE_NAME = 'hermes_cache_scope'

const CACHE_SCOPE_COOKIE_HTTPS_NAMES = [
  `__Host-${CACHE_SCOPE_COOKIE_BARE_NAME}`,
  `__Secure-${CACHE_SCOPE_COOKIE_BARE_NAME}`
] as const

const CACHE_SCOPE_COOKIE_ALL_NAMES = [
  `__Host-${CACHE_SCOPE_COOKIE_BARE_NAME}`,
  `__Secure-${CACHE_SCOPE_COOKIE_BARE_NAME}`,
  CACHE_SCOPE_COOKIE_BARE_NAME
] as const

// Defense-in-depth sweep prefixes so wipeAuthBoundCaches() still clears
// persisted auth-bound caches even if a cache module has not registered yet.
const KNOWN_AUTH_BOUND_STORAGE_PREFIXES = [
  'hermes.transcript-tail.v2:',
  'hermes.transcript-tail.v2-index',
  'hermes.transcript-tail.v1',
  'hermes.desktop.sidebar.snapshot.v1.',
  'hermes.swr.l1-shell.v1'
] as const

export type AuthCacheWipeReason =
  | '401-private-session'
  | '401-reauth'
  | 'account-changed'
  | 'cookie-missing'
  | 'cookie-rotated'
  | 'cross-tab-wipe'
  | 'gateway-switch'
  | 'idb-blocked-retire'
  | 'logout'
  | 'reauth'

export interface AuthCacheLifecycleState {
  accountIdentity: null | string
  /** Monotonic IndexedDB generation retired on every wipe/onblocked timeout. */
  idbGeneration: number
  loginGeneration: null | string
  logoutEpoch: number
}

export interface MacCacheScope {
  connectionId: string
  credentialIdentity: string
}

export interface AuthBoundCacheWiper {
  id: string
  wipeMemory?: () => void
  wipeStorage: () => void
}

export interface AuthCacheWipeEvent {
  logoutEpoch: number
  reason: AuthCacheWipeReason
}

export interface WipeAuthBoundCachesOptions {
  /** Keep this tab armed at the new epoch (gateway switch without sign-out). */
  rearmTab?: boolean
  reason?: AuthCacheWipeReason
}

interface BroadcastWipeMessage {
  logoutEpoch: number
  reason: AuthCacheWipeReason
  sourceTabId: string
  type: 'wipe'
}

const TAB_ID = `${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 10)}`

const wipers = new Map<string, AuthBoundCacheWiper>()
const wipeListeners = new Set<(event: AuthCacheWipeEvent) => void>()

let broadcastChannel: BroadcastChannel | null = null
let tabObservedLogoutEpoch = 0
let tabObservedIdbGeneration = 1
let tabInvalidated = false
let wipedLoginGeneration: null | string = null
let initializedEpochFromStorage = false
let activeMacCacheScope: MacCacheScope | null = null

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

function readStoredStateWithPresence(store: Storage | null): {
  hasKey: boolean
  state: AuthCacheLifecycleState
} {
  const empty: AuthCacheLifecycleState = {
    accountIdentity: null,
    idbGeneration: 1,
    loginGeneration: null,
    logoutEpoch: 0
  }

  if (!store) {
    return { hasKey: false, state: empty }
  }

  let raw: null | string = null

  try {
    raw = store.getItem(AUTH_CACHE_LIFECYCLE_STORAGE_KEY)
  } catch {
    return { hasKey: false, state: empty }
  }

  if (raw === null) {
    return { hasKey: false, state: empty }
  }

  try {
    const parsed = JSON.parse(raw) as Partial<AuthCacheLifecycleState> | null

    if (!parsed || typeof parsed !== 'object') {
      return { hasKey: true, state: empty }
    }

    const logoutEpoch =
      typeof parsed.logoutEpoch === 'number' && Number.isFinite(parsed.logoutEpoch) && parsed.logoutEpoch >= 0
        ? Math.floor(parsed.logoutEpoch)
        : 0

    const idbGeneration =
      typeof parsed.idbGeneration === 'number' && Number.isFinite(parsed.idbGeneration) && parsed.idbGeneration >= 1
        ? Math.floor(parsed.idbGeneration)
        : 1

    return {
      hasKey: true,
      state: {
        accountIdentity:
          typeof parsed.accountIdentity === 'string' && parsed.accountIdentity.trim()
            ? parsed.accountIdentity.trim()
            : null,
        idbGeneration,
        loginGeneration:
          typeof parsed.loginGeneration === 'string' && parsed.loginGeneration.trim()
            ? parsed.loginGeneration.trim()
            : null,
        logoutEpoch
      }
    }
  } catch {
    return { hasKey: true, state: empty }
  }
}

function writeStoredState(store: Storage | null, state: AuthCacheLifecycleState): void {
  if (!store) {
    return
  }

  try {
    store.setItem(AUTH_CACHE_LIFECYCLE_STORAGE_KEY, JSON.stringify(state))
  } catch {
    // Best effort: storage may be unavailable or full.
  }
}

function ensureObservedEpochInitialized(store: Storage | null): void {
  if (initializedEpochFromStorage) {
    return
  }

  initializedEpochFromStorage = true
  const { state } = readStoredStateWithPresence(store)
  tabObservedLogoutEpoch = state.logoutEpoch
  tabObservedIdbGeneration = state.idbGeneration
}

/** True when running in a gated browser host requiring `__Host-hermes_cache_scope`. */
export function isGatedBrowserHostMode(): boolean {
  return isGatedBrowserMode()
}

function isGatedBrowserMode(): boolean {
  if (typeof window === 'undefined' || !hasBrowserHostBootstrap()) {
    return false
  }

  const win = window as Window & BrowserHostGlobals

  return win.__HERMES_AUTH_REQUIRED__ === true
}

function isPrivateLaunchBrowserMode(): boolean {
  if (typeof window === 'undefined' || !hasBrowserHostBootstrap()) {
    return false
  }

  const win = window as Window & BrowserHostGlobals

  return win.__HERMES_AUTH_REQUIRED__ !== true && win.__HERMES_UI_SURFACE__ === 'webapp'
}

/** Read the random per-login JS-readable cache-scope cookie. Over HTTPS only
 *  prefixed variants (`__Host-` / `__Secure-`) are trusted so a sibling
 *  subdomain cannot plant a bare cookie. */
export function readCacheScopeCookie(): null | string {
  if (typeof document === 'undefined') {
    return null
  }

  let rawCookie = ''

  try {
    rawCookie = document.cookie || ''
  } catch {
    return null
  }

  if (!rawCookie) {
    return null
  }

  const map = new Map<string, string>()

  for (const segment of rawCookie.split(';')) {
    const eq = segment.indexOf('=')

    if (eq <= 0) {
      continue
    }

    const name = segment.slice(0, eq).trim()
    const value = segment.slice(eq + 1).trim()

    if (name && value && !map.has(name)) {
      map.set(name, value)
    }
  }

  const isHttps = typeof window !== 'undefined' && window.location?.protocol === 'https:'
  const candidates = isHttps ? CACHE_SCOPE_COOKIE_HTTPS_NAMES : CACHE_SCOPE_COOKIE_ALL_NAMES

  for (const name of candidates) {
    const value = map.get(name)

    if (value) {
      return value
    }
  }

  return null
}

/** Normalize the Mac Desktop cache scope `(connectionId, credentialIdentity)`. */
export function normalizeMacCacheScope(
  connectionId?: null | string,
  credentialIdentity?: null | string
): MacCacheScope {
  return {
    connectionId: String(connectionId ?? '').trim() || 'local',
    credentialIdentity: String(credentialIdentity ?? '').trim()
  }
}

/** Stable key for Mac Desktop `(connectionId, credentialIdentity)` cache scoping. */
export function macCacheScopeKey(connectionId?: null | string, credentialIdentity?: null | string): string {
  const scope = normalizeMacCacheScope(connectionId, credentialIdentity)

  return JSON.stringify([scope.connectionId, scope.credentialIdentity])
}

/** Set the active Mac Desktop `(connectionId, credentialIdentity)` scope for IDB SWR.
 *  Pass `null` to clear. Changing scope between two non-null credentials wipes
 *  auth-bound caches and retires the active IDB generation. */
export function setMacCacheScope(scope: MacCacheScope | null): void {
  if (!scope) {
    activeMacCacheScope = null

    return
  }

  const connectionId = String(scope.connectionId ?? '').trim()
  const credentialIdentity = String(scope.credentialIdentity ?? '').trim()

  if (!connectionId || !credentialIdentity) {
    activeMacCacheScope = null

    return
  }

  const next: MacCacheScope = { connectionId, credentialIdentity }

  if (
    activeMacCacheScope &&
    (activeMacCacheScope.connectionId !== next.connectionId ||
      activeMacCacheScope.credentialIdentity !== next.credentialIdentity)
  ) {
    activeMacCacheScope = next
    wipeAuthBoundCaches({ rearmTab: true, reason: 'account-changed' })

    return
  }

  activeMacCacheScope = next
}

/** Read the currently bound Mac Desktop `(connectionId, credentialIdentity)` scope, if any. */
export function readMacCacheScope(): MacCacheScope | null {
  return activeMacCacheScope ? { ...activeMacCacheScope } : null
}

/** Current monotonic IDB generation; bumped on every wipe and `onblocked` retirement. */
export function currentIdbGeneration(): number {
  const store = safeLocalStorage()
  ensureObservedEpochInitialized(store)
  const { state } = readStoredStateWithPresence(store)

  return Math.max(tabObservedIdbGeneration, state.idbGeneration)
}

/** Fail-closed retirement of the current IDB generation (used when `deleteDatabase`
 *  hits `onblocked` so no tab can ever reopen or read the blocked DB). */
export function retireIdbGeneration(): number {
  const store = safeLocalStorage()
  ensureObservedEpochInitialized(store)
  const { state: stored } = readStoredStateWithPresence(store)
  const nextGen = Math.max(stored.idbGeneration, tabObservedIdbGeneration) + 1
  tabObservedIdbGeneration = nextGen
  writeStoredState(store, {
    ...stored,
    idbGeneration: nextGen
  })

  return nextGen
}

function sweepKnownAuthBoundLocalStorage(store: Storage | null): void {
  if (!store) {
    return
  }

  try {
    const doomed: string[] = []

    for (let index = 0; index < store.length; index += 1) {
      const key = store.key(index)

      if (key && KNOWN_AUTH_BOUND_STORAGE_PREFIXES.some(prefix => key.startsWith(prefix))) {
        doomed.push(key)
      }
    }

    for (const key of doomed) {
      store.removeItem(key)
    }
  } catch {
    // Best effort.
  }
}

function hasAnyKnownAuthBoundLocalStorage(store: Storage | null): boolean {
  if (!store) {
    return false
  }

  try {
    for (let index = 0; index < store.length; index += 1) {
      const key = store.key(index)

      if (key && KNOWN_AUTH_BOUND_STORAGE_PREFIXES.some(prefix => key.startsWith(prefix))) {
        return true
      }
    }
  } catch {
    return false
  }

  return false
}

function runRegisteredWipers(options: { memory: boolean; storage: boolean }): void {
  for (const wiper of wipers.values()) {
    if (options.memory) {
      try {
        wiper.wipeMemory?.()
      } catch {
        // Best effort: one wiper failing must not prevent others from running.
      }
    }

    if (options.storage) {
      try {
        wiper.wipeStorage()
      } catch {
        // Best effort.
      }
    }
  }
}

function notifyWipeListeners(event: AuthCacheWipeEvent): void {
  for (const listener of wipeListeners) {
    try {
      listener(event)
    } catch {
      // Best effort.
    }
  }
}

function ensureBroadcastChannel(): BroadcastChannel | null {
  if (broadcastChannel || typeof BroadcastChannel === 'undefined') {
    return broadcastChannel
  }

  try {
    const channel = new BroadcastChannel(AUTH_CACHE_BROADCAST_CHANNEL)

    channel.onmessage = (event: MessageEvent<unknown>) => {
      const data = event.data as Partial<BroadcastWipeMessage> | null

      if (!data || data.type !== 'wipe' || data.sourceTabId === TAB_ID) {
        return
      }

      const incomingEpoch =
        typeof data.logoutEpoch === 'number' && Number.isFinite(data.logoutEpoch) ? Math.floor(data.logoutEpoch) : 0

      if (incomingEpoch > tabObservedLogoutEpoch) {
        tabInvalidated = true
        runRegisteredWipers({ memory: true, storage: false })
        notifyWipeListeners({
          logoutEpoch: incomingEpoch,
          reason: data.reason ?? 'cross-tab-wipe'
        })
      }
    }

    broadcastChannel = channel
  } catch {
    broadcastChannel = null
  }

  return broadcastChannel
}

function broadcastWipe(logoutEpoch: number, reason: AuthCacheWipeReason): void {
  const channel = ensureBroadcastChannel()

  if (!channel) {
    return
  }

  try {
    const message: BroadcastWipeMessage = {
      logoutEpoch,
      reason,
      sourceTabId: TAB_ID,
      type: 'wipe'
    }

    channel.postMessage(message)
  } catch {
    // Best effort.
  }
}

/** Register an auth-bound cache (transcript tails, sidebar snapshots, Wave 3
 *  IDB/hover caches) so `wipeAuthBoundCaches()` and cross-tab wipes clear it. */
export function registerAuthBoundCacheWiper(wiper: AuthBoundCacheWiper): () => void {
  ensureBroadcastChannel()
  wipers.set(wiper.id, wiper)

  return () => {
    if (wipers.get(wiper.id) === wiper) {
      wipers.delete(wiper.id)
    }
  }
}

/** Subscribe to wipe notifications (both local and cross-tab). */
export function subscribeAuthCacheWipe(listener: (event: AuthCacheWipeEvent) => void): () => void {
  ensureBroadcastChannel()
  wipeListeners.add(listener)

  return () => {
    wipeListeners.delete(listener)
  }
}

/** Read the persisted lifecycle state (for diagnostics, Wave 3 IDB binding, and tests). */
export function readAuthCacheLifecycleState(): AuthCacheLifecycleState {
  return readStoredStateWithPresence(safeLocalStorage()).state
}

/** Snapshot the tab's current epoch before scheduling a debounced/async save. */
export function currentAuthCacheEpoch(): number {
  ensureObservedEpochInitialized(safeLocalStorage())

  return tabObservedLogoutEpoch
}

/** True when this tab has been invalidated by logout, 401, or a cross-tab epoch bump. */
export function isAuthCacheTabInvalidated(): boolean {
  return tabInvalidated
}

function ensureGatedBrowserCacheAccess(store: Storage | null, stored: AuthCacheLifecycleState): boolean {
  const cookie = readCacheScopeCookie()

  if (!cookie) {
    if (
      stored.loginGeneration !== null ||
      stored.accountIdentity !== null ||
      hasAnyKnownAuthBoundLocalStorage(store)
    ) {
      const nextEpoch = Math.max(stored.logoutEpoch, tabObservedLogoutEpoch) + 1
      const nextIdbGen = Math.max(stored.idbGeneration, tabObservedIdbGeneration) + 1
      tabObservedIdbGeneration = nextIdbGen
      runRegisteredWipers({ memory: true, storage: true })
      sweepKnownAuthBoundLocalStorage(store)
      writeStoredState(store, {
        accountIdentity: null,
        idbGeneration: nextIdbGen,
        loginGeneration: null,
        logoutEpoch: nextEpoch
      })
      broadcastWipe(nextEpoch, 'cookie-missing')
      notifyWipeListeners({ logoutEpoch: nextEpoch, reason: 'cookie-missing' })
    }

    tabInvalidated = true

    return false
  }

  if (wipedLoginGeneration !== null && cookie === wipedLoginGeneration) {
    return false
  }

  if (tabInvalidated && cookie === stored.loginGeneration) {
    return false
  }

  if (stored.loginGeneration !== cookie) {
    // Closed-tab next-principal boot or first login after upgrade:
    // wipe every cache before admitting the new login generation.
    const nextEpoch = Math.max(stored.logoutEpoch, tabObservedLogoutEpoch) + 1
    const nextIdbGen = Math.max(stored.idbGeneration, tabObservedIdbGeneration) + 1
    runRegisteredWipers({ memory: true, storage: true })
    sweepKnownAuthBoundLocalStorage(store)
    writeStoredState(store, {
      accountIdentity: null,
      idbGeneration: nextIdbGen,
      loginGeneration: cookie,
      logoutEpoch: nextEpoch
    })
    tabObservedLogoutEpoch = nextEpoch
    tabObservedIdbGeneration = nextIdbGen
    tabInvalidated = false
    wipedLoginGeneration = null
    broadcastWipe(nextEpoch, 'cookie-rotated')
    notifyWipeListeners({ logoutEpoch: nextEpoch, reason: 'cookie-rotated' })
  }

  return true
}

function ensurePrivateLaunchCacheAccess(store: Storage | null): boolean {
  if (tabInvalidated) {
    return false
  }

  const win = window as Window & BrowserHostGlobals
  const basePath = normalizeBasePath(win.__HERMES_BASE_PATH__)

  if (!readWebappSession(basePath)) {
    if (hasAnyKnownAuthBoundLocalStorage(store)) {
      runRegisteredWipers({ memory: true, storage: true })
      sweepKnownAuthBoundLocalStorage(store)
    }

    return false
  }

  return true
}

/**
 * Gate checked on EVERY auth-bound cache load AND save.
 *
 * - Blocks 2nd-tab late writes whenever `localStorage`'s `logoutEpoch` has
 *   advanced past this tab's observed epoch.
 * - Fails closed on missing `__Host-hermes_cache_scope` cookie in gated mode
 *   (and sweeps any leftover unattributed caches).
 * - Detects closed-tab next-principal boot (rotated cookie != stored
 *   `loginGeneration`), wiping all previous caches and bumping `logoutEpoch`
 *   before admitting the new login generation.
 */
export function ensureAuthCacheAccess(expectedEpoch?: number): boolean {
  if (typeof window === 'undefined') {
    return true
  }

  ensureBroadcastChannel()
  const store = safeLocalStorage()
  ensureObservedEpochInitialized(store)

  if (expectedEpoch !== undefined && expectedEpoch !== tabObservedLogoutEpoch) {
    return false
  }

  const { hasKey, state: stored } = readStoredStateWithPresence(store)

  if (stored.logoutEpoch > tabObservedLogoutEpoch) {
    tabInvalidated = true
    runRegisteredWipers({ memory: true, storage: false })

    return false
  }

  if (!hasKey && !tabInvalidated && tabObservedLogoutEpoch > 0) {
    // Site data was cleared externally (or test localStorage.clear()).
    tabObservedLogoutEpoch = 0
  }

  if (isGatedBrowserMode()) {
    return ensureGatedBrowserCacheAccess(store, stored)
  }

  if (isPrivateLaunchBrowserMode()) {
    return ensurePrivateLaunchCacheAccess(store)
  }

  return !tabInvalidated
}

/** Eagerly reconcile cookie/epoch state at boot so stale caches are purged
 *  before any component reads from them. */
export function reconcileAuthCacheLifecycleOnBoot(): boolean {
  return ensureAuthCacheAccess()
}

/** Record the authenticated `accountIdentity` (separate from `loginGeneration`).
 *  If a different non-null account was previously stored, wipes all auth-bound
 *  caches and bumps `logoutEpoch` first. */
export function setAuthCacheAccountIdentity(accountIdentity: null | string): void {
  const normalized = typeof accountIdentity === 'string' && accountIdentity.trim() ? accountIdentity.trim() : null
  const store = safeLocalStorage()
  ensureObservedEpochInitialized(store)
  const { state: stored } = readStoredStateWithPresence(store)

  if (stored.accountIdentity && normalized && stored.accountIdentity !== normalized) {
    const nextEpoch = Math.max(stored.logoutEpoch, tabObservedLogoutEpoch) + 1
    const nextIdbGen = Math.max(stored.idbGeneration, tabObservedIdbGeneration) + 1
    runRegisteredWipers({ memory: true, storage: true })
    sweepKnownAuthBoundLocalStorage(store)
    writeStoredState(store, {
      accountIdentity: normalized,
      idbGeneration: nextIdbGen,
      loginGeneration: isGatedBrowserMode() ? readCacheScopeCookie() : stored.loginGeneration,
      logoutEpoch: nextEpoch
    })
    tabObservedLogoutEpoch = nextEpoch
    tabObservedIdbGeneration = nextIdbGen
    tabInvalidated = false
    broadcastWipe(nextEpoch, 'account-changed')
    notifyWipeListeners({ logoutEpoch: nextEpoch, reason: 'account-changed' })

    return
  }

  writeStoredState(store, {
    ...stored,
    accountIdentity: normalized
  })
}

/**
 * Atomically bump `logoutEpoch`, wipe every auth-bound cache (storage + memory),
 * invalidate this tab (unless `rearmTab: true` for an in-session gateway switch),
 * and broadcast the wipe to all sibling tabs.
 */
export function wipeAuthBoundCaches(options?: WipeAuthBoundCachesOptions): number {
  const reason: AuthCacheWipeReason = options?.reason ?? 'logout'
  const rearmTab = options?.rearmTab === true
  const store = safeLocalStorage()
  ensureObservedEpochInitialized(store)
  const { state: stored } = readStoredStateWithPresence(store)
  const nextEpoch = Math.max(stored.logoutEpoch, tabObservedLogoutEpoch) + 1
  const nextIdbGen = Math.max(stored.idbGeneration, tabObservedIdbGeneration) + 1
  const currentCookie = isGatedBrowserMode() ? readCacheScopeCookie() : null

  if (rearmTab) {
    writeStoredState(store, {
      accountIdentity: stored.accountIdentity,
      idbGeneration: nextIdbGen,
      loginGeneration: currentCookie ?? stored.loginGeneration,
      logoutEpoch: nextEpoch
    })
    tabObservedLogoutEpoch = nextEpoch
    tabObservedIdbGeneration = nextIdbGen
    tabInvalidated = false
  } else {
    writeStoredState(store, {
      accountIdentity: null,
      idbGeneration: nextIdbGen,
      loginGeneration: null,
      logoutEpoch: nextEpoch
    })
    tabObservedIdbGeneration = nextIdbGen
    wipedLoginGeneration = currentCookie ?? stored.loginGeneration
    tabInvalidated = true
  }

  runRegisteredWipers({ memory: true, storage: true })
  sweepKnownAuthBoundLocalStorage(store)
  broadcastWipe(nextEpoch, reason)
  notifyWipeListeners({ logoutEpoch: nextEpoch, reason })

  return nextEpoch
}

/** Test-only: reset module state without touching registered wipers. */
export function _resetAuthCacheLifecycleForTests(): void {
  tabObservedLogoutEpoch = 0
  tabObservedIdbGeneration = 1
  tabInvalidated = false
  wipedLoginGeneration = null
  initializedEpochFromStorage = false
  activeMacCacheScope = null

  if (broadcastChannel) {
    try {
      broadcastChannel.close()
    } catch {
      // ignore
    }

    broadcastChannel = null
  }
}
