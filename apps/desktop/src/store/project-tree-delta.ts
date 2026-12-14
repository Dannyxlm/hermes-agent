/** In-place single-row delta patchers and eviction/count reconciliation for
 *  `$projectTree` (HADESK-357), sibling to `portal-project-delta.ts`. */
import type { SidebarProjectTree } from '@/app/chat/sidebar/projects/workspace-groups'
import type { SessionInfo } from '@/hermes'
import {
  changeNoticeConnectionMatches,
  normalizeChangeProfile
} from '@/store/change-notice-keys'
import { updateProjectTreeForOwner } from '@/store/projects'
import { sessionMatchesStoredId } from '@/store/session'

const DEFAULT_PROJECT_PREVIEW_CAP = 5

function recencyOf(row: SessionInfo): number {
  return Number(row.last_active || row.started_at || 0)
}

function finiteNum(value: null | number | undefined): number {
  const parsed = Number(value || 0)

  return Number.isFinite(parsed) ? parsed : 0
}

function rowTokens(row: Pick<SessionInfo, 'input_tokens' | 'output_tokens'>): number {
  return finiteNum(row.input_tokens) + finiteNum(row.output_tokens)
}

function rowCostUsd(row: Pick<SessionInfo, 'actual_cost_usd' | 'estimated_cost_usd'>): number {
  const actual = finiteNum(row.actual_cost_usd)

  return actual || finiteNum(row.estimated_cost_usd)
}

// Either row can be newer after compression. A delete may carry only the id.
function matchesProjectRow(row: SessionInfo, target: SessionInfo | string): boolean {
  return typeof target === 'string'
    ? sessionMatchesStoredId(row, target)
    : sessionMatchesStoredId(row, target.id) || sessionMatchesStoredId(target, row.id)
}

function findCachedProjectRow(
  project: SidebarProjectTree,
  owner: { connectionId: null | string; profile: string },
  target: SessionInfo | string
): SessionInfo | undefined {
  const matches = (row: SessionInfo) => matchesProjectRow(row, target) && rowMatchesOwner(row, owner)
  const fromPreview = project.previewSessions?.find(matches)

  if (fromPreview) {
    return fromPreview
  }

  const fromShelf = project.shelfSessions?.find(matches)

  if (fromShelf) {
    return fromShelf
  }

  for (const repo of project.repos) {
    for (const group of repo.groups) {
      const hit = group.sessions.find(matches)

      if (hit) {
        return hit
      }
    }
  }

  return undefined
}

function hasFiniteTotals(project: SidebarProjectTree): boolean {
  return (
    (typeof project.totalTokens === 'number' && Number.isFinite(project.totalTokens)) ||
    (typeof project.totalCostUsd === 'number' && Number.isFinite(project.totalCostUsd))
  )
}

function applyProjectTotalsDelta(
  project: SidebarProjectTree,
  previousRow: SessionInfo | undefined,
  nextRow: SessionInfo | undefined,
  nextProjectCount?: number
): { totalCostUsd?: number; totalTokens?: number } {
  const out: { totalCostUsd?: number; totalTokens?: number } = {}
  const hasTokens = typeof project.totalTokens === 'number' && Number.isFinite(project.totalTokens)
  const hasCost = typeof project.totalCostUsd === 'number' && Number.isFinite(project.totalCostUsd)

  if (nextProjectCount === 0) {
    if (hasTokens) {
      out.totalTokens = 0
    }

    if (hasCost) {
      out.totalCostUsd = 0
    }

    return out
  }

  if (!previousRow) {
    return out
  }

  if (hasTokens) {
    const nextTokens = nextRow ? rowTokens(nextRow) : 0
    out.totalTokens = Math.max(0, project.totalTokens! + (nextTokens - rowTokens(previousRow)))
  }

  if (hasCost) {
    const nextCost = nextRow ? rowCostUsd(nextRow) : 0
    out.totalCostUsd = Math.max(
      0,
      Number((project.totalCostUsd! + (nextCost - rowCostUsd(previousRow))).toFixed(8))
    )
  }

  return out
}

function rowMatchesOwner(row: SessionInfo, owner: { connectionId: null | string; profile: string }): boolean {
  return (
    changeNoticeConnectionMatches(row.connection_id, owner.connectionId) &&
    normalizeChangeProfile(row.profile) === normalizeChangeProfile(owner.profile)
  )
}

interface ProjectSessionScope {
  start: number
  end: number
  projectId: string
  groupIndex?: number
}

