// @vitest-environment jsdom
import { act, cleanup, render, screen } from '@testing-library/react'
import { createElement } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { GatewayConnectingOverlay } from '@/components/gateway-connecting-overlay'
import {
  _resetAuthCacheLifecycleForTests,
  AUTH_CACHE_LIFECYCLE_STORAGE_KEY,
  CACHE_SCOPE_COOKIE_BARE_NAME,
  currentIdbGeneration,
  readAuthCacheLifecycleState,
  reconcileAuthCacheLifecycleOnBoot,
  setAuthCacheAccountIdentity,
  setMacCacheScope,
  wipeAuthBoundCaches
} from '@/lib/auth-cache-lifecycle'
import { browserApi, type BrowserBootstrap, BrowserReauthRequiredError } from '@/lib/browser-transport'
import type { ChatMessage } from '@/lib/chat-messages'
import { $desktopBoot } from '@/store/boot'
import { wipeSessionListsForGatewaySwitch } from '@/store/gateway-switch'
import { setGatewayState } from '@/store/session'
import { saveTranscriptTail } from '@/store/transcript-tail-cache'
import { clearWebappSession, seedWebappSession } from '@/test/webapp-session'

import {
  $hotBootShellPainted,
  _resetSwrIdbForTests,
  L1_HOT_BOOT_SHELL_KEY,
  L1_HOT_BOOT_SHELL_MAX_BYTES,
  loadHotBootShell,
  markHotBootShellPainted,
  persistTranscriptTailWithIdb,
  readSwrIdbTranscriptTail,
  readSwrIdbValue,
  saveHotBootShell,
  scheduleSwrIdbTranscriptTailWrite,
  swrIdbDatabaseName,
  wipeSwrIdb,
  writeSwrIdbTranscriptTail,
  writeSwrIdbValue
} from './swr-idb'

type MutableWindow = Window & {
  __HERMES_AUTH_REQUIRED__?: boolean
  __HERMES_BASE_PATH__?: string
  __HERMES_UI_SURFACE__?: string
}

const mutableWindow = () => window as unknown as MutableWindow

const gatedBootstrap: BrowserBootstrap = {
  authRequired: true,
  basePath: '',
  privateSession: false,
  token: ''
}

const privateBootstrap: BrowserBootstrap = {
  authRequired: false,
  basePath: '',
  privateSession: true,
  token: 'launch-token-1'
}

const msg = (id: string, text = 'secret-turn'): ChatMessage =>
  ({ id, parts: [{ text, type: 'text' }], role: 'assistant' }) as never

