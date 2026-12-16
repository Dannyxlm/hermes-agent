import { useStore } from '@nanostores/react'
import { useEffect, useRef, useState } from 'react'

import { documentIsActivelyViewed } from '@/app/contrib/hooks/window-actively-viewed'
import { agentSidebarKey, type AgentSidebarOwner } from '@/store/agent-sidebar-preferences'
import { changeNoticeOwnerKey, normalizeChangeConnectionId } from '@/store/change-notice-keys'
import {
  $projectsChangeTick,
  $sessionsChangeTick,
  type ProjectsChangeNotice,
  projectsChangeNoticeForTick,
  type SessionsChangeNotice,
  sessionsChangeNoticeForTick
} from '@/store/live-sync'
import { observePortalBackendSessionsSupport } from '@/store/portal-projects'
import { syncPortalAgentProjects } from '@/store/portal-projects-sync'
import { $projects } from '@/store/projects'
import { $sidebarLoading } from '@/store/sidebar-loading'

import { agentKey, agentOwner } from '../use-simplified-agents'

const LIVE_TICK_COALESCE_MS = 800
const BACKGROUND_OWNERS_PER_GATEWAY = 2

export interface PortalSyncAgentRef {
  connectionId: null | string
  profile: string
  targetProfile?: string
}

/** Bounded owner-only accumulator for Portal project syncs. Steady-state chat
 *  deltas (`treeChanged: false, fullRefresh: false`) add nothing here, so a
 *  mounted sidebar never retains changed row IDs across quiet hours. */
export interface PortalProjectSyncQueue {
  owners: Set<string>
  unscoped: boolean
  unscopedConnections: Set<null | string>
}

export function createPortalProjectSyncQueue(): PortalProjectSyncQueue {
  return { owners: new Set(), unscoped: false, unscopedConnections: new Set() }
}

/** Record only the `(connectionId, profile)` owners whose project tree could have
 *  changed from a `sessions.changed` notice. Returns true when any owner was dirtied. */
export function recordSessionsNoticeForPortalSync(
  queue: PortalProjectSyncQueue,
  notice: SessionsChangeNotice
): boolean {
  if (notice.connectionId === null && notice.profiles === null) {
    queue.unscoped = true

    return true
  }

  if (notice.profiles === null || !notice.changes) {
    queue.unscopedConnections.add(notice.connectionId)

    return true
  }

  let added = false

  for (const change of notice.changes) {
    // Cursor discovery runs asynchronously in the sidebar, after this tick.
    if (!change.cursor && !change.fullRefresh && !change.treeChanged) {
      continue
    }

    queue.owners.add(changeNoticeOwnerKey(notice.connectionId, change.profile))
    added = true
  }

  return added
}

/** Record only the `(connectionId, profile)` owners affected by a `projects.changed` notice. */
export function recordProjectsNoticeForPortalSync(
  queue: PortalProjectSyncQueue,
  notice: ProjectsChangeNotice
): boolean {
  if (notice.connectionId === null && notice.profiles === null) {
    queue.unscoped = true

    return true
  }

  if (notice.profiles === null) {
    queue.unscopedConnections.add(notice.connectionId)

    return true
  }

  let added = false

  for (const profile of notice.profiles) {
    queue.owners.add(changeNoticeOwnerKey(notice.connectionId, profile))
    added = true
  }

  return added
}

/** Pick the visible Portal sidebar agent owners that actually need a backend
 *  `projects.list` + `projects.tree` sync for accumulated dirty owners. */
export function selectPortalOwnersForSyncQueue(
  agents: readonly PortalSyncAgentRef[],
  queue: PortalProjectSyncQueue
): AgentSidebarOwner[] {
  const seen = new Set<string>()
  const targets: AgentSidebarOwner[] = []

  for (const agent of agents) {
    const owner = agentOwner(agent)
    const key = agentSidebarKey(owner)

    if (seen.has(key)) {
      continue
    }

    const normConn = normalizeChangeConnectionId(owner.connectionId)
    const ownerKey = changeNoticeOwnerKey(owner.connectionId, owner.profile)
    const needsSync = queue.unscoped || queue.unscopedConnections.has(normConn) || queue.owners.has(ownerKey)

    if (needsSync) {
      seen.add(key)
      targets.push(owner)
    }
  }

  return targets
}

/** Each owner requests both projects.list and projects.tree. Limit only
 *  background refreshes, independently per source, across roster changes. */
