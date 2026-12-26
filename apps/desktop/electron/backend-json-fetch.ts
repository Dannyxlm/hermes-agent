import crypto from 'node:crypto'
import http from 'node:http'
import https from 'node:https'
import zlib from 'node:zlib'

import {
  type BackendFetchOptions,
  htmlResponseError,
  httpStatusError,
  jsonAgentFor,
  withRequestDeadline,
  withRetry
} from './api-transport'
import { joinBackendApiUrl } from './backend-api-url'
import { requestWithOauthFallback } from './oauth-rest-request'
import {
  fetchAllProfilesAggregatePerProfile,
  fetchAllProfilesSessionsPerProfile,
  isAllProfilesAggregateRequest,
  isAllProfilesSessionListRequest
} from './profile-session-routing'

export const RAW_JSON_IPC_MARKER = '__hermesRawJson__' as const
export const RAW_JSON_IPC_THRESHOLD_BYTES = 32 * 1024
export const DEFAULT_ETAG_CACHE_MAX_ENTRIES = 64
export const DEFAULT_MAX_DECODED_BYTES = 32 * 1024 * 1024
export const DEFAULT_MAX_CACHED_ENTRY_BYTES = 4 * 1024 * 1024

export interface RawJsonIpcPayload {
  readonly [RAW_JSON_IPC_MARKER]: true
  readonly text: string
}

export function isRawJsonIpcPayload(value: unknown): value is RawJsonIpcPayload {
  return Boolean(
    value &&
      typeof value === 'object' &&
      (value as Record<string, unknown>)[RAW_JSON_IPC_MARKER] === true &&
      typeof (value as Record<string, unknown>).text === 'string'
  )
}

export function unwrapRawJsonIpc<T>(value: RawJsonIpcPayload | T): T {
  if (isRawJsonIpcPayload(value)) {
    return JSON.parse(value.text) as T
  }

  return value
}

const REGISTRY_TAGGED_SESSION_PATH_RE = /^\/api\/sessions\/[^/]+$/

/**
 * Whether a `hermes:api` request's response body is untouched by main-process
 * post-processing and can safely cross IPC as a raw UTF-8 JSON string when its
 * decoded size exceeds `RAW_JSON_IPC_THRESHOLD_BYTES` (>32 KB).
 */
export function shouldPassthroughRawJson(
  method: string | undefined,
  requestPath: string | undefined,
  opts: { hasSavedConnections?: boolean; rawRequestPath?: string; registryConnectionId?: null | string } = {}
): boolean {
  if (String(method || 'GET').toUpperCase() !== 'GET') {
    return false
  }

  const rawPath = String(requestPath || '')
  const pathname = rawPath.split('?', 1)[0].replace(/\/+$/, '')

  if (
    opts.hasSavedConnections &&
    (isAllProfilesSessionListRequest('GET', rawPath) ||
      (opts.rawRequestPath !== undefined && isAllProfilesSessionListRequest('GET', opts.rawRequestPath)))
  ) {
    return false
  }

  if (opts.registryConnectionId) {
    if (
      pathname === '/api/sessions' ||
      pathname === '/api/profiles/sessions' ||
      pathname === '/api/profiles/sessions/sidebar' ||
      REGISTRY_TAGGED_SESSION_PATH_RE.test(pathname)
    ) {
      return false
    }
  }

  return true
}

export interface BackendJsonDescriptor {
  authMode?: string
  baseUrl: string
  connectionId?: string
  gatewayEndpoint?: unknown
  headers?: Record<string, string>
  id?: string
  profile?: string
  token?: null | string
}

export interface BackendJsonFetchOptions extends BackendFetchOptions {
  connectionId?: string
  rawJsonOverBytes?: number
  skipEtagCache?: boolean
}

export type NodeFetchJsonOptions = {
  bearer?: string
  body?: unknown
  connectionId?: string
  freshSocket?: boolean
  gatewayDescriptor?: BackendJsonDescriptor
  headers?: Record<string, string>
  maxDecodedBytes?: number
  method?: string
  onHeaders?: (headers: http.IncomingHttpHeaders) => void
  rawJsonOverBytes?: number
  remoteBackend?: boolean
  skipEtagCache?: boolean
  timeoutMs?: number
  upload?: unknown
}