function projectSessionScope(
  project: SidebarProjectTree,
  owner: { connectionId: null | string; profile: string }
): ProjectSessionScope | undefined {
  if (project.connectionId && !changeNoticeConnectionMatches(project.connectionId, owner.connectionId)) {
    return undefined
  }

  // The newest preview may belong to a sibling. Match the source project id
  // as well as the source profile, even when an explicit project won the merge.
  if (project.sessionIdGroups) {
    let start = 0
    for (const [groupIndex, group] of project.sessionIdGroups.entries()) {
      const end = start + group.count
      if (normalizeChangeProfile(group.profile) === normalizeChangeProfile(owner.profile)) {
        return { start, end, projectId: group.projectId, groupIndex }
      }
      start = end
    }
    return undefined
  }

  const sampleRow = project.previewSessions?.[0] ?? project.repos[0]?.groups[0]?.sessions[0]
  const matches = project.profile
    ? normalizeChangeProfile(project.profile) === normalizeChangeProfile(owner.profile)
    : !sampleRow || rowMatchesOwner(sampleRow, owner)

  return matches ? { start: 0, end: project.sessionIds?.length ?? 0, projectId: project.id } : undefined
}

function resizedGroups(project: SidebarProjectTree, scope: ProjectSessionScope, delta: number) {
  return project.sessionIdGroups?.map((group, index) =>
    index === scope.groupIndex ? { ...group, count: group.count + delta } : group
  )
}

function mergePatchedRow(existing: SessionInfo, updated: SessionInfo): SessionInfo {
  const merged: SessionInfo = { ...existing, ...updated }

  if (!updated.preview?.trim() && existing.preview?.trim()) {
    merged.preview = existing.preview
  }

  return merged
}

function upsertProjectPreviewRow(
  project: SidebarProjectTree,
  owner: { connectionId: null | string; profile: string },
  updated: SessionInfo,
  claimedByProject: boolean
): SessionInfo[] | undefined {
  const prev = project.previewSessions
  const existingIndex = prev
    ? prev.findIndex(row => matchesProjectRow(row, updated) && rowMatchesOwner(row, owner))
    : -1

  if (existingIndex < 0 && !claimedByProject) {
    return prev
  }

  const base = prev ?? []
  const merged =
    existingIndex >= 0
      ? base.map((row, idx) => (idx === existingIndex ? mergePatchedRow(row, updated) : row))
      : [...base, updated]
  merged.sort((a, b) => recencyOf(b) - recencyOf(a))

  // Cursor-backed paged projects use `previewSessions` as the page-1 backing buffer
  // before `nextCursor`: retain every loaded page-1 row on insertion so the former
  // tail row right before `nextCursor` is never dropped out of Show All / Load older.
  if (project.hasMore === true || Boolean(project.nextCursor)) {
    return merged
  }

  const cap =
    base.length > 0
      ? project.sessionCount > base.length
        ? base.length
        : Math.max(base.length, DEFAULT_PROJECT_PREVIEW_CAP)
      : DEFAULT_PROJECT_PREVIEW_CAP

  return merged.slice(0, cap)
}

function mapProjectRepos(
  repos: SidebarProjectTree['repos'],
  transformList: (list: SessionInfo[]) => SessionInfo[]
): { changed: boolean; repos: SidebarProjectTree['repos'] } {
  let anyChanged = false
  const nextRepos = repos.map(repo => {
    let repoChanged = false
    const groups = repo.groups.map(group => {
      if (!group.sessions.length) {
        return group
      }

      const sessions = transformList(group.sessions)

      if (sessions === group.sessions) {
        return group
      }

      repoChanged = true
      anyChanged = true

      return { ...group, sessions }
    })

    return repoChanged ? { ...repo, groups } : repo
  })

  return { changed: anyChanged, repos: anyChanged ? nextRepos : repos }
}

function isProjectNodeTruncated(project: SidebarProjectTree): boolean {
  return Boolean(
    project.hasMore === true ||
      project.hasMore === null ||
      (Array.isArray(project.sessionIds) && project.sessionIds.length < project.sessionCount)
  )
}

function patchSessionList(
  list: SessionInfo[] | undefined,
  owner: { connectionId: null | string; profile: string },
  updated: SessionInfo
): { changed: boolean; list: SessionInfo[] | undefined; matched: boolean } {
  if (!list?.length) {
    return { changed: false, list, matched: false }
  }

  let matched = false
  const out = list.map(row => {
    if (!matchesProjectRow(row, updated) || !rowMatchesOwner(row, owner)) {
      return row
    }

    matched = true

    return mergePatchedRow(row, updated)
  })

  return { changed: matched, list: matched ? out : list, matched }
}

