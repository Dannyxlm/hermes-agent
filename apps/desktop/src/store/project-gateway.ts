import type { HermesGateway } from '@/hermes'

import { activeGateway, activeGatewayConnectionId, ensureActiveGatewayOpen, isActivePrimary } from './gateway'
import { $activeGatewayProfile, $profiles, $profileScope, ALL_PROFILES, normalizeProfileKey } from './profile'

// Issue a request on whichever gateway is currently active, reconnecting once
// if the socket dropped. Projects are per-profile, so they intentionally follow
// the active gateway just like the session list does.
async function openActiveGateway(): Promise<HermesGateway> {
  let gateway = activeGateway()

  if (!gateway || gateway.connectionState !== 'open') {
    gateway = await ensureActiveGatewayOpen()
  }

  if (!gateway) {
    throw new Error('Hermes gateway is not connected')
  }

  return gateway
}

export async function gatewayRequest<T>(method: string, params: Record<string, unknown> = {}): Promise<T> {
  return (await openActiveGateway()).request<T>(method, params)
}

export function viewingAllProfiles(): boolean {
  return $profileScope.get() === ALL_PROFILES && $profiles.get().length > 1
}

export function projectProfile(): null | string {
  const profile = normalizeProfileKey($activeGatewayProfile.get())

  return viewingAllProfiles() || profile === ALL_PROFILES ? null : profile
}

// All profiles filters the sidebar. Writes still belong to the live gateway profile.
export function writableProjectProfile(): string {
  const profile = normalizeProfileKey($activeGatewayProfile.get())

  if (!profile || profile === ALL_PROFILES) {
    throw new Error('Projects are unavailable while viewing all profiles')
  }

  return profile
}

export function projectParams(
  params: Record<string, unknown> = {},
  profile: null | string = projectProfile()
): Record<string, unknown> {
  if (!profile) {
    throw new Error('Projects are unavailable while viewing all profiles')
  }

  return { ...params, profile }
}

export async function gatewayRequestOn<T>(
  gateway: HermesGateway,
  method: string,
  params: Record<string, unknown> = {}
): Promise<T> {
  return gateway.request<T>(method, params)
}

export function isRetryableProjectTreeReadError(error: unknown): boolean {
  const message = error instanceof Error ? error.message : String(error ?? '')

  return message.includes('request timed out') || message.includes('gateway connection closed')
}

export interface ProjectRowOwner {
  connectionId: null | string
  // `local` served as an active registry SECONDARY: its bare rows would
  // resolve to the window primary, so they need the owner tag.
  stampLocal: boolean
}

export interface ActiveProjectsContext extends ProjectRowOwner {
  gateway: HermesGateway
  profile: string
}

export function projectRowOwner(): ProjectRowOwner {
  const connectionId = activeGatewayConnectionId()

  return { connectionId, stampLocal: connectionId === 'local' && !isActivePrimary() }
}

export function stillOnProjectsContext(context: ActiveProjectsContext): boolean {
  return stillOnWritableProjectOwner(context) && projectProfile() === context.profile
}

// Writes follow the selected gateway/profile even if the sidebar is showing
// All profiles. That filter changes the view, not the destination.
export function stillOnWritableProjectOwner(context: Omit<ActiveProjectsContext, 'stampLocal'>): boolean {
  return (
    activeGateway() === context.gateway &&
    normalizeProfileKey($activeGatewayProfile.get()) === context.profile &&
    activeGatewayConnectionId() === context.connectionId
  )
}

export async function activeProjectsContext(profile = projectProfile()): Promise<ActiveProjectsContext> {
  const { connectionId, stampLocal } = projectRowOwner()

  if (!profile || profile === ALL_PROFILES) {
    throw new Error('Projects are unavailable while viewing all profiles')
  }

  const gateway = await openActiveGateway()

  if (!stillOnWritableProjectOwner({ connectionId, gateway, profile })) {
    throw new Error('Active Hermes profile changed while connecting')
  }

  return { connectionId, gateway, profile, stampLocal }
}