export interface NodeFetchPublicJsonOptions {
  body?: unknown
  headers?: Record<string, string>
  maxDecodedBytes?: number
  method?: string
  timeoutMs?: number
}

export interface BackendJsonTransportDeps {
  ensureNativeAccessToken: (baseUrl: string) => Promise<null | string>
  fetchJson: (
    url: string,
    token: null | string | undefined,
    opts: NodeFetchJsonOptions
  ) => Promise<unknown>
  fetchJsonViaOauthSession: (
    url: string,
    opts: {
      body?: unknown
      freshSocket?: boolean
      headers?: Record<string, string>
      method?: string
      timeoutMs?: number
    }
  ) => Promise<unknown>
}

interface EtagCacheEntry {
  connectionId: string
  etag: string
  text: string
}

function sha256Short(value: string): string {
  return crypto.createHash('sha256').update(value).digest('hex').slice(0, 32)
}

function findHeaderIgnoreCase(headers: Record<string, string> | undefined, targetLower: string): string | undefined {
  if (!headers) {
    return undefined
  }

  for (const [key, value] of Object.entries(headers)) {
    if (key.toLowerCase() === targetLower) {
      return value
    }
  }

  return undefined
}

function isAuthBearingHeader(lowerName: string): boolean {
  return (
    lowerName === 'authorization' ||
    lowerName === 'cookie' ||
    lowerName === 'proxy-authorization' ||
    lowerName === 'x-api-key' ||
    lowerName.startsWith('cf-access-') ||
    lowerName.startsWith('x-auth-') ||
    lowerName.startsWith('x-hermes-')
  )
}

function collectPrincipalHeaders(
  baseHeaders: Record<string, string> | undefined,
  extraHeaders: Record<string, string> | undefined
): string {
  const merged = new Map<string, string>()

  if (baseHeaders) {
    for (const [key, value] of Object.entries(baseHeaders)) {
      merged.set(key.toLowerCase(), String(value))
    }
  }

  if (extraHeaders) {
    for (const [key, value] of Object.entries(extraHeaders)) {
      const lower = key.toLowerCase()

      if (merged.has(lower) || isAuthBearingHeader(lower)) {
        merged.set(lower, String(value))
      }
    }
  }

  if (merged.size === 0) {
    return ''
  }

  const canonical = [...merged.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([k, v]) => `${k}=${v}`)
    .join('\n')

  return `hdr:${sha256Short(canonical)}`
}

/**
 * Derive a non-secret principal fingerprint for ETag cache partitioning so
 * responses cached for one credential (session token, bearer token, native
 * gateway descriptor, remote `baseHeaders`, or custom auth/cookie headers) are
 * never served to another.
 */
export function credentialIdentityForRequest(opts: {
  baseHeaders?: Record<string, string>
  bearer?: string
  gatewayDescriptor?: BackendJsonDescriptor
  headers?: Record<string, string>
  token?: null | string
}): string {
  const parts: string[] = []

  if (opts.bearer) {
    parts.push(`bearer:${sha256Short(opts.bearer)}`)
  } else if (opts.gatewayDescriptor) {
    const endpoint = String(opts.gatewayDescriptor.gatewayEndpoint ?? '')
    const profile = String(opts.gatewayDescriptor.profile ?? '')
    parts.push(`native:${sha256Short(`${opts.gatewayDescriptor.baseUrl}|${profile}|${endpoint}`)}`)
  } else if (opts.token) {
    parts.push(`token:${sha256Short(opts.token)}`)
  } else {
    parts.push('anon')
  }

  const headerPart = collectPrincipalHeaders(opts.baseHeaders, opts.headers)

  if (headerPart) {
    parts.push(headerPart)
  }

  return parts.join('|')
}

/**
 * Bounded LRU ETag cache keyed by `(connectionId, credentialIdentity, url)`.
 * Stores decoded UTF-8 JSON text so callers cannot mutate cached objects and
 * `304 Not Modified` hits work identically for parsed and raw-IPC responses.
 */
export class BoundedEtagCache {
  private readonly entries = new Map<string, EtagCacheEntry>()
  private readonly maxEntries: number
  private readonly maxEntryBytes: number

