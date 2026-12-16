import http from 'node:http'
import type { AddressInfo } from 'node:net'
import zlib from 'node:zlib'

import { afterEach, describe, expect, it, vi } from 'vitest'

import { ipcOk } from '../../../shared/src/cloud-signin-ipc'
import {
  BoundedEtagCache,
  createBackendJsonFetcher,
  createNodeJsonTransport,
  credentialIdentityForRequest,
  decodeResponseBody,
  isRawJsonIpcPayload,
  RAW_JSON_IPC_MARKER,
  RAW_JSON_IPC_THRESHOLD_BYTES,
  shouldPassthroughRawJson,
  unwrapRawJsonIpc
} from '../backend-json-fetch'

type Handler = (req: http.IncomingMessage, res: http.ServerResponse) => void

async function startTestServer(handler: Handler): Promise<{ close: () => Promise<void>; url: string }> {
  const server = http.createServer(handler)

  await new Promise<void>(resolve => {
    server.listen(0, '127.0.0.1', () => resolve())
  })

  const { port } = server.address() as AddressInfo

  return {
    close: () =>
      new Promise<void>(resolve => {
        server.close(() => resolve())
      }),
    url: `http://127.0.0.1:${port}`
  }
}

function makeTransport(opts: { maxDecodedBytes?: number } = {}) {
  return createNodeJsonTransport({
    defaultTimeoutMs: 5_000,
    maxDecodedBytes: opts.maxDecodedBytes,
    multipartBody: (upload: any) => ({
      body: Buffer.from(`upload:${upload.filename}`),
      contentType: 'multipart/form-data; boundary=test'
    }),
    nativeGatewayHttpHeaders: async (descriptor, _url, _home, method) => ({
      'X-Native-Grant': `${descriptor.profile ?? 'default'}:${method}`
    }),
    resolveTimeoutMs: (requested, fallback) => requested ?? fallback
  })
}

describe('U10A Node compression (br, gzip, identity) + decoded-body size bounds', () => {
  const servers: Array<() => Promise<void>> = []

  afterEach(async () => {
    while (servers.length > 0) {
      await servers.pop()?.()
    }
  })

  it('sends Accept-Encoding: br, gzip and decompresses br, gzip, and identity responses', async () => {
    const seenAcceptEncodings: string[] = []

    const srv = await startTestServer((req, res) => {
      seenAcceptEncodings.push(String(req.headers['accept-encoding'] || ''))
      const payload = JSON.stringify({ encoding: req.url, ok: true, items: [1, 2, 3] })

      if (req.url === '/br') {
        const compressed = zlib.brotliCompressSync(Buffer.from(payload))
        res.writeHead(200, {
          'Content-Encoding': 'br',
          'Content-Length': String(compressed.length),
          'Content-Type': 'application/json'
        })
        res.end(compressed)

        return
      }

      if (req.url === '/gzip') {
        const compressed = zlib.gzipSync(Buffer.from(payload))
        res.writeHead(200, {
          'Content-Encoding': 'gzip',
          'Content-Length': String(compressed.length),
          'Content-Type': 'application/json'
        })
        res.end(compressed)

        return
      }

      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end(payload)
    })
    servers.push(srv.close)

    const { fetchJson, fetchPublicJson } = makeTransport()

    const brRes = await fetchJson(`${srv.url}/br`, 'tok-1', { connectionId: 'local' })
    const gzipRes = await fetchJson(`${srv.url}/gzip`, 'tok-1', { connectionId: 'local' })
    const idRes = await fetchPublicJson(`${srv.url}/identity`)

    expect(brRes).toEqual({ encoding: '/br', ok: true, items: [1, 2, 3] })
    expect(gzipRes).toEqual({ encoding: '/gzip', ok: true, items: [1, 2, 3] })
    expect(idRes).toEqual({ encoding: '/identity', ok: true, items: [1, 2, 3] })
    expect(seenAcceptEncodings).toEqual(['br, gzip', 'br, gzip', 'br, gzip'])
  })

  it('enforces decoded-body size bound on compressed payloads (zip/brotli bomb protection)', async () => {
    const bigJson = JSON.stringify({ pad: 'a'.repeat(64 * 1024) })
    const brBomb = zlib.brotliCompressSync(Buffer.from(bigJson))
    const gzipBomb = zlib.gzipSync(Buffer.from(bigJson))

    // Compressed wire size is tiny (<200 bytes), decoded size is >64 KB.
    expect(brBomb.length).toBeLessThan(512)
    expect(gzipBomb.length).toBeLessThan(512)

    await expect(decodeResponseBody(brBomb, 'br', 4096, 5_000)).rejects.toThrow(/exceeds limit/i)
    await expect(decodeResponseBody(gzipBomb, 'gzip', 4096, 5_000)).rejects.toThrow(/exceeds limit/i)
    await expect(decodeResponseBody(Buffer.from(bigJson), 'identity', 4096, 5_000)).rejects.toThrow(/exceeds limit/i)
  })

  it('decompresses compressed 4xx/5xx error responses and preserves Retry-After', async () => {
    const srv = await startTestServer((_req, res) => {
      const body = zlib.gzipSync(Buffer.from(JSON.stringify({ detail: 'rate limited' })))
      res.writeHead(429, {
        'Content-Encoding': 'gzip',
        'Content-Type': 'application/json',
        'Retry-After': '12'
      })
      res.end(body)
    })
    servers.push(srv.close)

    const { fetchJson } = makeTransport()

    await expect(fetchJson(`${srv.url}/api/sessions`, 'tok-1')).rejects.toMatchObject({
      message: expect.stringContaining('rate limited'),
      retryAfter: '12',
      statusCode: 429
    })
  })
})

