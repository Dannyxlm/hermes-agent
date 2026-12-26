import {
  buildAgentRoster,
  type ConnectionAgents,
  type ConnectionRegistry,
  rosterSourceKind
} from './connection-registry'
import {
  buildRegistryProfileRoutes,
  isLocalEnumerationFailure,
  localRouteFallbackProfiles,
  profileRouteConnections,
  undialedSshRouteSeeds
} from './plugin-profile-routes'
import { rosterSourceStatus } from './roster-source-status'

type Source = ConnectionAgents & { needsSignIn?: boolean }

function projectRoster(registry: ConnectionRegistry, sources: Source[]) {
  const primaryConnectionId = registry.primary
  const agents = buildAgentRoster(sources, { primaryConnectionId })
  const roster = {
    agents,
    primaryConnectionId,
    sources: sources.map(({ connection, error, installId, profiles, needsSignIn }) => ({
      connectionId: connection.id,
      label: connection.label,
      kind: connection.kind,
      ...rosterSourceStatus({ profiles, error, needsSignIn, kind: rosterSourceKind(connection) }),
      ...(installId ? { installId } : {})
    }))
  }

  // Route-only seeds let a plugin dial SSH on demand or recover a failed
  // local enumeration. Neither proves an agent belongs in the union.
  const routes = (rawNames: unknown, connectionId?: unknown) => {
    const candidates = Array.isArray(rawNames)
      ? rawNames
          .filter(name => typeof name === 'string')
          .map(name => name.trim())
          .filter(Boolean)
          .slice(0, 256)
      : []
    const allConnections = registry.connections.map(({ id, kind, remoteProfile }) => ({ id, kind, remoteProfile }))
    const connections = profileRouteConnections(allConnections, connectionId)
    const allowedIds = new Set(connections.map(connection => connection.id))
    const scopedAgents = connectionId === undefined ? agents : agents.filter(agent => allowedIds.has(agent.connectionId))
    const local = sources.find(({ connection }) => connection.kind === 'local' && allowedIds.has(connection.id))
    const fallback = local
      ? localRouteFallbackProfiles(scopedAgents, local.connection.id, candidates, isLocalEnumerationFailure(local.error)).map(
          profile => ({ connectionId: local.connection.id, profile })
        )
      : []

    return buildRegistryProfileRoutes({
      agents: [...scopedAgents, ...undialedSshRouteSeeds(scopedAgents, connections), ...fallback],
      primaryConnectionId,
      sources: connections
    })
  }

  return { roster, routes }
}

export interface PreloadedBackendProfiles {
  connectionId: string
  profiles: Array<Record<string, unknown>>
}

export function rosterProfilesFetcher<T>(
  connectionId: string,
  currentProfiles: PreloadedBackendProfiles | null,
  fetchLive: () => Promise<T>
): () => Promise<T | { profiles: Array<Record<string, unknown>> }> {
  const preloaded =
    currentProfiles && currentProfiles.connectionId === connectionId && Array.isArray(currentProfiles.profiles)
      ? currentProfiles.profiles
      : null

  return preloaded ? () => Promise.resolve({ profiles: preloaded }) : fetchLive
}

export function registerRosterIpc(
  ipc: { handle: (channel: string, listener: (event: unknown, ...args: any[]) => unknown) => void },
  readRegistry: () => ConnectionRegistry,
  enumerate: (registry: ConnectionRegistry, currentProfiles?: PreloadedBackendProfiles | null) => Promise<Source[]>
): void {
  // The store returns the same object until a local write or file replacement.
  // Only the revision crosses IPC. Never retain registry contents or poll results.
  const revisions = new WeakMap<ConnectionRegistry, number>()
  let nextRevision = 0

  const normalizePreloaded = (raw: unknown): PreloadedBackendProfiles | null => {
    if (!raw || typeof raw !== 'object') {
      return null
    }

    const candidate = raw as { connectionId?: unknown; profiles?: unknown }
    const connectionId = typeof candidate.connectionId === 'string' ? candidate.connectionId.trim() : ''

    if (!connectionId || !Array.isArray(candidate.profiles)) {
      return null
    }

    return {
      connectionId,
      profiles: candidate.profiles.filter(
        (entry): entry is Record<string, unknown> => Boolean(entry && typeof entry === 'object')
      )
    }
  }

  const read = async (currentProfiles?: PreloadedBackendProfiles | null) => {
    for (let attempt = 0; attempt < 2; attempt++) {
      const registry = readRegistry()
      const sources = await enumerate(registry, attempt === 0 ? currentProfiles : null)

      if (registry === readRegistry()) {
        const revision = revisions.get(registry) ?? ++nextRevision
        revisions.set(registry, revision)

        return { ...projectRoster(registry, sources), revision }
      }
    }
    throw new Error('Connections changed while reading the agent roster')
  }

  ipc.handle('hermes:plugin-profile-routes', async (_event, names, connectionId) => (await read()).routes(names, connectionId))
  ipc.handle('hermes:agents:inventory', async (_event, names, currentProfiles) => {
    const { revision, roster, routes } = await read(normalizePreloaded(currentProfiles))

    return { revision, roster, routes: routes(names) }
  })
  ipc.handle('hermes:agents:roster', async (_event, revision) => {
    // The rich profiles.list RPC separates route selection and union publication.
    if (typeof revision === 'number' && revisions.get(readRegistry()) === revision) {
      return null
    }

    return (await read()).roster
  })
}