  constructor(maxEntries = DEFAULT_ETAG_CACHE_MAX_ENTRIES, maxEntryBytes = DEFAULT_MAX_CACHED_ENTRY_BYTES) {
    this.maxEntries = Math.max(1, maxEntries)
    this.maxEntryBytes = Math.max(1024, maxEntryBytes)
  }

  private static makeKey(connectionId: string, credentialIdentity: string, url: string): string {
    return JSON.stringify([connectionId, credentialIdentity, url])
  }

  get size(): number {
    return this.entries.size
  }

  get(connectionId: string, credentialIdentity: string, url: string): EtagCacheEntry | undefined {
    const key = BoundedEtagCache.makeKey(connectionId, credentialIdentity, url)
    const entry = this.entries.get(key)

    if (!entry) {
      return undefined
    }

    // Refresh LRU order.
    this.entries.delete(key)
    this.entries.set(key, entry)

    return entry
  }

  set(connectionId: string, credentialIdentity: string, url: string, etag: string, text: string): boolean {
    const cleanEtag = etag.trim()

    if (!cleanEtag || Buffer.byteLength(text, 'utf8') > this.maxEntryBytes) {
      return false
    }

    const key = BoundedEtagCache.makeKey(connectionId, credentialIdentity, url)

    if (this.entries.has(key)) {
      this.entries.delete(key)
    } else {
      while (this.entries.size >= this.maxEntries) {
        const oldestKey = this.entries.keys().next().value

        if (oldestKey === undefined) {
          break
        }

        this.entries.delete(oldestKey)
      }
    }

    this.entries.set(key, { connectionId, etag: cleanEtag, text })

    return true
  }

  delete(connectionId: string, credentialIdentity: string, url: string): boolean {
    return this.entries.delete(BoundedEtagCache.makeKey(connectionId, credentialIdentity, url))
  }

  deleteByConnection(connectionId: string): number {
    const target = String(connectionId || '')

    if (!target) {
      return 0
    }

    let removed = 0

    for (const [key, entry] of this.entries) {
      if (entry.connectionId === target) {
        this.entries.delete(key)
        removed += 1
      }
    }

    return removed
  }

  clear(): void {
    this.entries.clear()
  }
}

function normalizeContentEncoding(header: string | string[] | undefined): string {
  const raw = Array.isArray(header) ? header.join(',') : String(header ?? '')

  return raw.trim().toLowerCase()
}

/**
 * Single decompression owner for Node `http`/`https` JSON responses.
 * Enforces both decoded-body size limits and a hard timeout bound.
 */
export function decodeResponseBody(
  raw: Buffer,
  contentEncodingHeader: string | string[] | undefined,
  maxDecodedBytes = DEFAULT_MAX_DECODED_BYTES,
  timeoutMs = 30_000
): Promise<string> {
  if (raw.length === 0) {
    return Promise.resolve('')
  }

  const encoding = normalizeContentEncoding(contentEncodingHeader)

  if (!encoding || encoding === 'identity') {
    if (raw.length > maxDecodedBytes) {
      return Promise.reject(new Error(`Decoded response body exceeds limit of ${maxDecodedBytes} bytes`))
    }

    return Promise.resolve(raw.toString('utf8'))
  }

  const decompressFn =
    encoding === 'br'
      ? (cb: zlib.CompressCallback) => zlib.brotliDecompress(raw, { maxOutputLength: maxDecodedBytes }, cb)
      : encoding === 'gzip' || encoding === 'x-gzip'
        ? (cb: zlib.CompressCallback) => zlib.gunzip(raw, { maxOutputLength: maxDecodedBytes }, cb)
        : encoding === 'deflate'
          ? (cb: zlib.CompressCallback) => zlib.inflate(raw, { maxOutputLength: maxDecodedBytes }, cb)
          : null

  if (!decompressFn) {
    return Promise.reject(new Error(`Unsupported Content-Encoding: ${encoding}`))
  }

  return new Promise<string>((resolve, reject) => {
    let settled = false
    const timer =
      timeoutMs > 0
        ? setTimeout(() => {
            if (settled) {
              return
            }

            settled = true
            reject(new Error(`Timed out decompressing response body after ${timeoutMs}ms`))
          }, timeoutMs)
        : null

    timer?.unref?.()

    decompressFn((err, decoded) => {
      if (settled) {
        return
      }

      settled = true

      if (timer) {
        clearTimeout(timer)
      }

      if (err) {
        const code = (err as NodeJS.ErrnoException).code

        if (code === 'ERR_BUFFER_TOO_LARGE') {
          reject(new Error(`Decoded response body exceeds limit of ${maxDecodedBytes} bytes`))

          return
        }

        reject(err)

        return
      }

      if (decoded.length > maxDecodedBytes) {
        reject(new Error(`Decoded response body exceeds limit of ${maxDecodedBytes} bytes`))

        return
      }

      resolve(decoded.toString('utf8'))
    })
  })
}