function createPortalRefreshQueue() {
  let open = false
  let selected = ''
  let scheduled = new Set<string>()
  let visible = new Set<string>()
  const pending = new Map<string, AgentSidebarOwner>()
  const running = new Map<string, Set<string>>()

  const drain = () => {
    if (!open || !documentIsActivelyViewed()) {
      return
    }

    for (const [key, owner] of pending) {
      const source = owner.connectionId || 'local'
      const active = running.get(source) ?? new Set<string>()
      const background = active.size - Number(active.has(selected))
      if (active.has(key) || (key !== selected && ($sidebarLoading.get() || background >= BACKGROUND_OWNERS_PER_GATEWAY))) {
        continue
      }

      pending.delete(key)
      active.add(key)
      running.set(source, active)
      const done = () => {
        if (running.get(source) !== active) {
          return
        }
        active.delete(key)
        if (!active.size) {
          running.delete(source)
        }
        drain()
      }
      void syncPortalAgentProjects(owner).then(done, done)
    }
  }

  return {
    connect() {
      open = true
      window.addEventListener('focus', drain)
      document.addEventListener('visibilitychange', drain)
      const stop = $sidebarLoading.listen(drain)

      return () => {
        open = false
        window.removeEventListener('focus', drain)
        document.removeEventListener('visibilitychange', drain)
        stop()
        running.clear()
        scheduled.clear()
        visible.clear()
        pending.clear()
      }
    },
    select(owner: AgentSidebarOwner) {
      const key = agentSidebarKey(owner)
      // The active project's separate list reader also publishes $projects
      // for this notice. Its echo must not start a second Portal refresh.
      if (key === selected && scheduled.has(key) && visible.has(key)) {
        return
      }
      selected = key
      if (!running.get(owner.connectionId || 'local')?.has(key)) {
        pending.set(key, owner)
      }
      drain()
    },
    roster(agents: readonly PortalSyncAgentRef[]) {
      const next = new Set<string>()
      for (const agent of agents) {
        const owner = agentOwner(agent)
        const key = agentSidebarKey(owner)
        if (key !== selected && !next.has(key) && (!visible.has(key) || pending.has(key))) {
          pending.set(key, owner)
        }
        next.add(key)
      }
      for (const key of pending.keys()) {
        if (!next.has(key)) {
          pending.delete(key)
        }
      }
      visible = next
      drain()
    },
    scheduled(owners: AgentSidebarOwner[]) {
      scheduled = new Set(owners.map(agentSidebarKey))
    },
    changed(owners: AgentSidebarOwner[]) {
      scheduled.clear()
      // A notice that arrived during an older read must get one fresh pass
      // after it finishes. Joining the older promise loses the new revision.
      for (const owner of owners) {
        pending.set(agentSidebarKey(owner), owner)
      }
      drain()
    }
  }
}

/** Sync backend `projects.db` records into `$portalAgentProjects` for every visible agent and
 *  re-sync on coalesced live `sessions.changed` / `projects.changed` ticks — scoped to ONLY
 *  the affected `(connectionId, profile)` owners when S5 metadata is present. */
export function useSyncPortalBackendProjects(
  gatewayState: string,
  agents: readonly PortalSyncAgentRef[],
  sessionsByAgent: ReadonlyMap<string, readonly { project_id?: null | string }[]>,
  activeConnection: null | string,
  activeProfile: string
) {
  const activeBackendProjects = useStore($projects)
  const [refresh] = useState(createPortalRefreshQueue)
  const agentsRef = useRef(agents)
  agentsRef.current = agents

  useEffect(() => {
    if (gatewayState === 'open') {
      return refresh.connect()
    }
  }, [gatewayState, refresh])

  useEffect(() => {
    for (const agent of agents) {
      const owner = agentOwner(agent)
      const rows = sessionsByAgent.get(agentKey(agent as Parameters<typeof agentKey>[0]))

      if (rows && rows.length > 0) {
        observePortalBackendSessionsSupport(owner, rows)
      }
    }
  }, [agents, sessionsByAgent])

  useEffect(() => {
    if (gatewayState !== 'open') {
      return
    }

    // A selection always bypasses the background limit.
    refresh.select({ connectionId: activeConnection, profile: activeProfile || 'default' })
  }, [activeBackendProjects, activeConnection, activeProfile, gatewayState, refresh])

  useEffect(() => {
    if (gatewayState === 'open') {
      refresh.roster(agents)
    }
  }, [agents, gatewayState, refresh])

  useEffect(() => {
    if (gatewayState !== 'open') {
      return
    }

    let timer: null | number = null
    let pendingQueue = createPortalProjectSyncQueue()

    const flush = () => {
      timer = null
      const queue = pendingQueue
      pendingQueue = createPortalProjectSyncQueue()

      refresh.changed(selectPortalOwnersForSyncQueue(agentsRef.current, queue))
    }

    const schedule = () => {
      const owners = selectPortalOwnersForSyncQueue(agentsRef.current, pendingQueue)
      if (!owners.length) {
        return
      }
      refresh.scheduled(owners)
      if (timer === null) {
        timer = window.setTimeout(flush, LIVE_TICK_COALESCE_MS)
      }
    }

    const unsubSessions = $sessionsChangeTick.listen(tick => {
      if (tick <= 0) {
        return
      }

      if (recordSessionsNoticeForPortalSync(pendingQueue, sessionsChangeNoticeForTick(tick))) {
        schedule()
      }
    })

    const unsubProjects = $projectsChangeTick.listen(tick => {
      if (tick <= 0) {
        return
      }

      if (recordProjectsNoticeForPortalSync(pendingQueue, projectsChangeNoticeForTick(tick))) {
        schedule()
      }
    })

    return () => {
      unsubSessions()
      unsubProjects()

      if (timer !== null) {
        window.clearTimeout(timer)
      }
    }
  }, [gatewayState, refresh])
}
