import { JsonRpcGatewayError } from '@hermes/shared'

export interface SettledCompatScope {
  epochToken?: string
  gateway?: object | null
  ownerKey?: string
}

const unsupportedGateways = new WeakSet<object>()
const unsupportedOwnerEpochs = new Map<string, string>()

function errorCode(error: unknown): number | undefined {
  if (error instanceof JsonRpcGatewayError) {
    return error.code
  }
  if (error && typeof error === 'object' && 'code' in error && typeof (error as { code?: unknown }).code === 'number') {
    return (error as { code: number }).code
  }

  return undefined
}

function errorData(error: unknown): unknown {
  if (error instanceof JsonRpcGatewayError) {
    return error.data
  }
  if (error && typeof error === 'object' && 'data' in error) {
    return (error as { data?: unknown }).data
  }

  return undefined
}

function errorMessage(error: unknown): string {
  if (error instanceof Error) {
    return error.message
  }
  if (error && typeof error === 'object' && 'message' in error && typeof (error as { message?: unknown }).message === 'string') {
    return (error as { message: string }).message
  }

  return ''
}

/** True when a pre-PR backend rejected the new `settled` RPC parameter at schema admission
 *  (JSON-RPC 4000 `extra_forbidden` / `Extra inputs are not permitted`, or 4001 `invalid_params` on `settled`). */
export function isUnsupportedSettledParamError(error: unknown): boolean {
  const code = errorCode(error)
  const message = errorMessage(error)

  if (code === 4000 || code === -32602) {
    if (!/\bsettled\b/i.test(message)) {
      return false
    }

    return /extra inputs are not permitted|extra_forbidden|unexpected|invalid params/i.test(message)
  }

  if (code === 4001) {
    const data = errorData(error)

    return Boolean(
      data &&
        typeof data === 'object' &&
        'reason' in data &&
        (data as { reason?: unknown }).reason === 'invalid_params' &&
        'fields' in data &&
        Array.isArray((data as { fields?: unknown }).fields) &&
        (data as { fields: unknown[] }).fields.includes('settled')
    )
  }

  return false
}

export function isSettledParamUnsupported(scope: SettledCompatScope): boolean {
  if (scope.gateway && unsupportedGateways.has(scope.gateway)) {
    return true
  }
  if (scope.ownerKey && scope.epochToken) {
    return unsupportedOwnerEpochs.get(scope.ownerKey) === scope.epochToken
  }

  return false
}

export function markSettledParamUnsupported(scope: SettledCompatScope): void {
  if (scope.gateway) {
    unsupportedGateways.add(scope.gateway)
  }
  if (scope.ownerKey && scope.epochToken) {
    unsupportedOwnerEpochs.set(scope.ownerKey, scope.epochToken)
  }
}

export function stripSettledParam<T extends Record<string, unknown>>(params: T): Omit<T, 'settled'> {
  const { settled: _settled, ...rest } = params

  return rest
}

export function buildProjectSessionsQueryParams(
  projectId: string,
  options: { cursor?: null | string; limit: number; paged: boolean; pinnedIds: string[] }
): Record<string, unknown> {
  if (!options.paged) {
    return { project_id: projectId, settled: 'exclude' }
  }

  return {
    limit: options.limit,
    project_id: projectId,
    settled: 'exclude',
    ...(options.cursor ? { cursor: options.cursor } : {}),
    ...(options.pinnedIds.length ? { pinned_ids: options.pinnedIds } : {})
  }
}

/** Send a `projects.tree` / `projects.project_sessions` RPC, retrying once without `settled`
 *  (and latching this gateway/epoch) when talking to a pre-PR backend whose Pydantic model uses
 *  `extra="forbid"`. */
export async function requestWithSettledCompatibility<T, P extends Record<string, unknown>>(
  params: P,
  send: (payload: Record<string, unknown>) => Promise<T>,
  scope: SettledCompatScope = {}
): Promise<T> {
  const hasSettled = 'settled' in params && params.settled !== undefined
  const alreadyUnsupported = hasSettled && isSettledParamUnsupported(scope)
  const initialParams = alreadyUnsupported ? stripSettledParam(params) : params

  try {
    return await send(initialParams)
  } catch (error) {
    if (!alreadyUnsupported && hasSettled && isUnsupportedSettledParamError(error)) {
      markSettledParamUnsupported(scope)

      return send(stripSettledParam(params))
    }

    throw error
  }
}

export function resetProjectSettledCompatForTests(): void {
  unsupportedOwnerEpochs.clear()
}