describe('U10A 304 Not Modified handling + bounded 64-entry ETag cache', () => {
  const servers: Array<() => Promise<void>> = []

  afterEach(async () => {
    while (servers.length > 0) {
      await servers.pop()?.()
    }
  })

  it('handles 304 BEFORE 3xx redirect rejection for same principal, while still rejecting 302 redirects', async () => {
    let requestCount = 0
    const receivedIfNoneMatch: Array<string | undefined> = []

    const srv = await startTestServer((req, res) => {
      if (req.url === '/redirect') {
        res.writeHead(302, { Location: 'https://auth.example.com/login' })
        res.end()

        return
      }

      requestCount += 1
      receivedIfNoneMatch.push(req.headers['if-none-match'] as string | undefined)

      if (req.headers['if-none-match'] === '"etag-v1"') {
        res.writeHead(304, { ETag: '"etag-v1"' })
        res.end()

        return
      }

      const compressed = zlib.brotliCompressSync(Buffer.from(JSON.stringify({ version: 1, items: ['a', 'b'] })))
      res.writeHead(200, {
        'Content-Encoding': 'br',
        'Content-Type': 'application/json',
        ETag: '"etag-v1"'
      })
      res.end(compressed)
    })
    servers.push(srv.close)

    const { fetchJson } = makeTransport()

    const first = await fetchJson(`${srv.url}/api/sessions`, 'tok-alice', { connectionId: 'conn-1' })
    const second = await fetchJson(`${srv.url}/api/sessions`, 'tok-alice', { connectionId: 'conn-1' })

    expect(first).toEqual({ version: 1, items: ['a', 'b'] })
    expect(second).toEqual({ version: 1, items: ['a', 'b'] })
    expect(requestCount).toBe(2)
    expect(receivedIfNoneMatch).toEqual([undefined, '"etag-v1"'])

    // Real 3xx redirect must still fail with redirect diagnostic.
    await expect(fetchJson(`${srv.url}/redirect`, 'tok-alice', { connectionId: 'conn-1' })).rejects.toThrow(
      /redirected \(status 302\)/i
    )
  })

  it('isolates ETag cache by (connectionId, credentialIdentity, url) and evicts on connection/logout clear', async () => {
    const receivedIfNoneMatch: Array<{ auth: string; inm: string | undefined }> = []

    const srv = await startTestServer((req, res) => {
      const auth = String(req.headers['x-hermes-session-token'] || req.headers.authorization || '')
      receivedIfNoneMatch.push({ auth, inm: req.headers['if-none-match'] as string | undefined })

      if (req.headers['if-none-match'] === `"etag-${auth}"`) {
        res.writeHead(304, { ETag: `"etag-${auth}"` })
        res.end()

        return
      }

      res.writeHead(200, { 'Content-Type': 'application/json', ETag: `"etag-${auth}"` })
      res.end(JSON.stringify({ principal: auth }))
    })
    servers.push(srv.close)

    const { etagCache, fetchJson } = makeTransport()

    // Alice populates conn-1.
    expect(await fetchJson(`${srv.url}/api/me`, 'tok-alice', { connectionId: 'conn-1' })).toEqual({
      principal: 'tok-alice'
    })
    // Bob on same URL + connectionId must NOT inherit Alice's ETag!
    expect(await fetchJson(`${srv.url}/api/me`, 'tok-bob', { connectionId: 'conn-1' })).toEqual({
      principal: 'tok-bob'
    })
    // Alice on a different connectionId must NOT inherit conn-1's ETag!
    expect(await fetchJson(`${srv.url}/api/me`, 'tok-alice', { connectionId: 'conn-2' })).toEqual({
      principal: 'tok-alice'
    })

    expect(receivedIfNoneMatch).toEqual([
      { auth: 'tok-alice', inm: undefined },
      { auth: 'tok-bob', inm: undefined },
      { auth: 'tok-alice', inm: undefined }
    ])

    // Evicting conn-1 drops conn-1 entries while keeping conn-2.
    expect(etagCache.deleteByConnection('conn-1')).toBe(2)
    expect(etagCache.size).toBe(1)

    // Logout clears everything.
    etagCache.clear()
    expect(etagCache.size).toBe(0)
  })

  it('retries an unmatched 304 automatically once as an unconditional GET', async () => {
    let calls = 0

    const srv = await startTestServer((req, res) => {
      calls += 1

      // First call returns a spurious 304 even though client sent no If-None-Match.
      if (calls === 1) {
        res.writeHead(304)
        res.end()

        return
      }

      expect(req.headers['if-none-match']).toBeUndefined()
      res.writeHead(200, { 'Content-Type': 'application/json', ETag: '"fresh-1"' })
      res.end(JSON.stringify({ recovered: true }))
    })
    servers.push(srv.close)

    const { fetchJson } = makeTransport()
    const result = await fetchJson(`${srv.url}/api/state`, 'tok-1', { connectionId: 'conn-1' })

    expect(result).toEqual({ recovered: true })
    expect(calls).toBe(2)
  })

  it('bounds the ETag cache to 64 entries with LRU eviction', () => {
    const cache = new BoundedEtagCache(64)

    for (let i = 0; i < 64; i += 1) {
      cache.set('conn-1', 'cred-1', `https://example.com/item/${i}`, `"e${i}"`, `{"i":${i}}`)
    }

    expect(cache.size).toBe(64)

    // Touch item 0 so item 1 becomes the LRU victim.
    expect(cache.get('conn-1', 'cred-1', 'https://example.com/item/0')?.etag).toBe('"e0"')

    cache.set('conn-1', 'cred-1', 'https://example.com/item/64', '"e64"', '{"i":64}')
    expect(cache.size).toBe(64)
    expect(cache.get('conn-1', 'cred-1', 'https://example.com/item/0')).toBeDefined()
    expect(cache.get('conn-1', 'cred-1', 'https://example.com/item/1')).toBeUndefined()
    expect(cache.get('conn-1', 'cred-1', 'https://example.com/item/64')).toBeDefined()
  })

  it('hashes credential identities including baseHeaders and custom auth headers so principals never share cache entries', () => {
    const idA = credentialIdentityForRequest({ token: 'super-secret-token-A' })
    const idB = credentialIdentityForRequest({ bearer: 'super-secret-bearer-B' })
    const cfA = credentialIdentityForRequest({
      baseHeaders: { 'CF-Access-Client-Id': 'id-a', 'CF-Access-Client-Secret': 'sec-a' },
      token: 'shared-tok'
    })
    const cfB = credentialIdentityForRequest({
      baseHeaders: { 'CF-Access-Client-Id': 'id-b', 'CF-Access-Client-Secret': 'sec-b' },
      token: 'shared-tok'
    })
    const apiKeyA = credentialIdentityForRequest({
      headers: { 'X-API-Key': 'key-a' },
      token: 'shared-tok'
    })
    const apiKeyB = credentialIdentityForRequest({
      headers: { 'X-API-Key': 'key-b' },
      token: 'shared-tok'
    })

    expect(idA).not.toContain('super-secret')
    expect(idB).not.toContain('super-secret')
    expect(idA).not.toBe(idB)
    expect(cfA).not.toBe(cfB)
    expect(cfA).not.toContain('sec-a')
    expect(apiKeyA).not.toBe(apiKeyB)
    expect(apiKeyA).not.toContain('key-a')
  })

  it('prevents concurrent 304 stale-ETag corruption and strips caller If-None-Match on unconditional retry', async () => {
    let releaseStale304!: () => void
    const stale304Gate = new Promise<void>(resolve => {
      releaseStale304 = resolve
    })

    let requestSeq = 0
    const seenIfNoneMatch: Array<string | undefined> = []

    const srv = await startTestServer(async (req, res) => {
      requestSeq += 1
      seenIfNoneMatch.push(req.headers['if-none-match'] as string | undefined)

      if (req.url === '/caller-inm') {
        if (req.headers['if-none-match']) {
          res.writeHead(304)
          res.end()

          return
        }

        res.writeHead(200, { 'Content-Type': 'application/json' })
        res.end(JSON.stringify({ stripped: true }))

        return
      }

      // 1: Seed cache with v1.
      if (requestSeq === 1) {
        res.writeHead(200, { 'Content-Type': 'application/json', ETag: '"v1"' })
        res.end(JSON.stringify({ version: 1 }))

        return
      }

      // 2: Request A sends If-None-Match: "v1", pauses while Request B updates cache to "v2",
      // then returns 304 with stale ETag "v1".
      if (requestSeq === 2) {
        await stale304Gate
        res.writeHead(304, { ETag: '"v1"' })
        res.end()

        return
      }

      // 3: Request B (or A's unconditional retry) gets fresh v2.
      res.writeHead(200, { 'Content-Type': 'application/json', ETag: '"v2"' })
      res.end(JSON.stringify({ version: 2 }))
    })
    servers.push(srv.close)

    const { etagCache, fetchJson } = makeTransport()
    const targetUrl = `${srv.url}/race`

    // Seed v1.
    expect(await fetchJson(targetUrl, 'tok-1', { connectionId: 'conn-1' })).toEqual({ version: 1 })

    // Start Request A (sends If-None-Match: "v1") and wait until server holds it.
    const reqA = fetchJson(targetUrl, 'tok-1', { connectionId: 'conn-1' })
    await vi.waitFor(() => expect(requestSeq).toBe(2))

    // Concurrently update cache to v2 while Request A is in flight.
    const credId = credentialIdentityForRequest({ token: 'tok-1' })
    etagCache.set('conn-1', credId, targetUrl, '"v2"', JSON.stringify({ version: 2 }))

    // Release Request A's stale 304 ("v1"). It must NOT overwrite v2's ETag with "v1" — it retries unconditionally.
    releaseStale304()
    expect(await reqA).toEqual({ version: 2 })
    expect(etagCache.get('conn-1', credId, targetUrl)?.etag).toBe('"v2"')
    expect(seenIfNoneMatch).toEqual([undefined, '"v1"', undefined])

    // Caller-supplied If-None-Match receiving an unmatched 304 must strip If-None-Match on unconditional retry.
    const callerRes = await fetchJson(`${srv.url}/caller-inm`, 'tok-1', {
      connectionId: 'conn-1',
      headers: { 'If-None-Match': '"caller-stale"' }
    })
    expect(callerRes).toEqual({ stripped: true })
  })
})