/** Minimal in-memory IDBFactory supporting `onversionchange` and `onblocked`. */
function createFakeIndexedDb() {
  const databases = new Map<string, Map<string, Map<string, unknown>>>()
  const openHandles = new Map<string, Set<FakeDb>>()
  const stuckHandles = new Map<string, Set<FakeDb>>()
  const versionChangeEvents: string[] = []
  const blockedDeleteEvents: string[] = []

  interface FakeDb {
    close: () => void
    closed: boolean
    name: string
    objectStoreNames: { contains: (name: string) => boolean }
    onclose: (() => void) | null
    onversionchange: ((event: Event) => void) | null
    createObjectStore: (name: string) => { createIndex: () => void }
    transaction: (storeName: string) => {
      objectStore: (name: string) => {
        count: () => { onsuccess: (() => void) | null; result: number }
        get: (key: string) => { onerror: (() => void) | null; onsuccess: (() => void) | null; result: unknown }
        index: () => { openCursor: () => { onsuccess: (() => void) | null; result: null } }
        indexNames: { contains: () => boolean }
        put: (value: { key: string }) => void
      }
      onabort: (() => void) | null
      oncomplete: (() => void) | null
      onerror: (() => void) | null
    }
  }

  function makeDb(name: string): FakeDb {
    let stores = databases.get(name)

    if (!stores) {
      stores = new Map()
      databases.set(name, stores)
    }

    const db: FakeDb = {
      closed: false,
      name,
      onclose: null,
      onversionchange: null,
      objectStoreNames: {
        contains: (storeName: string) => stores!.has(storeName)
      },
      createObjectStore: (storeName: string) => {
        if (!stores!.has(storeName)) {
          stores!.set(storeName, new Map())
        }

        return { createIndex: () => undefined }
      },
      close: () => {
        if (db.closed) {
          return
        }

        db.closed = true
        openHandles.get(name)?.delete(db)
        db.onclose?.()
      },
      transaction: (storeName: string) => {
        const tx = {
          onabort: null as (() => void) | null,
          oncomplete: null as (() => void) | null,
          onerror: null as (() => void) | null,
          objectStore: (target: string) => {
            const store = stores!.get(target) ?? stores!.get(storeName) ?? new Map<string, unknown>()

            return {
              indexNames: { contains: () => false },
              index: () => ({
                openCursor: () => {
                  const req = { onsuccess: null as (() => void) | null, result: null }
                  queueMicrotask(() => req.onsuccess?.())

                  return req
                }
              }),
              count: () => {
                const req = { onsuccess: null as (() => void) | null, result: store.size }
                queueMicrotask(() => req.onsuccess?.())

                return req
              },
              get: (key: string) => {
                const req = {
                  onerror: null as (() => void) | null,
                  onsuccess: null as (() => void) | null,
                  result: store.get(key)
                }
                queueMicrotask(() => req.onsuccess?.())

                return req
              },
              put: (value: { key: string }) => {
                store.set(value.key, value)
                queueMicrotask(() => tx.oncomplete?.())
              }
            }
          }
        }

        return tx
      }
    }

    return db
  }

  const factory = {
    open: (name: string) => {
      const req: Record<string, unknown> = {
        onblocked: null,
        onerror: null,
        onsuccess: null,
        onupgradeneeded: null,
        result: null
      }

      queueMicrotask(() => {
        const isNew = !databases.has(name)
        const db = makeDb(name)
        req.result = db

        if (isNew) {
          ;(req.onupgradeneeded as (() => void) | null)?.()
        }

        let set = openHandles.get(name)

        if (!set) {
          set = new Set()
          openHandles.set(name, set)
        }

        set.add(db)
        ;(req.onsuccess as (() => void) | null)?.()
      })

      return req as unknown as IDBOpenDBRequest
    },
    deleteDatabase: (name: string) => {
      const req: Record<string, unknown> = {
        onblocked: null,
        onerror: null,
        onsuccess: null
      }

      queueMicrotask(() => {
        const handles = [...(openHandles.get(name) ?? [])]

        for (const handle of handles) {
          if (!handle.closed) {
            versionChangeEvents.push(name)
            handle.onversionchange?.(new Event('versionchange'))
          }
        }

        const stillOpen = [...(openHandles.get(name) ?? []), ...(stuckHandles.get(name) ?? [])].filter(h => !h.closed)

        if (stillOpen.length > 0) {
          blockedDeleteEvents.push(name)
          ;(req.onblocked as (() => void) | null)?.()

          return
        }

        databases.delete(name)
        openHandles.delete(name)
        ;(req.onsuccess as (() => void) | null)?.()
      })

      return req as unknown as IDBOpenDBRequest
    }
  } as unknown as IDBFactory

  return {
    blockedDeleteEvents,
    databases,
    factory,
    /** Register a foreign/frozen tab handle that refuses to close on `versionchange`. */
    pinStuckHandle: (dbName: string) => {
      const stuck = makeDb(dbName)
      let set = stuckHandles.get(dbName)

      if (!set) {
        set = new Set()
        stuckHandles.set(dbName, set)
      }

      set.add(stuck)

      return () => {
        stuck.closed = true
        stuckHandles.get(dbName)?.delete(stuck)
      }
    },
    versionChangeEvents
  }
}

function setCookie(name: string, value: string): void {
  document.cookie = `${name}=${value}; Path=/`
}

function clearCookies(): void {
  for (const name of [
    `__Host-${CACHE_SCOPE_COOKIE_BARE_NAME}`,
    `__Secure-${CACHE_SCOPE_COOKIE_BARE_NAME}`,
    CACHE_SCOPE_COOKIE_BARE_NAME
  ]) {
    document.cookie = `${name}=; Max-Age=0; Path=/`
  }
}

