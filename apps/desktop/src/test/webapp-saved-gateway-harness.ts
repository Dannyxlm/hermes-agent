import { atom } from 'nanostores'
import { expect, vi } from 'vitest'

import type { DesktopRegistryConnection } from '@/global'
import { installBrowserDesktopBridge } from '@/lib/browser-desktop-bridge'
import { $defaultProfileRoute } from '@/store/default-profile'
import { $connection } from '@/store/session'
import { providePortalPresentation } from '@/store/shell-presentation'
import { MINI, registryWith } from '@/test/webapp-saved-gateways'
import { clearWebappSession } from '@/test/webapp-session'

export type RelayWindow = Window & {
  __HERMES_AUTH_REQUIRED__?: boolean
  __HERMES_BASE_PATH__?: string
  __HERMES_UI_SURFACE__?: string
  hermesDesktop?: Window['hermesDesktop']
}

export const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { headers: { 'content-type': 'application/json' }, status })

export interface RecordedRequest {
  background: boolean
  body?: unknown
  method: string
  path: string
  search: string
}

/** Record one request; whether it carries the Webapp's background marker. */
export function recorded(requests: RecordedRequest[], url: URL, init?: RequestInit): boolean {
  const background = new Headers(init?.headers).get('X-Hermes-Background') === '1'
  const body = init?.body ? JSON.parse(String(init.body)) : undefined
  requests.push({ background, body, method: init?.method || 'GET', path: url.pathname, search: url.search })

  return background
}

const relayedBackground = (path: string, background: boolean) =>
  background && path.startsWith('/hermes/api/relay/mini/')

/**
 * The serving gateway at /hermes, whose machine saved Mini; answers by path and records every
 * request. A stalled Mini takes the request and never answers it. `miniServes` is the served set
 * Mini reports (its multiplexer's `gateway_shared_with`); left out, Mini reports none, as an older
 * one does. `miniProfiles` is what Mini has installed. A test changes either array to change Mini,
 * and changes `mini` to point the saved entry elsewhere (`row`) or have it run as another profile.
 */
export function servingGateway({
  mini = { own: 'default', row: MINI },
  miniProfiles = ['default', 'research'],
  miniServes,
  miniStalled = false,
  miniAsleep = false
}: {
  mini?: { own: string; row: DesktopRegistryConnection }
  miniProfiles?: string[]
  miniServes?: string[]
  miniStalled?: boolean
  /** Mini is a sleeping Hermes Cloud machine: the relay refuses background reads of it. */
  miniAsleep?: boolean
} = {}) {
  const requests: RecordedRequest[] = []
  const saved = { rows: [mini.row] }

  const staticRoutes: Record<string, () => Response> = {
    '/hermes/api/profiles': () => json({ profiles: [{ name: 'default' }] }),
    '/hermes/api/relay/mini/api/profiles/active': () => json({ active: mini.own, current: mini.own }),
    '/hermes/api/relay/mini/api/profiles/sessions': () =>
      json({ sessions: [{ id: 'm1', profile: 'research', title: 'On Mini' }], total: 1 }),
    '/hermes/api/relay/mini/api/status': () => json(miniServes ? { gateway_shared_with: miniServes } : {})
  }

  const handleConnections = (path: string, method: string): Response | null => {
    if (path === '/hermes/api/gateway-connections' && method === 'GET') {
      return json(registryWith(saved.rows))
    }
    if (path.startsWith('/hermes/api/gateway-connections') && method === 'POST') {
      return json({ ok: true, registry: registryWith(saved.rows) })
    }
    if (path === '/hermes/api/gateway-connections/mini' && method === 'DELETE') {
      saved.rows = []

      return json({ ok: true, registry: registryWith(saved.rows) })
    }

    return null
  }

  const fetchMock = vi.fn(async (url: URL, init?: RequestInit) => {
    const path = url.pathname
    const method = init?.method || 'GET'
    const background = recorded(requests, url, init)

    if (miniAsleep && relayedBackground(path, background)) {
      return json({ connection_id: 'mini', detail: '"Mini" is asleep', error: 'machine_asleep' }, 409)
    }
    saved.rows = saved.rows.map(row => (row.id === 'mini' ? mini.row : row))

    const connReply = handleConnections(path, method)
    if (connReply) {
      return connReply
    }

    if (path === '/hermes/api/relay/mini/api/profiles') {
      return miniStalled
        ? new Promise<Response>((_resolve, reject) =>
            init?.signal?.addEventListener('abort', () => reject(new DOMException('aborted', 'AbortError')))
          )
        : json({ profiles: miniProfiles.map(name => ({ name })) })
    }

    if (path.endsWith('/api/webapp/socket-ticket')) {
      const socket = url.searchParams.get('socket')
      const where = path.startsWith('/hermes/api/relay/mini/') ? 'mini' : 'hub'

      return json({ ticket: `${where}-${socket}`, ttl_seconds: 30 })
    }

    return staticRoutes[path]?.() ?? json({})
  })

  vi.stubGlobal('fetch', fetchMock)

  return Object.assign(requests, { saved })
}

export function installWebappBridge(win: RelayWindow, { surface = 'webapp' } = {}) {
  win.__HERMES_AUTH_REQUIRED__ = true
  win.__HERMES_BASE_PATH__ = '/hermes'
  win.__HERMES_UI_SURFACE__ = surface

  expect(installBrowserDesktopBridge()).toBe(true)

  return win.hermesDesktop!
}

export function setupWebappBridgeTest(): void {
  providePortalPresentation(atom(false))
}

export function teardownWebappBridgeTest(win: RelayWindow): void {
  delete win.__HERMES_AUTH_REQUIRED__
  delete win.__HERMES_BASE_PATH__
  delete win.__HERMES_UI_SURFACE__
  clearWebappSession()
  Reflect.deleteProperty(win, 'hermesDesktop')
  document.documentElement.removeAttribute('data-hermes-desktop-host')
  window.localStorage.clear()
  window.history.replaceState(null, '', '/#/')
  $connection.set(null)
  $defaultProfileRoute.set(null)
  vi.useRealTimers()
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
}