describe('U10A transport compatibility matrix (local, SSH, OAuth, bearer, native, public)', () => {
  const servers: Array<() => Promise<void>> = []

  afterEach(async () => {
    while (servers.length > 0) {
      await servers.pop()?.()
    }
  })

  it('routes local, SSH, bearer, OAuth cookie, native gateway, upload, and public probes through their isolated paths', async () => {
    const seenHeaders: Array<{ auth?: string; nativeGrant?: string; path: string; token?: string }> = []

    const srv = await startTestServer((req, res) => {
      seenHeaders.push({
        auth: req.headers.authorization,
        nativeGrant: req.headers['x-native-grant'] as string | undefined,
        path: String(req.url),
        token: req.headers['x-hermes-session-token'] as string | undefined
      })
      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify({ ok: true, path: req.url }))
    })
    servers.push(srv.close)

    const { fetchJson, fetchPublicJson } = makeTransport()
    const fetchJsonViaOauthSession = vi.fn(async (url: string) => ({ via: 'electron-net-cookie', url }))

    // 1. OAuth bearer leg uses Node fetchJson (no X-Hermes-Session-Token); cookie leg uses electron.net.
    const fetcherWithBearer = createBackendJsonFetcher({
      ensureNativeAccessToken: async () => 'native-bearer-123',
      fetchJson,
      fetchJsonViaOauthSession
    })

    const bearerRes = await fetcherWithBearer(
      { authMode: 'oauth', baseUrl: srv.url, connectionId: 'cloud-1' },
      '/api/status'
    )
    expect(bearerRes).toEqual({ ok: true, path: '/api/status' })
    expect(fetchJsonViaOauthSession).not.toHaveBeenCalled()

    // 2. OAuth cookie fallback leg stays on electron.net and rejects multipart uploads cleanly.
    const fetcherCookieOnly = createBackendJsonFetcher({
      ensureNativeAccessToken: async () => null,
      fetchJson,
      fetchJsonViaOauthSession
    })

    const cookieRes = await fetcherCookieOnly(
      { authMode: 'oauth', baseUrl: srv.url, connectionId: 'oauth-cookie-1' },
      '/api/status'
    )
    expect(cookieRes).toEqual({ via: 'electron-net-cookie', url: `${srv.url}/api/status` })
    expect(fetchJsonViaOauthSession).toHaveBeenCalledTimes(1)

    await expect(
      fetcherCookieOnly(
        { authMode: 'oauth', baseUrl: srv.url, connectionId: 'oauth-cookie-1' },
        '/api/upload',
        { method: 'POST', upload: { bytes: Buffer.from('hi'), filename: 'a.txt' } }
      )
    ).rejects.toThrow(/File uploads are not supported/i)

    // 3. Local / SSH token descriptor uses Node fetchJson with X-Hermes-Session-Token.
    await fetcherCookieOnly(
      { authMode: 'token', baseUrl: srv.url, connectionId: 'ssh-mini', token: 'ssh-tok-9' },
      '/api/sessions'
    )

    // 4. Native gateway descriptor uses per-attempt nativeGatewayHttpHeaders (no session token).
    await fetcherCookieOnly(
      { baseUrl: srv.url, connectionId: 'local', gatewayEndpoint: { socket: '/tmp/gw.sock' }, profile: 'work' },
      '/api/profiles'
    )

    // 5. Public auth probe sends NO credentials.
    await fetchPublicJson(`${srv.url}/api/auth/providers`)

    expect(seenHeaders).toEqual([
      { auth: 'Bearer native-bearer-123', nativeGrant: undefined, path: '/api/status', token: undefined },
      { auth: undefined, nativeGrant: undefined, path: '/api/sessions', token: 'ssh-tok-9' },
      { auth: undefined, nativeGrant: 'work:GET', path: '/api/profiles', token: undefined },
      { auth: undefined, nativeGrant: undefined, path: '/api/auth/providers', token: undefined }
    ])
  })
})

