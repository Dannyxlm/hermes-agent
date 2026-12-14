import assert from 'node:assert/strict'

import { test } from 'vitest'

import { fetchAllProfilesAggregatePerProfile } from './profile-session-routing'

test('all-profiles project tree merges one read per profile by folder', async () => {
  const reads: string[] = []
  const session = (id: string, profile: string, last: number) => ({ id, profile, last_active: last })

  const pages: Record<string, unknown> = {
    default: {
      projects: [
        {
          id: 'auto:/repo', mergeKey: '/repo', path: '/repo', label: 'repo', isAuto: true, sessionCount: 2,
          sessionIds: ['d1', 'd2'],
          totalTokens: 10, totalCostUsd: 1, lastActive: 5,
          previewSessions: [session('d1', 'default', 5), session('d2', 'default', 1)],
          repos: [{ id: 'r', sessionCount: 2, groups: [{ id: 'main', sessionCount: 2, sessions: [session('d1', 'default', 5)] }] }]
        },
        { id: '__no_project__', mergeKey: '__no_project__', isNoProject: true, sessionCount: 1, lastActive: 2, previewSessions: [session('d3', 'default', 2)] }
      ],
      active_id: null,
      scoped_session_ids: ['d1'],
      errors: []
    },
    work: {
      projects: [
        {
          id: 'p_abc', mergeKey: '/repo', path: '/repo', label: 'Declared', isAuto: false, sessionCount: 1,
          sessionIds: ['w1'],
          totalTokens: 5, totalCostUsd: 0.5, lastActive: 9,
          previewSessions: [session('w1', 'work', 9)],
          repos: [{ id: 'r', sessionCount: 1, groups: [{ id: 'main', sessionCount: 1, sessions: [session('w1', 'work', 9)] }] }]
        }
      ],
      active_id: null,
      scoped_session_ids: ['w1'],
      errors: []
    }
  }

  const result = (await fetchAllProfilesAggregatePerProfile(
    '/api/profiles/projects/tree?preview_limit=2&profile=default',
    ['default', 'work', 'broken'],
    async (profile, path) => {
      reads.push(path)

      if (profile === 'broken') {
        throw new Error('403: denied')
      }

      return structuredClone(pages[profile])
    }
  )) as any

  // Each read names only the profile it reads, replacing the route's own scope.
  assert.deepEqual(reads.sort(), [
    '/api/profiles/projects/tree?preview_limit=2&profile=broken',
    '/api/profiles/projects/tree?preview_limit=2&profile=default',
    '/api/profiles/projects/tree?preview_limit=2&profile=work'
  ])
  assert.deepEqual(result.projects.map((p: any) => p.label ?? p.id), ['Declared', '__no_project__'])
  const repo = result.projects[0]
  assert.equal(repo.sessionCount, 3)
  assert.deepEqual(repo.sessionIds, ['w1', 'd1', 'd2'])
  assert.deepEqual(repo.sessionIdGroups, [
    { profile: 'work', projectId: 'p_abc', count: 1 },
    { profile: 'default', projectId: 'auto:/repo', count: 2 }
  ])
  assert.equal(repo.totalTokens, 15)
  assert.equal(repo.totalCostUsd, 1.5)
  assert.equal(repo.lastActive, 9)
  assert.deepEqual(repo.previewSessions.map((s: any) => s.id), ['w1', 'd1'])
  assert.equal(repo.repos.length, 1)
  assert.equal(repo.repos[0].sessionCount, 3)
  assert.deepEqual(repo.repos[0].groups[0].sessions.map((s: any) => s.id), ['w1', 'd1'])
  assert.deepEqual(result.scoped_session_ids, ['d1', 'w1'])
  assert.equal(result.active_id, null)
  assert.deepEqual(result.errors, [{ profile: 'broken', error: '403: denied' }])
})

test('a declared folder replacing two auto projects retains every owner before and after it', async () => {
  const result = (await fetchAllProfilesAggregatePerProfile(
    '/api/profiles/projects/tree?preview_limit=0',
    ['a', 'b', 'c', 'd'],
    async profile => ({
      projects: [{
        id: profile, mergeKey: '/repo', isAuto: profile !== 'c',
        sessionCount: 2, sessionIds: [profile, 'same-id']
      }]
    })
  )) as any
  const [folder] = result.projects
  const order = ['c', 'a', 'b', 'd']
  assert.equal(folder.id, 'c')
  assert.equal(folder.sessionCount, 8)
  assert.deepEqual(folder.sessionIds, order.flatMap(profile => [profile, 'same-id']))
  assert.deepEqual(folder.sessionIdGroups, order.map(profile => ({ profile, projectId: profile, count: 2 })))
})

test('merging Home preserves colliding owners without inventing missing legacy ids', async () => {
  const result = (await fetchAllProfilesAggregatePerProfile(
    '/api/profiles/projects/tree?preview_limit=0',
    ['legacy', 'default', 'work'],
    async profile => ({
      projects: [{
        id: '__no_project__', sessionCount: 1,
        ...(profile === 'legacy' ? {} : { sessionIds: ['same-id'] })
      }]
    })
  )) as any

  const [home] = result.projects
  assert.equal(home.sessionCount, 3)
  assert.deepEqual(home.sessionIds, ['same-id', 'same-id'])
  assert.deepEqual(home.sessionIdGroups.map((group: any) => [group.profile, group.count]), [
    ['legacy', 0], ['default', 1], ['work', 1]
  ])
})

test('all-profiles project tree fails when no profile can be read', async () => {
  await assert.rejects(
    fetchAllProfilesAggregatePerProfile('/api/profiles/projects/tree', ['default'], async () => {
      throw new Error('Gateway ticket bootstrap failed')
    }),
    /default: Gateway ticket bootstrap failed/
  )
})