export interface NodeJsonTransportDeps {
  defaultTimeoutMs: number
  etagCache?: BoundedEtagCache
  headersForRemoteRequest?: (url: string) => Record<string, string>
  hermesHome?: string
  maxDecodedBytes?: number
  multipartBody: (upload: unknown) => { body: Buffer; contentType: string }
  nativeGatewayHttpHeaders?: (
    descriptor: BackendJsonDescriptor,
    url: string,
    hermesHome: string,
    method: string,
    body: unknown
  ) => Promise<null | Record<string, string>>
  resolveTimeoutMs: (requested: number | undefined, fallback: number) => number
}

function finalizeJsonText(url: string, statusCode: number | undefined, text: string, rawJsonOverBytes?: number): unknown {
  if (!text) {
    return null
  }

  if (rawJsonOverBytes && rawJsonOverBytes > 0 && Buffer.byteLength(text, 'utf8') > rawJsonOverBytes) {
    return {
      [RAW_JSON_IPC_MARKER]: true,
      text
    } satisfies RawJsonIpcPayload
  }

  try {
    return JSON.parse(text)
  } catch {
    throw new Error(`Invalid JSON from ${url} (status ${statusCode}): ${text.slice(0, 200)}`)
  }
}

interface RawNodeHttpResponse {
  contentEncoding: string | string[] | undefined
  contentType: string
  etag: string
  location: string | undefined
  rawBuffer: Buffer
  retryAfter: string | undefined
  statusCode: number
  statusMessage: string | undefined
  timeoutMs: number
}

function performRawNodeHttpRequest(params: {
  agent: http.Agent | https.Agent
  body: Buffer | undefined
  headers: Record<string, string>
  maxDecodedBytes: number
  method: string
  onHeaders?: (headers: http.IncomingHttpHeaders) => void
  parsed: URL
  requestState: { bodySent: boolean }
  timeoutMs: number
}): Promise<RawNodeHttpResponse> {
  const { agent, body, headers, maxDecodedBytes, method, onHeaders, parsed, requestState, timeoutMs } = params

  return new Promise<RawNodeHttpResponse>((resolve, reject) => {
    const client = parsed.protocol === 'https:' ? https : http
    const req = client.request(parsed, { agent, headers, method })

    // `req.setTimeout` below only starts once the agent assigns a socket, so
    // a request QUEUED behind the shared 50-socket pool would wait forever
    // (#HADESK-916); the deadline bounds the whole request and settles the
    // promise exactly once, clearing its timer.
    const { reject: fail, resolve: settle } = withRequestDeadline<RawNodeHttpResponse>(req, timeoutMs, resolve, reject)

    req.on('response', res => {
      onHeaders?.(res.headers)

      const chunks: Buffer[] = []
      let rawBytes = 0
      const maxWireBytes = maxDecodedBytes + 64 * 1024

      res.on('error', fail)
      res.on('data', (chunk: Buffer) => {
        rawBytes += chunk.length

        if (rawBytes > maxWireBytes) {
          res.destroy(new Error(`Response body exceeds limit of ${maxDecodedBytes} bytes`))

          return
        }

        chunks.push(chunk)
      })
      res.on('end', () => {
        settle({
          contentEncoding: res.headers['content-encoding'],
          contentType: String(res.headers['content-type'] || ''),
          etag: typeof res.headers.etag === 'string' ? res.headers.etag.trim() : '',
          location: typeof res.headers.location === 'string' ? res.headers.location : undefined,
          rawBuffer: Buffer.concat(chunks, rawBytes),
          retryAfter: res.headers['retry-after'] ? String(res.headers['retry-after']) : undefined,
          statusCode: res.statusCode ?? 500,
          statusMessage: res.statusMessage,
          timeoutMs
        })
      })
    })

    req.on('error', fail)
    req.setTimeout(timeoutMs, () => {
      req.destroy(new Error(`Timed out connecting to Hermes backend after ${timeoutMs}ms`))
    })

    // From here the request goes on the wire: a later transport error can no
    // longer prove the server didn't process it, so non-idempotent verbs must
    // not be retried past this point.
    requestState.bodySent = true

    if (body) {
      req.write(body)
    }

    req.end()
  })
}