describe('U10A large GET JSON (>32 KB) raw IPC passthrough & preload boot snapshot', () => {
  const servers: Array<() => Promise<void>> = []

  afterEach(async () => {
    while (servers.length > 0) {
      await servers.pop()?.()
    }
  })

  it('passes >32 KB GET JSON raw across IPC (including 304 hits) and parses <=32 KB normally', async () => {
    const bigPayload = { transcript: 'x'.repeat(RAW_JSON_IPC_THRESHOLD_BYTES + 4096) }
    const smallPayload = { ok: true }

    const srv = await startTestServer((req, res) => {
      if (req.url === '/big') {
        if (req.headers['if-none-match'] === '"big-1"') {
          res.writeHead(304, { ETag: '"big-1"' })
          res.end()

          return
        }

        const gz = zlib.gzipSync(Buffer.from(JSON.stringify(bigPayload)))
        res.writeHead(200, { 'Content-Encoding': 'gzip', 'Content-Type': 'application/json', ETag: '"big-1"' })
        res.end(gz)

        return
      }

      res.writeHead(200, { 'Content-Type': 'application/json' })
      res.end(JSON.stringify(smallPayload))
    })
    servers.push(srv.close)

    const { fetchJson } = makeTransport()

    const rawFirst = await fetchJson(`${srv.url}/big`, 'tok-1', {
      connectionId: 'local',
      rawJsonOverBytes: RAW_JSON_IPC_THRESHOLD_BYTES
    })
    expect(isRawJsonIpcPayload(rawFirst)).toBe(true)
    expect(unwrapRawJsonIpc(rawFirst)).toEqual(bigPayload)

    // 304 cache hit also returns raw JSON wrapper when >32 KB.
    const rawSecond = await fetchJson(`${srv.url}/big`, 'tok-1', {
      connectionId: 'local',
      rawJsonOverBytes: RAW_JSON_IPC_THRESHOLD_BYTES
    })
    expect(isRawJsonIpcPayload(rawSecond)).toBe(true)
    expect(unwrapRawJsonIpc(rawSecond)).toEqual(bigPayload)

    // Small payload (<=32 KB) is parsed directly.
    const smallRes = await fetchJson(`${srv.url}/small`, 'tok-1', {
      connectionId: 'local',
      rawJsonOverBytes: RAW_JSON_IPC_THRESHOLD_BYTES
    })
    expect(isRawJsonIpcPayload(smallRes)).toBe(false)
    expect(smallRes).toEqual(smallPayload)
  })

  it('gates raw JSON passthrough safely around main-process post-processing paths', () => {
    expect(shouldPassthroughRawJson('GET', '/api/sessions/abc', { hasSavedConnections: false })).toBe(true)
    expect(shouldPassthroughRawJson('POST', '/api/sessions/abc', { hasSavedConnections: false })).toBe(false)
    expect(
      shouldPassthroughRawJson('GET', '/api/sessions/abc', {
        hasSavedConnections: true,
        registryConnectionId: 'remote-1'
      })
    ).toBe(false)
    expect(
      shouldPassthroughRawJson('GET', '/api/profiles/sessions/sidebar', {
        hasSavedConnections: true
      })
    ).toBe(false)
    // Original path was all-profiles even if rewritten reqPath added ?profile=work: must stay false so
    // withUncoveredConnections can stamp uncovered_connections on the parsed object.
    expect(
      shouldPassthroughRawJson('GET', '/api/profiles/sessions?profile=work', {
        hasSavedConnections: true,
        rawRequestPath: '/api/profiles/sessions'
      })
    ).toBe(false)
    expect(
      shouldPassthroughRawJson('GET', '/api/projects/tree', {
        hasSavedConnections: true,
        registryConnectionId: 'remote-1'
      })
    ).toBe(true)
  })

  it('collapses 5× sendSync to 1 hermes:preload:boot-snapshot and unwraps raw JSON IPC in preload.ts', async () => {
    vi.resetModules()

    const bootSnapshot = {
      hudWindowing: { clientPlacement: true, controlDrag: false, nativeDrag: true, solid: false, workspaceTransfer: false },
      launchFlags: { assumeFreshInstall: false, launchId: 'launch-42', localModels: true },
      localSkin: { profile: 'default', skin: { name: 'midnight' } },
      translucencySupport: { glass: true, translucency: true },
      uiPreferencesSnapshot: { exists: true, generation: 'g1', revision: 3, values: {} }
    }

    const largeBody = { messages: Array.from({ length: 10 }, (_, i) => ({ id: i, text: 'z'.repeat(4000) })) }
    const exposeInMainWorld = vi.fn()
    const sendSync = vi.fn((channel: string) =>
      channel === 'hermes:preload:boot-snapshot' ? bootSnapshot : undefined
    )
    const invoke = vi.fn(async (channel: string) => {
      if (channel === 'hermes:api') {
        return ipcOk({ [RAW_JSON_IPC_MARKER]: true, text: JSON.stringify(largeBody) })
      }

      return ipcOk(null)
    })

    vi.doMock('electron', () => ({
      contextBridge: { exposeInMainWorld },
      ipcRenderer: { invoke, on: vi.fn(), removeListener: vi.fn(), send: vi.fn(), sendSync },
      webFrame: { getZoomFactor: () => 1 },
      webUtils: { getPathForFile: () => '' }
    }))

    await import('../preload')

    // Exactly ONE synchronous IPC round-trip on preload boot!
    expect(sendSync).toHaveBeenCalledTimes(1)
    expect(sendSync).toHaveBeenCalledWith('hermes:preload:boot-snapshot')

    const bridge = exposeInMainWorld.mock.calls.find(([name]) => name === 'hermesDesktop')?.[1] as any
    expect(bridge).toBeDefined()
    expect(bridge.glassSupported).toBe(true)
    expect(bridge.translucencySupported).toBe(true)
    expect(bridge.localModelsEnabled).toBe(true)
    expect(bridge.launchId).toBe('launch-42')
    expect(bridge.hud.nativeDrag).toBe(true)
    expect(bridge.localSkin).toEqual(bootSnapshot.localSkin)
    expect(bridge.uiPreferences.snapshot).toEqual(bootSnapshot.uiPreferencesSnapshot)

    // Preload unwraps raw JSON IPC payload in a single renderer-side JSON.parse.
    const parsed = await bridge.api({ method: 'GET', path: '/api/sessions/big' })
    expect(parsed).toEqual(largeBody)

    vi.doUnmock('electron')
  })
})

