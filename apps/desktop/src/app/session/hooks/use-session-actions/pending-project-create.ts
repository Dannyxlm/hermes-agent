import { randomUuid } from '@hermes/shared'

import type { PendingTabRecovery } from '@/app/chat/pending-session-recovery'
import type { WorkspaceMode } from '@/contrib/types'
import type { SessionCreateResponse } from '@/hermes'
import { agentSidebarKey, type AgentSidebarOwner } from '@/store/agent-sidebar-preferences'
import { activeGatewayConnectionId } from '@/store/gateway'
import {
  $pendingPortalProjectForNewChat,
  $portalProjectBackendSupport,
  clearPendingPortalProjectNewChat,
  moveSessionToPortalProject,
  type PendingPortalProjectNewChat,
  recordPortalBackendProjectSupport
} from '@/store/portal-projects'
import { patchLoadedSessionProjectId, syncPortalAgentProjects } from '@/store/portal-projects-sync'
import type { AgentProfileRoute } from '@/store/profile'

import { createGatewaySession, desktopSessionCreateParams, type DroppableCreateField } from './session-create-request'

type RequestGateway = <T = unknown>(method: string, params?: Record<string, unknown>, timeoutMs?: number) => Promise<T>

export interface PreparedPendingProjectCreate {
  pending: (Pick<PendingPortalProjectNewChat, 'projectId' | 'owner'> & { id?: number }) | null
  sendOwner: AgentSidebarOwner
  requestedProjectId?: string
  droppedByOlderBackend: boolean
}

export function preparePendingProjectForCreate(
  capturedRoute: AgentProfileRoute | null,
  capturedProfile: string | undefined,
  connectionId: string | null = activeGatewayConnectionId()
): PreparedPendingProjectCreate {
  const sendOwner: AgentSidebarOwner = {
    connectionId: capturedRoute?.connectionId ?? connectionId ?? null,
    profile: capturedRoute?.targetProfile || capturedRoute?.profile || capturedProfile || 'default'
  }

  const pending = $pendingPortalProjectForNewChat.get()
  const matches = pending !== null && agentSidebarKey(pending.owner) === agentSidebarKey(sendOwner)

  if (!matches) {
    return { droppedByOlderBackend: false, pending: null, sendOwner }
  }

  const supported = $portalProjectBackendSupport.get()[agentSidebarKey(sendOwner)]
  const requestedProjectId = pending.backend !== false && supported !== false ? pending.projectId : undefined

  return { droppedByOlderBackend: false, pending, requestedProjectId, sendOwner }
}

/** A tab owns the click immediately. Main's next Send and the Portal's
 *  fallback must not file another chat into the tab's project during dial. */
export function claimPendingProjectForTile(
  route: AgentProfileRoute | null, profile: string, connectionId: string | null
): PreparedPendingProjectCreate | null {
  const prepared = preparePendingProjectForCreate(route, profile, connectionId)
  const pending = prepared.pending
  if (!pending || pending.id === undefined) {
    return null
  }

  clearPendingPortalProjectNewChat(pending.id)

  // Keep only the frozen filing, never the global click id or the sidebar's full baseline.
  return { ...prepared, pending: { owner: pending.owner, projectId: pending.projectId } }
}

export function handlePendingProjectCreateFieldDropped(
  prepared: PreparedPendingProjectCreate,
  field: DroppableCreateField
): void {
  if (field === 'project_id') {
    prepared.droppedByOlderBackend = true
    recordPortalBackendProjectSupport(prepared.sendOwner, false)
  }
}

/** Use the project claimed at click time, even if profile activation failed
 *  before it could return params and another New chat is now armed. */
export async function buildNewSessionTileCreate(
  cwd: string,
  capturedRoute: AgentProfileRoute | null,
  capturedProfile: string | undefined,
  options: {
    explicitCwd: boolean
    legacyProfileIntent: boolean
    pendingProject: PreparedPendingProjectCreate | null
    workspaceMode: WorkspaceMode
  }
): Promise<Record<string, unknown>> {
  const { explicitCwd, legacyProfileIntent, pendingProject, workspaceMode } = options

  return {
    ...(await desktopSessionCreateParams(
      cwd, capturedRoute, capturedProfile, legacyProfileIntent, workspaceMode !== 'bots', { explicitCwd }
    )),
    ...(pendingProject?.requestedProjectId ? { project_id: pendingProject.requestedProjectId } : {}),
    request_id: randomUuid()
  }
}

/** A reloaded tab has no right to clear a freshly armed project, even if
 *  this window reused the old in-memory project click counter. */
export function restoredProjectCreate(tab: PendingTabRecovery): PreparedPendingProjectCreate | null {
  if (!tab.projectId) {
    return null
  }

  // During profile activation the captured socket may still serve the previous
  // host. A local project stays in the original profile's local sidebar.
  const sendOwner = {
    connectionId: tab.projectOwnerIsLocal ? null : tab.connectionId,
    profile: String(tab.params.profile)
  }

  return {
    droppedByOlderBackend: false,
    pending: { owner: sendOwner, projectId: tab.projectId },
    requestedProjectId: typeof tab.params.project_id === 'string' ? tab.params.project_id : undefined,
    sendOwner
  }
}

/** Preserve local filing if the backend predates the project_id create field. */
export function createNewSessionTile(
  capturedRoute: AgentProfileRoute | null,
  params: Record<string, unknown>,
  requestGateway: RequestGateway,
  pendingProject: PreparedPendingProjectCreate | null
): Promise<SessionCreateResponse> {
  return pendingProject
    ? createGatewaySessionForSend(capturedRoute, params, requestGateway, pendingProject)
    : createGatewaySession(capturedRoute, params, requestGateway)
}

export async function buildSendSessionCreate(
  cwd: string,
  capturedRoute: AgentProfileRoute | null,
  capturedProfile: string | undefined,
  legacyProfileIntent: boolean,
  requestId: string
): Promise<{ params: Record<string, unknown>; pendingProject: PreparedPendingProjectCreate }> {
  const pendingProject = preparePendingProjectForCreate(
    capturedRoute, capturedProfile, legacyProfileIntent ? null : activeGatewayConnectionId()
  )
  const base = await desktopSessionCreateParams(cwd, capturedRoute, capturedProfile, legacyProfileIntent)

  const params: Record<string, unknown> = {
    ...base,
    ...(pendingProject.requestedProjectId ? { project_id: pendingProject.requestedProjectId } : {}),
    request_id: requestId
  }

  return { params, pendingProject }
}

export function createGatewaySessionForSend(
  capturedRoute: AgentProfileRoute | null,
  params: Record<string, unknown>,
  requestGateway: RequestGateway,
  pendingProject: PreparedPendingProjectCreate
): Promise<SessionCreateResponse> {
  return createGatewaySession(capturedRoute, params, requestGateway, {
    onFieldDropped: field => handlePendingProjectCreateFieldDropped(pendingProject, field)
  })
}

export function settlePendingProjectAfterCreate(
  prepared: PreparedPendingProjectCreate | null,
  stored: string
): void {
  if (!prepared?.pending) {
    return
  }

  // Only main's Send still owns a global arm. A tab consumed its own when opened.
  if (prepared.pending.id !== undefined) {
    clearPendingPortalProjectNewChat(prepared.pending.id)
  }

  if (prepared.requestedProjectId && !prepared.droppedByOlderBackend) {
    patchLoadedSessionProjectId(prepared.sendOwner, stored, prepared.requestedProjectId)
    void syncPortalAgentProjects(prepared.sendOwner)

    return
  }

  moveSessionToPortalProject(prepared.pending.owner, stored, prepared.pending.projectId)
}