async function decodeAndValidateJsonResponse(
  url: string,
  response: RawNodeHttpResponse,
  maxDecodedBytes: number,
  rawJsonOverBytes?: number
): Promise<{ result: unknown; text: string }> {
  const text = await decodeResponseBody(response.rawBuffer, response.contentEncoding, maxDecodedBytes, response.timeoutMs)

  if (response.statusCode >= 400) {
    const error = httpStatusError(response.statusCode, text, response.statusMessage)

    // Rate-limit answers (portal §5 429) say when to come back.
    if (response.retryAfter) {
      error.retryAfter = response.retryAfter
    }

    throw error
  }

  // http.request never follows redirects, so any remaining 3xx -- with an
  // HTML login page, an empty body, whatever -- is the request bouncing off
  // a proxy or a scheme/slash mismatch, never JSON.
  if (response.statusCode >= 300) {
    throw htmlResponseError(url, response.statusCode, response.location)
  }

  if (!text) {
    return { result: null, text: '' }
  }

  // A 2xx response whose body is HTML means the request fell through to the
  // SPA index.html (e.g. an unregistered /api path).
  const looksHtml = /^\s*<(?:!doctype|html)/i.test(text)

  if (looksHtml || response.contentType.includes('text/html')) {
    throw htmlResponseError(url, response.statusCode)
  }

  return {
    result: finalizeJsonText(url, response.statusCode, text, rawJsonOverBytes),
    text
  }
}

function stripHeaderIgnoreCase(headers: Record<string, string>, targetLower: string): void {
  for (const key of Object.keys(headers)) {
    if (key.toLowerCase() === targetLower) {
      delete headers[key]
    }
  }
}

function buildNodeRequestHeaders(params: {
  baseHeaders: Record<string, string>
  bearer?: string
  body?: Buffer
  cachedEtag?: string
  contentType: string
  extraHeaders?: Record<string, string>
  nativeHeaders: null | Record<string, string>
  token?: null | string
  unconditionalRetry?: boolean
}): Record<string, string> {
  const headers: Record<string, string> = {
    ...params.baseHeaders,
    ...(params.extraHeaders || {}),
    'Content-Type': params.contentType
  }

  if (params.unconditionalRetry) {
    stripHeaderIgnoreCase(headers, 'if-none-match')
  }

  if (!findHeaderIgnoreCase(headers, 'accept-encoding')) {
    headers['Accept-Encoding'] = 'br, gzip'
  }

  if (params.nativeHeaders) {
    Object.assign(headers, params.nativeHeaders)
  } else if (params.token !== null && params.token !== undefined) {
    headers['X-Hermes-Session-Token'] = params.token
  }

  if (params.bearer) {
    headers.Authorization = `Bearer ${params.bearer}`
  }

  if (params.cachedEtag && !params.unconditionalRetry) {
    headers['If-None-Match'] = params.cachedEtag
  }

  if (params.body) {
    headers['Content-Length'] = String(params.body.length)
  }

  return headers
}

function isEtagCacheEligible(
  method: string,
  options: NodeFetchJsonOptions,
  baseHeaders: Record<string, string>
): boolean {
  if (method !== 'GET' || options.upload || options.freshSocket || options.skipEtagCache) {
    return false
  }

  return !findHeaderIgnoreCase(options.headers, 'if-none-match') && !findHeaderIgnoreCase(baseHeaders, 'if-none-match')
}

