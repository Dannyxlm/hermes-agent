import { PROFILE_EXPORT_TIMEOUT_MS } from '../../shared/src/desktop-wait-budgets'
import { isExactProfileExportPath } from '../../shared/src/profile-archive-path'

import { readJsonErrorBody, readStatusCode } from './api-transport'
import type { RegistryBackendRequestScope } from './connection-config'
import { DESKTOP_PROFILE_NAME_RE, type DesktopProfileRoute, requireDesktopProfileRoute } from './desktop-profile'
import {
  type GatewayFileBackendDeps,
  type GatewayFileSaveContext,
  type GatewayFileSaveDeps,
  type GatewayFileSaveResult,
  resolveGatewayFileBackend
} from './gateway-file-download'

interface ProfileArchiveRequest extends DesktopProfileRoute {
  desktopJson: string
  title: string
}

interface ProfileArchiveDeps<T> extends GatewayFileBackendDeps<T>, GatewayFileSaveDeps {
  postLocal: (
    connection: T,
    path: string,
    options: {
      method: 'POST'
      timeoutMs: number
      body: { output: string; extra_files: Record<string, string> }
    }
  ) => Promise<{ ok: boolean; archive: string }>
  download: (connection: T, path: string, context: GatewayFileSaveContext) => Promise<GatewayFileSaveResult>
}

/** A missing profile is a real failure even when the server answers 404.
 *  Only the standard missing-route response signals an older gateway. */
function unsupportedArchiveRoute(error: unknown): boolean {
  const status = readStatusCode(error)
  const detail = readJsonErrorBody(error)?.detail

  return status === 405 || (status === 404 && (!detail || String(detail).trim().toLowerCase() === 'not found'))
}

/** Bind the gateway before the dialog. Only the local gateway can write the chosen path.
 *  A shared gateway serves the selected profile, an isolated SSH route may use an alias. */
export async function saveProfileArchive<T extends RegistryBackendRequestScope & { backendProfile?: string | null }>(
  request: ProfileArchiveRequest,
  deps: ProfileArchiveDeps<T>
): Promise<GatewayFileSaveResult> {
  const route = requireDesktopProfileRoute(request)
  if (typeof request.desktopJson !== 'string' || typeof request.title !== 'string') {
    throw new Error('Invalid profile archive request.')
  }

  const { connection } = await resolveGatewayFileBackend(route, deps)
  const local = connection.mode === 'local'
  if (!local && connection.mode !== 'remote') {
    throw new Error('Unknown profile archive backend.')
  }
  const name =
    local || connection.sharedRemote || connection.sharedPrimary
      ? route.profile
      : connection.remoteProfile || connection.backendProfile || route.profile
  if (!DESKTOP_PROFILE_NAME_RE.test(name)) {
    throw new Error('Invalid backend profile name.')
  }

  const filename = `${route.profile}.tar.gz`
  const result = await deps.showSaveDialog({
    title: request.title,
    defaultPath: filename,
    filters: [{ name: 'Hermes profile', extensions: ['tar.gz', 'tgz'] }],
    properties: ['createDirectory', 'showOverwriteConfirmation']
  })
  if (result.canceled || !result.filePath) {
    return { canceled: true, saved: false }
  }

  const path = `/api/profiles/${encodeURIComponent(name)}/export`
  const extra_files = { 'desktop.json': request.desktopJson }
  // Keep the same-volume move for ordinary local saves. Stream every other
  // name to the exact confirmed path, even when the gateway is on this Mac.
  if (local && isExactProfileExportPath(result.filePath)) {
    const saved = await deps.postLocal(connection, path, {
      method: 'POST',
      timeoutMs: PROFILE_EXPORT_TIMEOUT_MS,
      body: { output: result.filePath, extra_files }
    })
    if (!saved?.ok || !saved.archive) {
      throw new Error('Profile export failed.')
    }

    return { saved: true, path: saved.archive }
  }

  try {
    return await deps.download(connection, path + '/download', {
      suggested: filename,
      fallbackName: filename,
      profileArchive: { destination: result.filePath, body: JSON.stringify({ extra_files }) }
    })
  } catch (error) {
    if (unsupportedArchiveRoute(error)) {
      return { saved: false, unsupported: true }
    }
    throw error
  }
}
