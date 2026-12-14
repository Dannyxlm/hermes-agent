import { LOCAL_CONNECTION_ID } from '@hermes/shared'

export const NEW_CHAT_ROUTE = '/'

export interface SessionRouteOwner {
  connectionId?: null | string
  profile?: null | string
  targetProfile?: null | string
}

export interface ParsedSessionRouteOwner {
  connectionId: string
  profile: string
}

/** The pathname of a router target (strips `?query` and `#hash`). */
export function routePathname(to: string): string {
  const cut = to.search(/[?#]/)

  return cut === -1 ? to : to.slice(0, cut)
}

/** The server-side profile may differ from the name used to dial the socket. */
export function effectiveRouteProfile(owner: SessionRouteOwner | string | null | undefined, fallback = 'default'): string {
  return (typeof owner === 'string' ? owner : owner?.targetProfile ?? owner?.profile ?? fallback).trim() || 'default'
}

export function normalizedRouteOwner(owner?: SessionRouteOwner | null): ParsedSessionRouteOwner | null {
  if (!owner) {
    return null
  }

  const connectionId = owner.connectionId?.trim() || LOCAL_CONNECTION_ID
  const profile = effectiveRouteProfile(owner)

  return { connectionId, profile }
}

export function sessionRouteOwner(search: string): ParsedSessionRouteOwner | null {
  const query = search.startsWith('?') ? search.slice(1) : search

  if (!query) {
    return null
  }

  const params = new URLSearchParams(query)
  const connectionId = params.get('connection')?.trim() || ''
  const profile = params.get('profile')?.trim() || ''

  if (connectionId && connectionId !== LOCAL_CONNECTION_ID) {
    return { connectionId, profile: profile || 'default' }
  }

  if (profile) {
    return { connectionId: LOCAL_CONNECTION_ID, profile }
  }

  return null
}