function resolveNotModifiedResponse(params: {
  connectionId: string
  credentialIdentity: string
  etagCache: BoundedEtagCache
  etagEligible: boolean
  method: string
  rawJsonOverBytes?: number
  responseEtag: string
  retryUnconditional: () => Promise<unknown>
  sentEtag?: string
  unconditionalRetry: boolean
  url: string
}): Promise<unknown> | unknown {
  const {
    connectionId,
    credentialIdentity,
    etagCache,
    etagEligible,
    method,
    rawJsonOverBytes,
    responseEtag,
    retryUnconditional,
    sentEtag,
    unconditionalRetry,
    url
  } = params

  const latestCached = etagEligible ? etagCache.get(connectionId, credentialIdentity, url) : undefined

  // Only match the cache when this request actually sent `If-None-Match` and the
  // cache still holds that exact ETag (prevents concurrent 304/ETag corruption
  // and respects mid-flight clear()/deleteByConnection()).
  if (sentEtag && latestCached && latestCached.etag === sentEtag) {
    if (responseEtag && responseEtag !== latestCached.etag) {
      etagCache.set(connectionId, credentialIdentity, url, responseEtag, latestCached.text)
    }

    return finalizeJsonText(url, 200, latestCached.text, rawJsonOverBytes)
  }

  // Unmatched 304 (cache cleared/evicted/superseded mid-flight or spurious 304):
  // automatically retry once as an unconditional GET without touching any newer entry.
  if (method === 'GET' && !unconditionalRetry) {
    return retryUnconditional()
  }

  throw new Error(`Received unmatched 304 Not Modified from ${url} after unconditional retry`)
}

/**
 * Node `http`/`https` JSON transport (`fetchJson` + `fetchPublicJson`).
 *
 * Cleanly separated from Electron's `net` OAuth cookie/partition/redirect stack:
 * - Sends `Accept-Encoding: br, gzip` and owns decompression with size + timeout bounds.
 * - Handles `304 Not Modified` BEFORE 3xx redirect rejection via a bounded 64-entry
 *   ETag cache keyed by `(connectionId, credentialIdentity, url)`.
 * - Retries unmatched `304` automatically once as an unconditional `GET`.
 * - Never propagates encoded `Content-Length` on decoded IPC payloads.
 */
