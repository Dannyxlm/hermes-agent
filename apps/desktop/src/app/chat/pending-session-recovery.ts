import { browserPageBasePath } from '@/lib/browser-settings'
import { isTileDraftScope } from '@/store/composer'

import type { DraftPlacement } from './pending-session-tile'

// One window's unfinished creates only. Text and submission ids already live
// in the composer stash / outbox. Never duplicate them or serialize files,
// runtime handles or an unbounded set of gateway parameters here.
// sessionStorage is shared across installs under the same origin and tab.
// A page at /beta must never recover or retire a request made under /alpha.
const storageKey = () => `hermes.desktop.pendingSessionTabs.v1:${browserPageBasePath() || '/'}`
const CREATE_FIELDS = new Set([
  'request_id',
  'source',
  'cols',
  'profile',
  'cwd',
  'cwd_explicit',
  'model',
  'provider',
  'reasoning_effort',
  'fast',
  'service_tier',
  'project_id'
])

export interface PendingTabRecovery extends DraftPlacement {
  /** Profile activation still pending. No create was sent on this source. */
  activating?: 'legacy' | 'selected'
  connectionId: string | null
  key: string
  listed: boolean
  params: Record<string, unknown>
  projectId?: string
  projectOwnerIsLocal?: true
}

function validPlacement(tab: PendingTabRecovery) {
  return (
    typeof tab.listed === 'boolean' &&
    typeof tab.generic === 'boolean' &&
    (tab.anchor === undefined || typeof tab.anchor === 'string') &&
    (tab.before == null || typeof tab.before === 'string') &&
    ['center', 'left', 'right', 'top', 'bottom'].includes(tab.dir) &&
    (tab.scope?.workspaceMode === 'sessions' || tab.scope?.workspaceMode === 'bots')
  )
}

function validOwner(tab: PendingTabRecovery) {
  const route = tab.scope.ownerRoute

  if (tab.activating !== undefined && (route || !['legacy', 'selected'].includes(tab.activating))) {
    return false
  }

  return (
    (tab.connectionId === null || typeof tab.connectionId === 'string') &&
    typeof tab.profile === 'string' &&
    !!tab.profile &&
    (route === undefined ||
      (route &&
        typeof route.profile === 'string' &&
        !!route.profile &&
        !!route.connectionId &&
        route.connectionId === tab.connectionId &&
        (route.targetProfile === undefined || typeof route.targetProfile === 'string')))
  )
}

function validRequest(tab: PendingTabRecovery) {
  const route = tab.scope.ownerRoute

  return (
    typeof tab.cwd === 'string' &&
    (tab.params?.cwd ?? '') === tab.cwd &&
    typeof tab.params?.request_id === 'string' &&
    !!tab.params.request_id &&
    tab.params.profile === (route?.targetProfile || route?.profile || tab.profile) &&
    (tab.projectId === undefined || typeof tab.projectId === 'string') &&
    (tab.projectOwnerIsLocal === undefined || (tab.projectOwnerIsLocal === true && !route && !!tab.projectId)) &&
    (tab.params.project_id === undefined || tab.params.project_id === tab.projectId) &&
    Object.entries(tab.params).every(
      ([field, value]) => CREATE_FIELDS.has(field) && ['boolean', 'number', 'string'].includes(typeof value)
    )
  )
}

function valid(tab: PendingTabRecovery) {
  return (
    typeof tab?.key === 'string' &&
    isTileDraftScope(tab.key) &&
    validPlacement(tab) &&
    validOwner(tab) &&
    validRequest(tab)
  )
}

export function interruptedSessionTabs(): PendingTabRecovery[] {
  try {
    const records = JSON.parse(window.sessionStorage.getItem(storageKey()) || '[]')

    return Array.isArray(records) ? records.filter(valid) : []
  } catch {
    return []
  }
}

/** Keep the original request before dial and pin the source once activation
 *  completes. A later retry is always user initiated. */
export function rememberPendingTab(key: string, record?: PendingTabRecovery) {
  try {
    const records = interruptedSessionTabs().filter(tab => tab.key !== key)

    if (record && valid(record)) {
      records.push(record)
    }

    if (records.length) {
      window.sessionStorage.setItem(storageKey(), JSON.stringify(records))
    } else {
      window.sessionStorage.removeItem(storageKey())
    }
  } catch {
    // Storage can be blocked in private windows. The live draft still works.
  }
}