function storedProjectIndex(ids: string[], scope: ProjectSessionScope, sessionId: string, row?: SessionInfo) {
  const exact = ids.indexOf(sessionId, scope.start)
  if (exact >= 0 && exact < scope.end) {
    return exact
  }
  if (row?._lineage_root_id || row?._lineage_ids?.length) {
    for (let i = scope.start; i < scope.end && i < ids.length; i++) {
      if (sessionMatchesStoredId(row, ids[i])) {
        return i
      }
    }
  }

  return -1
}

function projectNodeClaim(
  project: SidebarProjectTree,
  scope: ProjectSessionScope | undefined,
  updated: SessionInfo
): { claimed: boolean; nextSessionIds: string[] | undefined } {
  const ids = project.sessionIds
  if (!scope) {
    return { claimed: false, nextSessionIds: ids }
  }

  const explicit = Boolean(updated.project_id && scope.projectId === updated.project_id)
  if (!ids) {
    return { claimed: explicit, nextSessionIds: ids }
  }
  if (storedProjectIndex(ids, scope, updated.id, updated) >= 0) {
    return { claimed: true, nextSessionIds: ids }
  }
  if (!explicit) {
    return { claimed: false, nextSessionIds: ids }
  }

  return { claimed: true, nextSessionIds: [...ids.slice(0, scope.end), updated.id, ...ids.slice(scope.end)] }
}

function buildPatchedProjectNode(
  project: SidebarProjectTree,
  fields: {
    lastActive: number | undefined
    previewSessions: SessionInfo[] | undefined
    repos: SidebarProjectTree['repos']
    sessionIds: string[] | undefined
    scope: ProjectSessionScope | undefined
    shelfSessions: SessionInfo[] | undefined
    totals: { totalCostUsd?: number; totalTokens?: number }
  }
): SidebarProjectTree {
  const next: SidebarProjectTree = { ...project, ...fields.totals, repos: fields.repos }

  if (fields.lastActive !== undefined) {
    next.lastActive = fields.lastActive
  }

  if (fields.previewSessions) {
    next.previewSessions = fields.previewSessions
  }

  if (fields.shelfSessions) {
    next.shelfSessions = fields.shelfSessions
  }

  if (fields.sessionIds) {
    next.sessionIds = fields.sessionIds
    // A partial page may already count the newly observed id.
    next.sessionCount = Math.max(project.sessionCount, fields.sessionIds.length)
    if (fields.scope && project.sessionIdGroups && fields.sessionIds !== project.sessionIds) {
      next.sessionIdGroups = resizedGroups(project, fields.scope, 1)
    }
  }

  return next
}

function patchProjectTreeNode(
  project: SidebarProjectTree,
  owner: { connectionId: null | string; profile: string },
  updated: SessionInfo,
  bumpedLastActive: number
): { matched: boolean; needsRefresh: boolean; project: SidebarProjectTree; truncatedOwner: boolean } {
  const scope = projectSessionScope(project, owner)
  const truncatedOwner = Boolean(scope) && isProjectNodeTruncated(project)
  const { claimed, nextSessionIds } = projectNodeClaim(project, scope, updated)
  const previousRow = findCachedProjectRow(project, owner, updated)
  const previewSessions = upsertProjectPreviewRow(project, owner, updated, claimed)
  const shelf = patchSessionList(project.shelfSessions, owner, updated)
  const mapped = mapProjectRepos(project.repos, list => patchSessionList(list, owner, updated).list ?? list)
  const previewChanged = previewSessions !== project.previewSessions
  const matched = claimed || previewChanged || shelf.matched || mapped.changed
  const touched = previewChanged || shelf.changed || mapped.changed || claimed
  const needsRefresh = touched && !previousRow && hasFiniteTotals(project)
  const nextLastActive = bumpedLastActive && touched ? Math.max(project.lastActive ?? 0, bumpedLastActive) : project.lastActive
  const totals = touched ? applyProjectTotalsDelta(project, previousRow, updated) : {}
  const changed =
    previewChanged ||
    shelf.changed ||
    mapped.changed ||
    nextSessionIds !== project.sessionIds ||
    nextLastActive !== project.lastActive

  if (!changed) {
    return { matched, needsRefresh, project, truncatedOwner }
  }

  return {
    matched,
    needsRefresh,
    project: buildPatchedProjectNode(project, {
      lastActive: nextLastActive,
      previewSessions,
      repos: mapped.repos,
      scope,
      sessionIds: nextSessionIds,
      shelfSessions: shelf.list,
      totals
    }),
    truncatedOwner
  }
}

