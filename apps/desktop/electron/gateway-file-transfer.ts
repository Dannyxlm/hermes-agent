import type http from 'node:http'

import { joinBackendApiUrl } from './backend-api-url'
import type { RegistryBackendRequestScope } from './connection-config'
import { downloadViaTokenToFile as downloadViaNativeGatewayToFile } from './gateway-download-transport'
import {
  finalizeGatewayDownload,
  type GatewayFileSaveContext,
  type GatewayFileSaveResult
} from './gateway-file-download'
import {
  downloadViaOauthSessionToFile,
  downloadViaTokenToFile,
  type GatewayOauthDownloadDeps
} from './gateway-file-download-transport'
import type { GatewayEndpoint } from './local-gateway'
import { type OauthRestRequestDeps, requestWithOauthFallback } from './oauth-rest-request'

export interface GatewayFileConnection extends RegistryBackendRequestScope {
  backendProfile?: null | string
  headers?: Record<string, string>
  gatewayEndpoint?: GatewayEndpoint
  authMode?: 'oauth' | 'token' | 'native'
  baseUrl: string
  token?: null | string
}

interface GatewayTransferDeps<S> extends GatewayOauthDownloadDeps<S> {
  ensureNativeAccessToken: OauthRestRequestDeps<GatewayFileSaveResult>['ensureNativeAccessToken']
  headersForRemoteRequest: (url: string) => Record<string, string>
}

/** Ordinary file saves and profile archives share a transport decision.
 *  The archive request carries its confirmed destination and owner headers. */
export async function transferGatewayFile<S>(
  connection: GatewayFileConnection,
  requestPath: string,
  context: GatewayFileSaveContext,
  deps: GatewayTransferDeps<S>
): Promise<GatewayFileSaveResult> {
  const url = joinBackendApiUrl(connection.baseUrl, requestPath)
  const remoteHeaders = () =>
    context.profileArchive
      ? { ...deps.headersForRemoteRequest(url), ...connection.headers }
      : deps.headersForRemoteRequest(url)

  if (connection.authMode === 'oauth') {
    return requestWithOauthFallback(connection.baseUrl, {
      ensureNativeAccessToken: deps.ensureNativeAccessToken,
      requestWithBearer: bearer =>
        downloadViaTokenToFile(url, null, context, deps, { bearer, remoteHeaders: remoteHeaders() }),
      requestWithCookie: () =>
        downloadViaOauthSessionToFile(
          url,
          context,
          deps,
          context.profileArchive ? { remoteHeaders: remoteHeaders() } : {}
        )
    })
  }

  // Canonical gateways (including SSH) authenticate with their descriptor.
  // Only ordinary file GETs retry. No one-use grant follows a redirect.
  if (connection.gatewayEndpoint) {
    return downloadViaNativeGatewayToFile(
      url,
      connection.token ?? null,
      context,
      (
        response: http.IncomingMessage,
        _statusCode: number,
        _headers: http.IncomingHttpHeaders,
        transport: { abort: () => void }
      ): Promise<GatewayFileSaveResult> => finalizeGatewayDownload(response, context, transport.abort, deps),
      { gatewayDescriptor: connection }
    )
  }

  return downloadViaTokenToFile(url, connection.token ?? null, context, deps, { remoteHeaders: remoteHeaders() })
}
