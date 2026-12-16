// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ClientSessionState } from '@/app/types'
import { createBrowserConnectionBridge } from '@/lib/browser-connection'
import {
  browserApi,
  BrowserApiError,
  type BrowserBootstrap,
  BrowserReauthRequiredError
} from '@/lib/browser-transport'
import type { ChatMessage } from '@/lib/chat-messages'
import { wipeSessionListsForGatewaySwitch } from '@/store/gateway-switch'
import { flushSettledTranscriptTail } from '@/store/session-transcript-tail-flush'
import {
  _resetSidebarSnapshotForTests,
  readSidebarSnapshot,
  saveSidebarSnapshot,
  sidebarSnapshotScopeKey
} from '@/store/sidebar-snapshot'
import { loadTranscriptTail, saveTranscriptTail } from '@/store/transcript-tail-cache'
import { clearWebappSession, seedWebappSession } from '@/test/webapp-session'
import type { SessionInfo } from '@/types/hermes'

import {
  _resetAuthCacheLifecycleForTests,
  AUTH_CACHE_LIFECYCLE_STORAGE_KEY,
  CACHE_SCOPE_COOKIE_BARE_NAME,
  macCacheScopeKey,
  readAuthCacheLifecycleState,
  reconcileAuthCacheLifecycleOnBoot,
  registerAuthBoundCacheWiper,
  setAuthCacheAccountIdentity,
  wipeAuthBoundCaches
} from './auth-cache-lifecycle'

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

const row = (id: string, title = 'Private chat'): SessionInfo =>
  ({
    id,
    input_tokens: 0,
    is_active: false,
    last_active: 1000,
    message_count: 2,
    output_tokens: 0,
    preview: null,
    profile: 'default',
    started_at: 1000,
    title,
    tool_call_count: 0
  }) as SessionInfo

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

const SCOPE_KEY = sidebarSnapshotScopeKey('local', 'default')

beforeEach(() => {
  window.localStorage.clear()
  clearCookies()
  clearWebappSession()
  _resetAuthCacheLifecycleForTests()
  _resetSidebarSnapshotForTests()
})