/** Patch one updated session row across `owner`'s `$projectTree` preview, shelf,
 *  and hydrated repo lanes in place without triggering a `projects.tree` rebuild.
 *  When a paged/truncated owner project cannot claim the row (or a claimed row has
 *  no cached baseline to delta-adjust finite project totals), signals `needsProjectTreeRefresh`. */
export function patchProjectTreeSessionRow(
  owner: { connectionId: null | string; profile: string },
  updated: SessionInfo
): { matched: boolean; needsProjectTreeRefresh: boolean } {
  const bumpedLastActive = recencyOf(updated)
  let matchedAny = false
  let hasTruncatedOwnerProject = false
  let needsTotalsRefresh = false

  updateProjectTreeForOwner(owner, current => {
    let changedAny = false
    const next = current.map(project => {
      const result = patchProjectTreeNode(project, owner, updated, bumpedLastActive)

      if (result.matched) {
        matchedAny = true
      }

      if (result.truncatedOwner) {
        hasTruncatedOwnerProject = true
      }

      if (result.needsRefresh) {
        needsTotalsRefresh = true
      }

      if (result.project !== project) {
        changedAny = true
      }

      return result.project
    })

    return changedAny ? next : current
  })

  return {
    matched: matchedAny,
    needsProjectTreeRefresh: needsTotalsRefresh || (!matchedAny && hasTruncatedOwnerProject)
  }
}

function reconcileUnhydratedOverviewCounts(
  repos: SidebarProjectTree['repos'],
  nextProjectCount: number,
  removedCount: number
): { ambiguous: boolean; changed: boolean; repos: SidebarProjectTree['repos'] } {
  if (nextProjectCount === 0) {
    let changed = false
    const cleared = repos.map(repo => {
      let groupsChanged = false
      const groups = repo.groups.map(group => {
        if (typeof group.sessionCount === 'number' && group.sessionCount > 0) {
          groupsChanged = true

          return { ...group, sessionCount: 0 }
        }

        return group
      })

      if (repo.sessionCount === 0 && !groupsChanged) {
        return repo
      }

      changed = true

      return { ...repo, groups: groupsChanged ? groups : repo.groups, sessionCount: 0 }
    })

    return { ambiguous: false, changed, repos: changed ? cleared : repos }
  }

  const nonEmptyRepoIndices: number[] = []

  for (let i = 0; i < repos.length; i += 1) {
    if (repos[i].sessionCount > 0) {
      nonEmptyRepoIndices.push(i)
    }
  }

  if (nonEmptyRepoIndices.length === 0) {
    return { ambiguous: false, changed: false, repos }
  }

  if (nonEmptyRepoIndices.length > 1) {
    return { ambiguous: true, changed: false, repos }
  }

  const targetIndex = nonEmptyRepoIndices[0]
  const targetRepo = repos[targetIndex]
  const nonEmptyGroupIndices: number[] = []

  for (let i = 0; i < targetRepo.groups.length; i += 1) {
    if ((targetRepo.groups[i].sessionCount ?? 0) > 0) {
      nonEmptyGroupIndices.push(i)
    }
  }

  const ambiguous = nonEmptyGroupIndices.length > 1
  const nextGroups =
    nonEmptyGroupIndices.length === 1
      ? targetRepo.groups.map((group, idx) =>
          idx === nonEmptyGroupIndices[0]
            ? { ...group, sessionCount: Math.max(0, (group.sessionCount ?? 0) - removedCount) }
            : group
        )
      : targetRepo.groups
  const nextRepos = repos.map((repo, idx) =>
    idx === targetIndex
      ? {
          ...repo,
          groups: nextGroups,
          sessionCount: Math.max(0, repo.sessionCount - removedCount)
        }
      : repo
  )

  return { ambiguous, changed: true, repos: nextRepos }
}

function stripMatchingRows(
  list: SessionInfo[],
  owner: { connectionId: null | string; profile: string },
  sessionId: string,
  evictedKeys: Set<string>
): SessionInfo[] {
  const kept = list.filter(row => {
    if (!(sessionMatchesStoredId(row, sessionId) && rowMatchesOwner(row, owner))) {
      return true
    }

    evictedKeys.add(row._lineage_root_id || row.id)

    return false
  })

  return kept.length === list.length ? list : kept
}

