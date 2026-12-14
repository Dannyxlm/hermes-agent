import { browserPageBasePath } from '@/lib/browser-settings'
import { initialGatewayProfile, isBrowserHostedDesktop } from '@/lib/platform'

import type { SessionOwnerScope } from './session-request-router'

// A stored id is local to its gateway and effective backend profile. Keep
// local, untagged default drafts readable without assigning a legacy draft to
// another device. Only renderer storage keys use this prefix, never an RPC.
const OWNED = '__draft_owner__:'

const page = () => isBrowserHostedDesktop() ? browserPageBasePath() || '/' : ''

// Older ambient connections can supply a URL instead of a registry id.
// It is never suitable for a persistent key or a connection pin.
const registryId = (id: string | null | undefined) => id && !id.includes('://') ? id.trim() || null : null

interface DraftAddress {
  sessionId: string
  owner?: { connectionId: string | null; profile: string }
}

export function draftStorageKey(sessionId: string, owner?: SessionOwnerScope, ambientId?: string | null): string {
  const host = page()
  const connectionId = registryId(owner && typeof owner === 'object' ? owner.connectionId : ambientId)
  const profile = (typeof owner === 'string' ? owner : owner?.targetProfile?.trim() || owner?.profile)?.trim() ||
    initialGatewayProfile()

  return !host && !connectionId && profile === 'default'
    ? sessionId
    : OWNED + JSON.stringify([host, connectionId, profile, sessionId])
}

/** A key outside this Webapp mount cannot supply a session or an owner to a recovery read. */
export function draftAddress(key: string): DraftAddress | null {
  if (!key.startsWith(OWNED)) {
    return { sessionId: key }
  }

  try {
    const parts: unknown = JSON.parse(key.slice(OWNED.length))

    if (!Array.isArray(parts) || parts.length !== 4) {
      return null
    }

    const [host, connectionId, profile, sessionId] = parts

    if (host !== page() ||
        (connectionId !== null && (typeof connectionId !== 'string' || registryId(connectionId) !== connectionId)) ||
        typeof profile !== 'string' || !profile.trim() || typeof sessionId !== 'string' || !sessionId ||
        sessionId.startsWith(OWNED)) {
      return null
    }

    return { sessionId, owner: { connectionId, profile } }
  } catch {
    return null
  }
}