export function createNodeJsonTransport(deps: NodeJsonTransportDeps) {
  const etagCache = deps.etagCache ?? new BoundedEtagCache()
  const defaultMaxDecodedBytes = deps.maxDecodedBytes ?? DEFAULT_MAX_DECODED_BYTES
  const headersForRemoteRequest = deps.headersForRemoteRequest ?? (() => ({}))

  function sendNodeRequest(
    url: string,
    token: null | string | undefined,
    options: NodeFetchJsonOptions,
    unconditionalRetry: boolean
  ): Promise<unknown> {
    const method = String(options.method || 'GET').toUpperCase()
    const maxDecodedBytes = options.maxDecodedBytes ?? defaultMaxDecodedBytes

    // Retry policy lives in api-transport.ts: idempotent verbs retry on any
    // transient transport error; POST/PUT/DELETE only when the request provably
    // never reached the server (see shouldRetryRequest) — never double-submit.
    return withRetry(
      async (requestState: { bodySent: boolean }) => {
        // Mint inside each retry: a grant authorizes exactly one HTTP request.
        const nativeHeaders =
          options.gatewayDescriptor && deps.nativeGatewayHttpHeaders
            ? await deps.nativeGatewayHttpHeaders(
                options.gatewayDescriptor,
                url,
                deps.hermesHome ?? '',
                method,
                options.upload ? undefined : options.body
              )
            : null

        const parsed = new URL(url)

        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
          throw new Error(`Unsupported Hermes backend URL protocol: ${parsed.protocol}`)
        }

        const baseHeaders = headersForRemoteRequest(url)
        const connectionId = String(
          options.connectionId || options.gatewayDescriptor?.connectionId || options.gatewayDescriptor?.id || parsed.origin
        )
        const credentialIdentity = credentialIdentityForRequest({
          baseHeaders,
          bearer: options.bearer,
          gatewayDescriptor: options.gatewayDescriptor,
          headers: options.headers,
          token
        })
        const etagEligible = isEtagCacheEligible(method, options, baseHeaders)
        const cachedEntry =
          etagEligible && !unconditionalRetry ? etagCache.get(connectionId, credentialIdentity, url) : undefined

        const { body, contentType } = options.upload
          ? deps.multipartBody(options.upload)
          : {
              body: options.body === undefined ? undefined : Buffer.from(JSON.stringify(options.body)),
              contentType: 'application/json'
            }

        const response = await performRawNodeHttpRequest({
          agent: jsonAgentFor(parsed.protocol, options.freshSocket),
          body,
          headers: buildNodeRequestHeaders({
            baseHeaders,
            bearer: options.bearer,
            body,
            cachedEtag: cachedEntry?.etag,
            contentType,
            extraHeaders: options.headers,
            nativeHeaders,
            token,
            unconditionalRetry
          }),
          maxDecodedBytes,
          method,
          onHeaders: options.onHeaders,
          parsed,
          requestState,
          timeoutMs: deps.resolveTimeoutMs(options.timeoutMs, deps.defaultTimeoutMs)
        })

        // Handle 304 Not Modified BEFORE 3xx redirect rejection!
        if (response.statusCode === 304) {
          return resolveNotModifiedResponse({
            connectionId,
            credentialIdentity,
            etagCache,
            etagEligible,
            method,
            rawJsonOverBytes: options.rawJsonOverBytes,
            responseEtag: response.etag,
            retryUnconditional: () => sendNodeRequest(url, token, options, true),
            sentEtag: cachedEntry?.etag,
            unconditionalRetry,
            url
          })
        }

        const { result, text } = await decodeAndValidateJsonResponse(
          url,
          response,
          maxDecodedBytes,
          options.rawJsonOverBytes
        )

        if (etagEligible && response.etag && text) {
          etagCache.set(connectionId, credentialIdentity, url, response.etag, text)
        }

        return result
      },
      { method }
    )
  }

  function fetchJson(url: string, token: null | string | undefined, options: NodeFetchJsonOptions = {}): Promise<unknown> {
    return sendNodeRequest(url, token, options, false)
  }

  function fetchPublicJson(url: string, options: NodeFetchPublicJsonOptions = {}): Promise<unknown> {
    // Credential-free JSON GET/POST for public gateway endpoints
    // (`/api/status`, `/api/auth/providers`). Sends NO `X-Hermes-Session-Token`
    // and NO `Authorization`, and never shares the authenticated ETag cache.
    const method = String(options.method || 'GET').toUpperCase()
    const maxDecodedBytes = options.maxDecodedBytes ?? defaultMaxDecodedBytes

    return withRetry(
      async (requestState: { bodySent: boolean }) => {
        let parsed: URL

        try {
          parsed = new URL(url)
        } catch (error) {
          throw new Error(`Invalid URL: ${error instanceof Error ? error.message : String(error)}`)
        }

        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
          throw new Error(`Unsupported Hermes backend URL protocol: ${parsed.protocol}`)
        }

        const body = options.body === undefined ? undefined : Buffer.from(JSON.stringify(options.body))
        const callerAcceptEncoding = findHeaderIgnoreCase(options.headers, 'accept-encoding')

        const response = await performRawNodeHttpRequest({
          agent: jsonAgentFor(parsed.protocol),
          body,
          headers: {
            ...headersForRemoteRequest(url),
            ...(options.headers || {}),
            ...(callerAcceptEncoding ? {} : { 'Accept-Encoding': 'br, gzip' }),
            'Content-Type': 'application/json',
            ...(body ? { 'Content-Length': String(body.length) } : {})
          },
          maxDecodedBytes,
          method,
          parsed,
          requestState,
          timeoutMs: deps.resolveTimeoutMs(options.timeoutMs, deps.defaultTimeoutMs)
        })

        const { result } = await decodeAndValidateJsonResponse(url, response, maxDecodedBytes)

        return result
      },
      { method }
    )
  }

  return { etagCache, fetchJson, fetchPublicJson }
}

