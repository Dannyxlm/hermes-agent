import { JSON_RPC_METHOD_NOT_FOUND, JsonRpcGatewayError } from '@hermes/shared'

/** True when a JSON-RPC call failed because the backend predates the method.
 *  The gateway answers -32601 (`tui_gateway/server.py::dispatch`) and the
 *  shared client keeps that code on the error; the message match is only for
 *  errors that lost their frame across the IPC bridge or a wrapped rethrow. */
export function isMissingRpcMethod(error: unknown): boolean {
  const code = error && typeof error === 'object' ? (error as { code?: unknown }).code : undefined

  if (typeof code === 'number') {
    return code === JSON_RPC_METHOD_NOT_FOUND
  }

  const message = error instanceof Error ? error.message : String(error)

  return /method not found|-32601|unknown method|no such method/i.test(message)
}

export function isOutOfSyncRpcParams(error: Error | string): boolean {
  return /out of sync \(different versions\)/i.test(error.toString())
}

const NON_PARAM_GATEWAY_REASONS = new Set([
  'bot_chat_protected',
  'not_found',
  'pending_human_input',
  'permission_denied',
  'profile_mismatch',
  'runtime_draining',
  'runtime_retired',
  'session_busy',
  'storage_unavailable'
])

/** True when a gateway RPC rejected an added parameter (such as `scope` on `inbox.list`)
 *  because the backend predates that schema extension: legacy `tui_gateway` returns `4000`
 *  (`extra_forbidden`) and canonical `AuthorityConnection` returns `4001` (`invalid_params`).
 *  Never matches domain refusals like `permission_denied`, `session_busy`, or `not_found`. */
export function isUnsupportedRpcParamError(error: unknown): boolean {
  const obj = error && typeof error === 'object' ? (error as { code?: unknown; data?: { reason?: unknown } }) : null
  const code = obj?.code
  const reason = typeof obj?.data?.reason === 'string' ? obj.data.reason : ''
  const message = error instanceof Error ? error.message : String(error ?? '')

  if (reason && NON_PARAM_GATEWAY_REASONS.has(reason)) {
    return false
  }

  if (code === 4000) {
    return true
  }

  if (code === 4001) {
    if (reason === 'invalid_params' || /invalid_params|extra_forbidden|extra inputs|unexpected.*field/i.test(message)) {
      return true
    }

    return !/permission_denied|not_found|session_busy|runtime_retired|runtime_draining|storage_unavailable|profile_mismatch/i.test(
      message
    )
  }

  return /invalid_params|extra_forbidden/i.test(message)
}

/** REST twin of isMissingRpcMethod: the route does not exist on this backend.
 *  Matches the backend catch-all ('404: {"detail":"No such API endpoint: …}'),
 *  FastAPI's bare 404 on headless serve — directly, or wrapped as "Error
 *  invoking remote method 'hermes:api': Error: 404: …" through the IPC bridge
 *  — and the Electron JSON-guard ("endpoint is likely missing"). Transient
 *  failures (timeouts, 5xx, connection refused) must NOT match: they are
 *  retryable, not a capability verdict. Only sound for calls where a 404 can
 *  mean nothing else — a route with path params can 404 on a bad id. */
export function isMissingRestEndpoint(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error)

  return (
    /no such api endpoint/i.test(message) ||
    /endpoint is likely missing/i.test(message) ||
    /(?:^\s*|error:\s*)404\b/i.test(message)
  )
}

/** Narrow twin of isMissingRestEndpoint for routes with path params: only a
 *  backend catch-all verdict (or the Electron HTML guard) proves the ROUTE is
 *  absent; a handler's own 404 (unknown session/profile) never matches. Two
 *  catch-alls exist: `hermes dashboard` answers unmatched `/api/*` with
 *  "No such API endpoint", and headless `hermes serve` (what Desktop's SSH
 *  remotes launch) answers every unmatched GET with its fixed "web UI disabled"
 *  body. A bare `{"detail":"Not Found"}` is not a route verdict. */
export function isUnroutedRestPath(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error)

  return (
    /no such api endpoint|endpoint is likely missing/i.test(message) ||
    /(?:^\s*|error:\s*)404:.*headless backend \(hermes serve\): web ui disabled/i.test(message)
  )
}

/** True when the backend refused a request because it owns the profile and the
 *  call is offline-only maintenance (`web_server_sessions.py::_with_session_maintenance`
 *  → HTTP 409 "Exclusive maintenance refused"). The refusal is the steady state
 *  for as long as that gateway runs, so callers treat it as terminal, not
 *  transient. Only the anchored `409: {...}` status marker — bare, or wrapped as
 *  "Error invoking remote method 'hermes:api': Error: 409: …" by the IPC bridge —
 *  counts; a `409` token inside a message body ("Query returned 409 rows", "4096")
 *  never does. */
export function isOfflineMaintenance(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error)

  return /(?:^\s*|error:\s*)409:/i.test(message)
}

/** True when a prompt response raced a backend-side timeout / completion. */
export function isMissingPendingPromptRequest(error: unknown, key: string): boolean {
  const message = error instanceof Error ? error.message : String(error)

  return message.toLowerCase().includes(`no pending ${key.toLowerCase()} request`)
}

/** True when a pre-deferral backend refused a mid-turn model switch (4009).
 *  Current gateways park the pick and answer `scope: "pending"` instead. */
export function isBusySessionModelSwitch(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error)

  return /session busy/i.test(message) && /switching models/i.test(message)
}

interface GatewayRefusalData {
  detail?: unknown
}

/** The human reason of a gateway refusal (`gateway/session_controls.py::_refusal_data`), or ''.
 *  A refusal carries its reason code as the message (`mcp_servers_unavailable`) and what blocked it
 *  as `data.detail` (`did not connect: <server>`); a toast built from the message alone drops it. */
export function gatewayRefusalDetail(error: unknown): string {
  if (!(error instanceof JsonRpcGatewayError)) {
    return ''
  }

  // SAFETY: `error.data` is the gateway's own refusal data; an absent or non-string detail reads as empty.
  const detail = ((error.data ?? {}) as GatewayRefusalData).detail

  return typeof detail === 'string' ? detail : ''
}