afterEach(() => {
  const win = mutableWindow()
  delete win.__HERMES_AUTH_REQUIRED__
  delete win.__HERMES_BASE_PATH__
  delete win.__HERMES_UI_SURFACE__
  document.documentElement.removeAttribute('data-hermes-desktop-host')
  window.localStorage.clear()
  clearCookies()
  clearWebappSession()
  _resetAuthCacheLifecycleForTests()
  _resetSidebarSnapshotForTests()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('auth-cache-lifecycle P0 isolation', () => {
  it('(a) explicit sign-out wipes tails, sidebar snapshots, and registered U11B wipers before redirect', async () => {
    enableGatedBrowserHost('login-gen-alice')
    const idbWipe = vi.fn()
    const hoverWipe = vi.fn()
    const unregisterIdb = registerAuthBoundCacheWiper({ id: 'test-idb', wipeStorage: idbWipe })
    const unregisterHover = registerAuthBoundCacheWiper({ id: 'test-hover', wipeStorage: hoverWipe })

    try {
      saveTranscriptTail('sess-alice', [msg('m1', 'alice-secret')], { profile: 'default' })
      saveSidebarSnapshot(SCOPE_KEY, [row('sess-alice', 'Alice Private')])
      expect(loadTranscriptTail('sess-alice', { profile: 'default' })).toHaveLength(1)
      expect(readSidebarSnapshot(SCOPE_KEY)).toHaveLength(1)

      let tailAtRedirectDispatch: ChatMessage[] | null = [msg('sentinel')]
      let sidebarAtRedirectDispatch: SessionInfo[] | null = [row('sentinel')]
      const reauthListener = vi.fn((event: Event) => {
        event.preventDefault()
        tailAtRedirectDispatch = loadTranscriptTail('sess-alice', { profile: 'default' })
        sidebarAtRedirectDispatch = readSidebarSnapshot(SCOPE_KEY)
      })
      window.addEventListener('hermes:browser-reauth-required', reauthListener)

      vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('', { status: 200 })))

      try {
        const bridge = createBrowserConnectionBridge({
          api: vi.fn(),
          bootstrap: gatedBootstrap
        })
        await bridge.oauthLogoutConnectionConfig(window.location.origin)
      } finally {
        window.removeEventListener('hermes:browser-reauth-required', reauthListener)
      }

      expect(reauthListener).toHaveBeenCalledTimes(1)
      expect(tailAtRedirectDispatch).toBeNull()
      expect(sidebarAtRedirectDispatch).toBeNull()
      expect(idbWipe).toHaveBeenCalled()
      expect(hoverWipe).toHaveBeenCalled()

      // Late writes in the signed-out tab are blocked even if the cookie header hasn't cleared yet.
      saveTranscriptTail('sess-late', [msg('m-late')], { profile: 'default' })
      saveSidebarSnapshot(SCOPE_KEY, [row('sess-late')])
      expect(loadTranscriptTail('sess-late', { profile: 'default' })).toBeNull()
      expect(readSidebarSnapshot(SCOPE_KEY)).toBeNull()
    } finally {
      unregisterIdb()
      unregisterHover()
    }
  })

  it('(b1) closed-tab boot with missing cache-scope cookie fails closed and purges prior principal caches', () => {
    enableGatedBrowserHost('login-gen-alice')
    saveTranscriptTail('sess-alice', [msg('m1', 'alice-secret')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-alice', 'Alice Private')])
    expect(loadTranscriptTail('sess-alice', { profile: 'default' })).toHaveLength(1)

    // Simulate closing the tab and reopening without the cache-scope cookie.
    _resetAuthCacheLifecycleForTests()
    _resetSidebarSnapshotForTests()
    clearCookies()

    expect(reconcileAuthCacheLifecycleOnBoot()).toBe(false)
    expect(loadTranscriptTail('sess-alice', { profile: 'default' })).toBeNull()
    expect(readSidebarSnapshot(SCOPE_KEY)).toBeNull()

    // Writes while unauthenticated are dropped.
    saveTranscriptTail('sess-unauth', [msg('m2')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-unauth')])
    expect(window.localStorage.getItem('hermes.transcript-tail.v2-index')).toBeNull()
    expect(window.localStorage.getItem(SCOPE_KEY)).toBeNull()
  })

  it('(b2) closed-tab next-principal boot with rotated cookie wipes Principal A before admitting Principal B', () => {
    enableGatedBrowserHost('login-gen-alice')
    saveTranscriptTail('sess-shared-id', [msg('m-alice', 'alice-secret')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-shared-id', 'Alice Private')])
    const epochAfterAlice = readAuthCacheLifecycleState().logoutEpoch

    // Simulate closing tab, Principal B signing in (new random cookie), and opening a fresh tab.
    _resetAuthCacheLifecycleForTests()
    _resetSidebarSnapshotForTests()
    setCookie(CACHE_SCOPE_COOKIE_BARE_NAME, 'login-gen-bob')

    expect(loadTranscriptTail('sess-shared-id', { profile: 'default' })).toBeNull()
    expect(readSidebarSnapshot(SCOPE_KEY)).toBeNull()
    expect(readAuthCacheLifecycleState().loginGeneration).toBe('login-gen-bob')
    expect(readAuthCacheLifecycleState().logoutEpoch).toBeGreaterThan(epochAfterAlice)

    // Principal B can now cache cleanly under its own loginGeneration.
    saveTranscriptTail('sess-shared-id', [msg('m-bob', 'bob-data')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-shared-id', 'Bob Chat')])
    expect(loadTranscriptTail('sess-shared-id', { profile: 'default' })?.[0].id).toBe('m-bob')
    expect(readSidebarSnapshot(SCOPE_KEY)?.[0].title).toBe('Bob Chat')
  })

  it('(c) concurrent 2nd-tab late saveTranscriptTail, flushSettledTranscriptTail, and saveSidebarSnapshot are blocked after epoch bump', () => {
    enableGatedBrowserHost('login-gen-alice')
    saveTranscriptTail('sess-1', [msg('m1')], { profile: 'default' })
    const initialState = readAuthCacheLifecycleState()

    // Simulate Tab 1 bumping logoutEpoch in localStorage and wiping caches while Tab 2 was frozen.
    window.localStorage.clear()
    window.localStorage.setItem(
      AUTH_CACHE_LIFECYCLE_STORAGE_KEY,
      JSON.stringify({
        accountIdentity: null,
        loginGeneration: null,
        logoutEpoch: initialState.logoutEpoch + 1
      })
    )

    // Tab 2 wakes up and attempts late writes across all three cache writers.
    saveTranscriptTail('sess-late', [msg('m-late')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-late')])
    flushSettledTranscriptTail(
      {
        awaitingResponse: false,
        busy: false,
        messages: [msg('m-flush')],
        storedSessionId: 'sess-flush'
      } as ClientSessionState,
      'default',
      false
    )

    expect(window.localStorage.getItem('hermes.transcript-tail.v2-index')).toBeNull()
    expect(window.localStorage.getItem(SCOPE_KEY)).toBeNull()
    expect(loadTranscriptTail('sess-late', { profile: 'default' })).toBeNull()
    expect(loadTranscriptTail('sess-flush', { profile: 'default' })).toBeNull()
  })

  it('(d1) enforceResponseAuth 401 branch 1 (private-launch loopback session) wipes caches before throwing', async () => {
    const win = mutableWindow()
    win.__HERMES_AUTH_REQUIRED__ = false
    win.__HERMES_BASE_PATH__ = ''
    win.__HERMES_UI_SURFACE__ = 'webapp'
    document.documentElement.setAttribute('data-hermes-desktop-host', 'browser')
    seedWebappSession('launch-token-1')

    saveTranscriptTail('sess-priv', [msg('m1')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-priv')])
    expect(loadTranscriptTail('sess-priv', { profile: 'default' })).toHaveLength(1)

    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(new Response('Unauthorized', { status: 401 })))

    const error = await browserApi(privateBootstrap, { path: '/api/status' }).catch(err => err)
    expect(error).toBeInstanceOf(Error)
    expect(loadTranscriptTail('sess-priv', { profile: 'default' })).toBeNull()
    expect(readSidebarSnapshot(SCOPE_KEY)).toBeNull()
    expect(readAuthCacheLifecycleState().logoutEpoch).toBeGreaterThanOrEqual(1)
  })

  it('(d2) enforceResponseAuth 401 branch 2 (gated session_expired / unauthenticated) wipes caches before redirect dispatch', async () => {
    enableGatedBrowserHost('login-gen-alice')
    saveTranscriptTail('sess-gated', [msg('m1')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-gated')])
    const epochBefore = readAuthCacheLifecycleState().logoutEpoch

    let tailDuringEvent: ChatMessage[] | null = [msg('sentinel')]
    const reauthListener = vi.fn((event: Event) => {
      event.preventDefault()
      tailDuringEvent = loadTranscriptTail('sess-gated', { profile: 'default' })
    })
    window.addEventListener('hermes:browser-reauth-required', reauthListener)

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(
        new Response(
          JSON.stringify({ detail: 'Unauthorized', error: 'session_expired', login_url: '/login' }),
          { status: 401 }
        )
      )
    )

    try {
      const error = await browserApi(gatedBootstrap, { path: '/api/status' }).catch(err => err)
      expect(error).toBeInstanceOf(BrowserReauthRequiredError)
    } finally {
      window.removeEventListener('hermes:browser-reauth-required', reauthListener)
    }

    expect(reauthListener).toHaveBeenCalledTimes(1)
    expect(tailDuringEvent).toBeNull()
    expect(readSidebarSnapshot(SCOPE_KEY)).toBeNull()
    expect(readAuthCacheLifecycleState().logoutEpoch).toBeGreaterThan(epochBefore)
  })

  it('(e) 403 permission error does NOT trigger logout wipe or invalidate caches', async () => {
    enableGatedBrowserHost('login-gen-alice')
    saveTranscriptTail('sess-keep', [msg('m1')], { profile: 'default' })
    saveSidebarSnapshot(SCOPE_KEY, [row('sess-keep', 'Keep Me')])
    const epochBefore = readAuthCacheLifecycleState().logoutEpoch

    vi.stubGlobal(
      'fetch',
      vi.fn().mockResolvedValue(new Response(JSON.stringify({ detail: 'Forbidden' }), { status: 403 }))
    )

    const error = await browserApi(gatedBootstrap, { path: '/api/admin/action' }).catch(err => err)
    expect(error).toBeInstanceOf(BrowserApiError)
    expect((error as BrowserApiError).status).toBe(403)

    expect(readAuthCacheLifecycleState().logoutEpoch).toBe(epochBefore)
    expect(loadTranscriptTail('sess-keep', { profile: 'default' })).toHaveLength(1)
    expect(readSidebarSnapshot(SCOPE_KEY)).toHaveLength(1)
  })

  it('tracks separate accountIdentity, Mac (connectionId, credentialIdentity) scope, and re-arms on gateway switch', () => {
    expect(macCacheScopeKey('conn-a', 'cred-1')).not.toBe(macCacheScopeKey('conn-a', 'cred-2'))
    expect(macCacheScopeKey('conn-a', 'cred-1')).not.toBe(macCacheScopeKey('conn-b', 'cred-1'))

    saveTranscriptTail('sess-a', [msg('m1')], { profile: 'default' })
    setAuthCacheAccountIdentity('alice@example.com')
    expect(readAuthCacheLifecycleState().accountIdentity).toBe('alice@example.com')
    expect(loadTranscriptTail('sess-a', { profile: 'default' })).toHaveLength(1)

    // Switching accountIdentity wipes caches and bumps logoutEpoch.
    setAuthCacheAccountIdentity('bob@example.com')
    expect(readAuthCacheLifecycleState().accountIdentity).toBe('bob@example.com')
    expect(loadTranscriptTail('sess-a', { profile: 'default' })).toBeNull()

    // Gateway switch wipes caches, bumps logoutEpoch, and keeps the tab armed for the incoming gateway.
    saveTranscriptTail('sess-old-gw', [msg('old')], { profile: 'default' })
    const epochBeforeSwitch = readAuthCacheLifecycleState().logoutEpoch
    wipeSessionListsForGatewaySwitch()
    expect(loadTranscriptTail('sess-old-gw', { profile: 'default' })).toBeNull()
    expect(readAuthCacheLifecycleState().logoutEpoch).toBeGreaterThan(epochBeforeSwitch)

    saveTranscriptTail('sess-new-gw', [msg('new')], { profile: 'default' })
    expect(loadTranscriptTail('sess-new-gw', { profile: 'default' })?.[0].id).toBe('new')

    // Explicit wipe invalidates the tab.
    wipeAuthBoundCaches({ reason: 'logout' })
    expect(loadTranscriptTail('sess-new-gw', { profile: 'default' })).toBeNull()
  })
})