function enableGatedBrowserHost(scopeCookieValue?: string): void {
  const win = mutableWindow()
  win.__HERMES_AUTH_REQUIRED__ = true
  win.__HERMES_BASE_PATH__ = ''
  win.__HERMES_UI_SURFACE__ = 'webapp'
  document.documentElement.setAttribute('data-hermes-desktop-host', 'browser')

  if (scopeCookieValue) {
    setCookie(CACHE_SCOPE_COOKIE_BARE_NAME, scopeCookieValue)
  } else {
    clearCookies()
  }
}

let fakeIdb: ReturnType<typeof createFakeIndexedDb>

beforeEach(() => {
  window.localStorage.clear()
  clearCookies()
  clearWebappSession()
  _resetAuthCacheLifecycleForTests()
  _resetSwrIdbForTests()
  fakeIdb = createFakeIndexedDb()
  vi.stubGlobal('indexedDB', fakeIdb.factory)
})

afterEach(() => {
  cleanup()
  const win = mutableWindow()
  delete win.__HERMES_AUTH_REQUIRED__
  delete win.__HERMES_BASE_PATH__
  delete win.__HERMES_UI_SURFACE__
  document.documentElement.removeAttribute('data-hermes-desktop-host')
  window.localStorage.clear()
  clearCookies()
  clearWebappSession()
  _resetAuthCacheLifecycleForTests()
  _resetSwrIdbForTests()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('swr-idb hardened principal-scoped IndexedDB SWR', () => {
  it('paints from IDB ONLY when Web cache-scope cookie matches loginGeneration + accountIdentity + logoutEpoch', async () => {
    enableGatedBrowserHost('gen-alice')
    setAuthCacheAccountIdentity('alice@example.com')

    expect(await writeSwrIdbValue('sidebar:default', { secret: 'alice-only' })).toBe(true)
    expect(await readSwrIdbValue('sidebar:default')).toEqual({ secret: 'alice-only' })

    // Missing cookie -> fail-closed (null).
    clearCookies()
    expect(await readSwrIdbValue('sidebar:default')).toBeNull()
  })

  it('isolates Mac Desktop principals by (connectionId, credentialIdentity) with zero shared bytes', async () => {
    // Missing Mac scope fails closed.
    expect(await writeSwrIdbValue('k1', 'no-scope')).toBe(false)
    expect(await readSwrIdbValue('k1')).toBeNull()

    setMacCacheScope({ connectionId: 'conn-1', credentialIdentity: 'cred-alice' })
    expect(await writeSwrIdbValue('k1', 'alice-mac-secret')).toBe(true)
    expect(await readSwrIdbValue('k1')).toBe('alice-mac-secret')

    // Reading with another credentialIdentity returns null.
    expect(
      await readSwrIdbValue('k1', { macScope: { connectionId: 'conn-1', credentialIdentity: 'cred-bob' } })
    ).toBeNull()

    // Switching Mac scope wipes & retires generation so Bob sees zero bytes.
    setMacCacheScope({ connectionId: 'conn-1', credentialIdentity: 'cred-bob' })
    expect(await readSwrIdbValue('k1')).toBeNull()
  })

  it('proves two-principal zero shared bytes across logout and closed-tab boot', async () => {
    enableGatedBrowserHost('gen-alice')
    setAuthCacheAccountIdentity('alice@example.com')

    expect(await writeSwrIdbTranscriptTail('shared-session', [msg('m1', 'alice-secret')], { profile: 'default' })).toBe(
      true
    )
    expect(await readSwrIdbTranscriptTail('shared-session', { profile: 'default' })).toHaveLength(1)

    // 1. Explicit logout wipes IDB and bumps generation.
    const genBeforeLogout = currentIdbGeneration()
    wipeAuthBoundCaches({ reason: 'logout' })
    await wipeSwrIdb()
    expect(currentIdbGeneration()).toBeGreaterThan(genBeforeLogout)
    expect(await readSwrIdbTranscriptTail('shared-session', { profile: 'default' })).toBeNull()

    // 2. Closed-tab boot: Alice caches, tab closes, Principal B signs in with rotated cookie.
    _resetAuthCacheLifecycleForTests()
    _resetSwrIdbForTests()
    enableGatedBrowserHost('gen-alice-2')
    expect(await writeSwrIdbTranscriptTail('shared-session', [msg('m2', 'alice-secret-2')], { profile: 'default' })).toBe(
      true
    )

    _resetAuthCacheLifecycleForTests()
    _resetSwrIdbForTests()
    enableGatedBrowserHost('gen-bob')
    expect(reconcileAuthCacheLifecycleOnBoot()).toBe(true)
    expect(await readSwrIdbTranscriptTail('shared-session', { profile: 'default' })).toBeNull()
  })

  it('wipes IDB across BOTH 401 branches (private-launch & gated session_expired)', async () => {
    // Branch 1: gated session_expired 401
    enableGatedBrowserHost('gen-alice')
    expect(await writeSwrIdbValue('k-gated', 'secret-gated')).toBe(true)

    const reauthListener = vi.fn((event: Event) => event.preventDefault())
    window.addEventListener('hermes:browser-reauth-required', reauthListener)
    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(JSON.stringify({ detail: 'Unauthorized', error: 'session_expired', login_url: '/login' }), {
          status: 401
        })
      )
    )

    try {
      const err = await browserApi(gatedBootstrap, { path: '/api/status' }).catch(e => e)
      expect(err).toBeInstanceOf(BrowserReauthRequiredError)
    } finally {
      window.removeEventListener('hermes:browser-reauth-required', reauthListener)
    }

    expect(await readSwrIdbValue('k-gated')).toBeNull()

    // Branch 2: private-launch 401
    _resetAuthCacheLifecycleForTests()
    _resetSwrIdbForTests()
    const win = mutableWindow()
    win.__HERMES_AUTH_REQUIRED__ = false
    win.__HERMES_UI_SURFACE__ = 'webapp'
    seedWebappSession('launch-token-1')
    setMacCacheScope({ connectionId: 'local', credentialIdentity: 'launch-token-1' })

    expect(await writeSwrIdbValue('k-priv', 'secret-priv')).toBe(true)
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('Unauthorized', { status: 401 })))

    await browserApi(privateBootstrap, { path: '/api/status' }).catch(() => undefined)
    expect(await readSwrIdbValue('k-priv')).toBeNull()
  })

  it('blocks frozen-tab late IDB writes after logoutEpoch advances in localStorage', async () => {
    enableGatedBrowserHost('gen-alice')
    expect(await writeSwrIdbValue('k-init', 'ok')).toBe(true)
    const before = readAuthCacheLifecycleState()

    // Simulate Tab 1 bumping logoutEpoch while Tab 2 was frozen.
    window.localStorage.setItem(
      AUTH_CACHE_LIFECYCLE_STORAGE_KEY,
      JSON.stringify({
        accountIdentity: null,
        idbGeneration: before.idbGeneration + 1,
        loginGeneration: null,
        logoutEpoch: before.logoutEpoch + 1
      })
    )

    expect(await writeSwrIdbValue('k-late', 'frozen-leak')).toBe(false)
    expect(await writeSwrIdbTranscriptTail('s-late', [msg('m-late')], { profile: 'default' })).toBe(false)

    // Scheduled async tail write also drops silently.
    scheduleSwrIdbTranscriptTailWrite('s-sched', [msg('m-sched')], { profile: 'default' })
    await Promise.resolve()
    await Promise.resolve()
    expect(await readSwrIdbTranscriptTail('s-sched', { profile: 'default' })).toBeNull()
  })

  it('closes open handles on onversionchange and fails closed via bounded timeout + generation retirement on onblocked', async () => {
    enableGatedBrowserHost('gen-alice')
    expect(await writeSwrIdbValue('k-ver', 'v1')).toBe(true)
    const activeGen = currentIdbGeneration()
    const activeDbName = swrIdbDatabaseName(activeGen)

    // 1. Trigger external deleteDatabase while handle is open -> onversionchange closes it cleanly.
    const deleteReq = fakeIdb.factory.deleteDatabase(activeDbName)
    await new Promise<void>(resolve => {
      deleteReq.onsuccess = () => resolve()
    })
    expect(fakeIdb.versionChangeEvents).toContain(activeDbName)

    // 2. Re-populate and pin a stuck foreign handle that refuses to close -> onblocked!
    expect(await writeSwrIdbValue('k-blocked', 'alice-blocked-secret')).toBe(true)
    const stuckDbName = swrIdbDatabaseName(currentIdbGeneration())
    const unpin = fakeIdb.pinStuckHandle(stuckDbName)

    try {
      const genBeforeBlocked = currentIdbGeneration()
      const results = await wipeSwrIdb({ blockedTimeoutMs: 20 })

      expect(fakeIdb.blockedDeleteEvents).toContain(stuckDbName)
      expect(results.some(r => r.dbName === stuckDbName && r.status === 'blocked-retired')).toBe(true)
      // Fail-closed generation retirement: active generation advanced past the blocked DB!
      expect(currentIdbGeneration()).toBeGreaterThan(genBeforeBlocked)

      // Even though the blocked DB still exists in the browser engine, neither tab can read from it!
      expect(await readSwrIdbValue('k-blocked')).toBeNull()
    } finally {
      unpin()
    }
  })

  it('retires legacy localStorage tails when IDB activates and keeps <30 KB L1 hot-boot shell non-blocking', async () => {
    enableGatedBrowserHost('gen-alice')
    saveTranscriptTail('legacy-sess', [msg('m-legacy', 'legacy-body')], { profile: 'default' })
    expect(window.localStorage.getItem('hermes.transcript-tail.v2-index')).not.toBeNull()

    // Save an oversized hot-boot shell -> trims strictly under 30 KB.
    const bigRows = Array.from({ length: 400 }, (_, i) => ({
      id: `sess-${i}`,
      last_active: 1000 + i,
      profile: 'default',
      started_at: 1000 + i,
      title: `Session title ${i} ${'x'.repeat(120)}`
    }))
    expect(saveHotBootShell({ activeSessionId: 'sess-0', savedAt: Date.now(), sidebarRows: bigRows })).toBe(true)
    const rawShell = window.localStorage.getItem(L1_HOT_BOOT_SHELL_KEY) ?? ''
    expect(new TextEncoder().encode(rawShell).byteLength).toBeLessThanOrEqual(L1_HOT_BOOT_SHELL_MAX_BYTES)
    expect(loadHotBootShell()?.activeSessionId).toBe('sess-0')

    // Activating IDB retires legacy localStorage tails while preserving the <30 KB L1 shell.
    expect(await writeSwrIdbTranscriptTail('idb-sess', [msg('m-idb', 'idb-body')], { profile: 'default' })).toBe(true)
    expect(window.localStorage.getItem('hermes.transcript-tail.v2-index')).toBeNull()
    expect(window.localStorage.getItem(L1_HOT_BOOT_SHELL_KEY)).not.toBeNull()

    // Subsequent chat switches via persistTranscriptTailWithIdb must NOT rewrite legacy localStorage tails.
    persistTranscriptTailWithIdb('idb-sess-2', [msg('m-idb-2', 'idb-body-2')], { profile: 'default' })
    await Promise.resolve()
    await Promise.resolve()
    expect(window.localStorage.getItem('hermes.transcript-tail.v2-index')).toBeNull()
    expect(await readSwrIdbTranscriptTail('idb-sess-2', { profile: 'default' })).toHaveLength(1)

    // Non-blocking GatewayConnectingOverlay when cached shell is painted.
    $desktopBoot.set({
      error: null,
      fakeMode: false,
      message: 'booting',
      phase: 'renderer.boot',
      progress: 10,
      running: true,
      timestamp: Date.now(),
      visible: true
    })
    setGatewayState('connecting')
    markHotBootShellPainted(true)

    await act(async () => {
      render(createElement(GatewayConnectingOverlay))
    })
    expect(screen.queryByText('Loading the web app...')).toBeNull()
    expect(screen.queryByText('Loading the desktop app...')).toBeNull()

    // Gateway switch wipes L1 shell & resets painted flag.
    wipeSessionListsForGatewaySwitch()
    expect($hotBootShellPainted.get()).toBe(false)
    expect(window.localStorage.getItem(L1_HOT_BOOT_SHELL_KEY)).toBeNull()
  })
})