function stripSessionFromProjectRepos(
  repos: SidebarProjectTree['repos'],
  owner: { connectionId: null | string; profile: string },
  sessionId: string,
  removedInProject: Set<string>
): { changed: boolean; repos: SidebarProjectTree['repos'] } {
  let reposChanged = false
  const nextRepos = repos.map(repo => {
    const removedInRepo = new Set<string>()
    let repoChanged = false
    const groups = repo.groups.map(group => {
      const removedInGroup = new Set<string>()
      const sessions = stripMatchingRows(group.sessions, owner, sessionId, removedInGroup)

      if (sessions === group.sessions) {
        return group
      }

      repoChanged = true
      reposChanged = true

      for (const key of removedInGroup) {
        removedInRepo.add(key)
        removedInProject.add(key)
      }

      return {
        ...group,
        ...(typeof group.sessionCount === 'number'
          ? { sessionCount: Math.max(0, group.sessionCount - removedInGroup.size) }
          : {}),
        sessions
      }
    })

    if (!repoChanged) {
      return repo
    }

    return {
      ...repo,
      groups,
      sessionCount: Math.max(0, repo.sessionCount - removedInRepo.size)
    }
  })

  return { changed: reposChanged, repos: reposChanged ? nextRepos : repos }
}

function removeStoredProjectId(
  project: SidebarProjectTree,
  owner: { connectionId: null | string; profile: string },
  sessionId: string,
  previousRow: SessionInfo | undefined
): Pick<SidebarProjectTree, 'sessionIds' | 'sessionIdGroups'> | undefined {
  const scope = projectSessionScope(project, owner)
  const ids = project.sessionIds
  if (!scope || !ids) {
    return undefined
  }

  const index = storedProjectIndex(ids, scope, sessionId, previousRow)
  if (index < 0) {
    return undefined
  }

  return {
    sessionIds: [...ids.slice(0, index), ...ids.slice(index + 1)],
    ...(project.sessionIdGroups ? { sessionIdGroups: resizedGroups(project, scope, -1) } : {})
  }
}

function removeSessionFromProjectNode(
  project: SidebarProjectTree,
  owner: { connectionId: null | string; profile: string },
  sessionId: string
): { ambiguous: boolean; project: SidebarProjectTree } {
  const previousRow = findCachedProjectRow(project, owner, sessionId)
  const removedInProject = new Set<string>()
  const previewSessions = project.previewSessions?.length
    ? stripMatchingRows(project.previewSessions, owner, sessionId, removedInProject)
    : project.previewSessions
  const shelfSessions = project.shelfSessions?.length
    ? stripMatchingRows(project.shelfSessions, owner, sessionId, removedInProject)
    : project.shelfSessions
  const strippedRepos = stripSessionFromProjectRepos(project.repos, owner, sessionId, removedInProject)
  const membership = removeStoredProjectId(project, owner, sessionId, previousRow)

  if (
    previewSessions === project.previewSessions &&
    shelfSessions === project.shelfSessions &&
    !strippedRepos.changed &&
    !membership
  ) {
    return { ambiguous: false, project }
  }

  const projectRemovedCount = removedInProject.size || (membership ? 1 : 0)
  const nextProjectCount = Math.max(0, project.sessionCount - projectRemovedCount)
  let nextRepos = strippedRepos.repos
  let ambiguous = !previousRow && nextProjectCount > 0 && hasFiniteTotals(project)

  if (!strippedRepos.changed && projectRemovedCount > 0 && project.repos.length > 0) {
    const overview = reconcileUnhydratedOverviewCounts(project.repos, nextProjectCount, projectRemovedCount)
    nextRepos = overview.repos
    ambiguous ||= overview.ambiguous
  }

  const totals = applyProjectTotalsDelta(project, previousRow, undefined, nextProjectCount)

  return {
    ambiguous,
    project: {
      ...project,
      ...totals,
      ...(previewSessions ? { previewSessions } : {}),
      ...(shelfSessions ? { shelfSessions } : {}),
      ...membership,
      repos: nextRepos,
      sessionCount: nextProjectCount
    }
  }
}

/** Evict one deleted or re-sourced session from `owner`'s `$projectTree` and keep
 *  project/repo/lane counts aligned. Reports `ambiguous: true` when an unhydrated
 *  paged overview has multiple non-empty lanes so the caller can refresh `projects.tree`. */
export function removeProjectTreeSessionRow(
  owner: { connectionId: null | string; profile: string },
  sessionId: string
): { ambiguous: boolean; removed: boolean } {
  let ambiguous = false
  const removed = updateProjectTreeForOwner(owner, current => {
    let changedAny = false
    const next = current.map(project => {
      const updated = removeSessionFromProjectNode(project, owner, sessionId)

      if (updated.ambiguous) {
        ambiguous = true
      }

      if (updated.project !== project) {
        changedAny = true
      }

      return updated.project
    })

    return changedAny ? next : current
  })

  return { ambiguous, removed }
}