describe('U10A JsonRpcRequestChannel client.hello negotiated vs same-socket legacy fallback', () => {
  const loadJsonRpcChannel = async () => {
    const rel = ['..', '..', '..', 'shared', 'src', 'json-rpc-channel.ts'].join('/')
    const modUrl = new URL(rel, import.meta.url).href

    return (await import(/* @vite-ignore */ modUrl)) as {
      JsonRpcRequestChannel: new (options?: any) => any
    }
  }

  it('uses negotiated client.hello when gateway.ready advertises resumed_handshake', async () => {
    const { JsonRpcRequestChannel } = await loadJsonRpcChannel()
    const sent: Array<{ id: string | number; method: string; params: Record<string, unknown> }> = []
    const transport = {
      send: (text: string) => sent.push(JSON.parse(text))
    }

    const onResult = vi.fn()
    const onUnsupported = vi.fn()
    const channel = new JsonRpcRequestChannel({
      helloHandshake: {
        onResult,
        onUnsupported,
        params: () => ({ server_requests: true, watermarks: { s1: 5 } })
      }
    })

    channel.attach(transport)
    channel.handleFrame(
      JSON.stringify({
        jsonrpc: '2.0',
        method: 'event',
        params: { payload: { resumed_handshake: true }, type: 'gateway.ready' }
      })
    )

    expect(sent.map(f => f.method)).toEqual(['client.hello'])
    const helloFrame = sent[0]

    channel.handleFrame(
      JSON.stringify({
        id: helloFrame.id,
        jsonrpc: '2.0',
        result: {
          capabilities_result: {
            canonical_clarify_batch: true,
            client_activity: true,
            project_sessions_paging: true
          },
          per_session_replay: { s1: { events: [] } }
        }
      })
    )

    await channel.waitForCapabilities()
    expect(onResult).toHaveBeenCalledTimes(1)
    expect(onUnsupported).not.toHaveBeenCalled()
    expect(channel.clarifyBatch).toBe(true)
    expect(channel.clientActivity).toBe(true)
    expect(channel.projectSessionsPaging).toBe(true)
  })

  it('falls back on the SAME socket to legacy client.capabilities when client.hello returns -32601', async () => {
    const { JsonRpcRequestChannel } = await loadJsonRpcChannel()
    const sent: Array<{ id: string | number; method: string; params: Record<string, unknown> }> = []
    const transport = {
      send: (text: string) => sent.push(JSON.parse(text))
    }

    const onResult = vi.fn()
    const onUnsupported = vi.fn()
    const channel = new JsonRpcRequestChannel({
      helloHandshake: {
        onResult,
        onUnsupported,
        params: () => ({ server_requests: true, watermarks: {} })
      }
    })

    channel.attach(transport)
    channel.handleFrame(
      JSON.stringify({
        jsonrpc: '2.0',
        method: 'event',
        params: { payload: { resumed_handshake: true }, type: 'gateway.ready' }
      })
    )

    expect(sent.map(f => f.method)).toEqual(['client.hello'])

    // Server answers -32601 (method not found): channel keeps SAME socket and probes client.capabilities.
    channel.handleFrame(
      JSON.stringify({
        error: { code: -32601, message: 'unknown method: client.hello' },
        id: sent[0].id,
        jsonrpc: '2.0'
      })
    )

    await vi.waitFor(() => expect(sent.map(f => f.method)).toEqual(['client.hello', 'client.capabilities']))
    expect(channel.owns(transport)).toBe(true)
    expect(onUnsupported).toHaveBeenCalledTimes(1)
    expect(onResult).not.toHaveBeenCalled()

    // Answer the fallback client.capabilities on the same socket.
    channel.handleFrame(
      JSON.stringify({
        id: sent[1].id,
        jsonrpc: '2.0',
        result: { client_activity: true, project_sessions_paging: true }
      })
    )

    await channel.waitForCapabilities()
    expect(channel.clientActivity).toBe(true)
    expect(channel.projectSessionsPaging).toBe(true)
  })
})