/** Recheck after alias translation and on every redial, using the exact descriptor about to receive the body. */
async function checkPausedRoute(path: string, read: (path: string) => Promise<unknown>) {
  const { pathname, searchParams } = new URL(path, 'http://hermes.local')
  const expected = searchParams.get('expected_profile')
  const install = searchParams.get('expected_install')
  const profile = searchParams.get('profile')?.trim().toLowerCase()

  if (!expected || !install || profile !== expected) {
    throw new Error('The routine no longer routes to the selected agent.')
  }

  const target = await read(`${pathname}?profile=${encodeURIComponent(profile)}`) as { install_id?: string; profile?: string }

  if (target?.install_id !== install || target.profile !== expected) {
    throw new Error('The routine no longer routes to the selected machine or agent.')
  }
}
/**
 * Shared REST transport for resolved backend descriptors. Attaches
 * `descriptor.headers` and (when present) `gatewayDescriptor` on every
 * native-gateway / token call, and carries `descriptor.headers` through both
 * bearer and cookie legs of OAuth fallback (#112072).
 */
export function createBackendJsonFetcher(deps: BackendJsonTransportDeps) {
  async function fetchJsonForBackend(
    descriptor: any,
    path: string,
    opts: BackendJsonFetchOptions = {}
  ): Promise<any> {
    const url = joinBackendApiUrl(descriptor.baseUrl, path)
    const connectionId = opts.connectionId ?? descriptor.connectionId ?? descriptor.id

    if (opts.method === 'POST' && path.startsWith('/api/cron/jobs/paused/')) {
      await checkPausedRoute(path, probe => fetchJsonForBackend(descriptor, probe, { timeoutMs: opts.timeoutMs }))
    }

    // A native grant names one profile and the gateway refuses `all`: assemble the unified
    // session lists, project tree and PR scan from one read per profile, each carrying that
    // profile's own grant.
    if (descriptor.gatewayEndpoint && !opts.profileScoped) {
      const sessions = isAllProfilesSessionListRequest(opts.method, path)

      if (sessions || isAllProfilesAggregateRequest(opts.method, path)) {
        const listing = (await fetchJsonForBackend(descriptor, '/api/profiles', { timeoutMs: opts.timeoutMs })) as {
          profiles?: Array<{ name?: unknown }>
        }

        const profiles = (Array.isArray(listing?.profiles) ? listing.profiles : [])
          .map(profile => profile?.name)
          .filter((name): name is string => typeof name === 'string' && name.length > 0)

        const readProfile = (_profile: string, scoped: string) =>
          fetchJsonForBackend(descriptor, scoped, {
            body: opts.body,
            connectionId,
            method: opts.method,
            profileScoped: true,
            timeoutMs: opts.timeoutMs
          })

        return sessions
          ? fetchAllProfilesSessionsPerProfile(path, profiles, readProfile)
          : fetchAllProfilesAggregatePerProfile(path, profiles, readProfile)
      }
    }

    if (descriptor.authMode === 'oauth') {
      const { body, freshSocket, method, timeoutMs } = opts
      const options = { body, freshSocket, headers: descriptor.headers, method, timeoutMs }

      // The bearer leg is fetchJson, which carries multipart; the cookie leg rides electron.net with
      // JSON headers only, so an upload there fails loudly rather than corrupting the file.
      return requestWithOauthFallback(descriptor.baseUrl, {
        ensureNativeAccessToken: deps.ensureNativeAccessToken,
        requestWithBearer: (bearer: string) =>
          deps.fetchJson(url, null, {
            ...options,
            bearer,
            connectionId,
            rawJsonOverBytes: opts.rawJsonOverBytes,
            remoteBackend: descriptor.mode === 'remote',
            skipEtagCache: opts.skipEtagCache,
            upload: opts.upload
          }),
        requestWithCookie: async () => {
          if (opts.upload) {
            throw new Error('File uploads are not supported against OAuth-gated remote backends yet.')
          }

          return deps.fetchJsonViaOauthSession(url, options)
        }
      })
    }

    return deps.fetchJson(url, descriptor.token, {
      body: opts.body,
      connectionId,
      freshSocket: opts.freshSocket,
      gatewayDescriptor: descriptor.gatewayEndpoint ? descriptor : undefined,
      headers: descriptor.headers,
      method: opts.method,
      rawJsonOverBytes: opts.rawJsonOverBytes,
      // An SSH backend is dialled through a loopback port forward; its descriptor marks it remote.
      remoteBackend: descriptor.mode === 'remote',
      skipEtagCache: opts.skipEtagCache,
      timeoutMs: opts.timeoutMs,
      upload: opts.upload
    })
  }

  return fetchJsonForBackend
}
