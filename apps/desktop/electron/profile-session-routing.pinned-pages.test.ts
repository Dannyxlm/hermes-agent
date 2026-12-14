import assert from 'node:assert/strict'

import { test } from 'vitest'

import {
  applyRemoteProfileSessionOutcomes,
  assembleSidebarSessionSlices,
  composeUnifiedSessionResponse,
  fetchAllProfilesSessionsPerProfile,
  mergeProfileSessionWindow,
  mergeRegistrySessionRows
} from './profile-session-routing'

test('native profile pages count only members before appending opposite-state pins in either direction', async () => {
  for (const archived of ['only', 'exclude']) {
    const member = archived === 'only'
    const pin = { id: 'pin', profile: 'work', pinned: true, archived: !member, last_active: 10 }
    const rows = [2, 1].map(last_active => ({
      id: String(last_active),
      profile: 'work',
      archived: member,
      last_active
    }))

    for (const legacy of [false, true]) {
      const result = (await fetchAllProfilesSessionsPerProfile(
        `/api/profiles/sessions?limit=1&offset=1&archived=${archived}`,
        ['work'],
        async (profile, path) => {
          const page = new URL(path, 'http://test').searchParams
          assert.equal(page.get('profile'), profile)
          const start = Number(page.get('offset'))
          const end = start + Number(page.get('limit'))
          const sessions = legacy ? [pin, ...rows].slice(start, end) : [...rows.slice(start, end), pin]

          return { sessions, total: 2, profile_totals: { work: 2 } }
        }
      )) as { sessions: unknown[]; total: number }

      assert.equal(result.total, 2)
      assert.deepEqual(result.sessions, [rows[1], pin])
    }
  }
})

test('profile merges keep include ordering and never add opposite-state pins to filtered results', async () => {
  const live = { id: 'result', profile: 'work', last_active: 2 }
  const pin = { id: 'pin', profile: 'work', archived: true, pinned: true, last_active: 10 }
  const run = async (query: string) => {
    const result = (await fetchAllProfilesSessionsPerProfile(
      `/api/profiles/sessions?limit=1&${query}`,
      ['work'],
      async () => ({
        sessions: [live, pin],
        total: 1,
        profile_totals: { work: 1 }
      })
    )) as { sessions: unknown[] }

    return result.sessions
  }

  assert.deepEqual(await run('archived=include'), [pin])
  assert.deepEqual(await run('archived=exclude&exclude_pinned=false'), [live, pin])
  for (const query of ['search=result', 'max_messages=0', 'active_before=0', 'exclude_pinned=1']) {
    assert.deepEqual(await run(query), [live])
  }
})

test('native sidebar windows count live rows, including a real zero messaging total', async () => {
  const pin = { id: 'pin', profile: 'work', archived: true, pinned: true, last_active: 10 }
  const live = { id: 'live', profile: 'work', last_active: 2 }
  const result = (await fetchAllProfilesSessionsPerProfile(
    '/api/profiles/sessions/sidebar?recents_limit=1&cron_limit=1&messaging_limit=1',
    ['work'],
    async () => ({
      recents: { sessions: [live, pin] },
      cron: { sessions: [live, pin] },
      messaging: { sessions: [pin], total: 0 }
    })
  )) as {
    recents: { sessions: unknown[] }
    cron: { sessions: unknown[] }
    messaging: { sessions: unknown[]; total: number }
  }

  assert.deepEqual(result.recents.sessions, [live, pin])
  assert.deepEqual(result.cron.sessions, [live, pin])
  assert.deepEqual(result.messaging, { sessions: [pin], total: 0 })
  assert.equal(assembleSidebarSessionSlices(null, null, result.messaging).messaging.total, 0)
  const totals: Record<string, number> = {}
  const { total } = applyRemoteProfileSessionOutcomes(
    [{ error: null, profile: 'work', list: { sessions: [pin], total: 0 } }],
    [],
    totals,
    0
  )
  assert.deepEqual([total, totals.work], [0, 0])
})

test('a same-id pin on another gateway survives both registry splicing and backfill without inflating totals', async () => {
  const live = { id: 'same', profile: 'work', connection_id: 'A', last_active: 1 }
  const rows: unknown[] = [live]
  const totals = { work: 1 }
  const delta = await mergeRegistrySessionRows(
    ['B', 'B-alias', 'C'].map(connectionId => ({
      connectionId,
      backendId: connectionId === 'B-alias' ? 'B' : connectionId,
      kind: 'remote',
      backends: [{ descriptor: connectionId, profileLabel: null }]
    })),
    new URLSearchParams({ archived: 'exclude', limit: '1' }),
    async () => ({
      sessions: [{ id: 'same', profile: 'work', archived: true, pinned: true, last_active: 12 }],
      total: 0,
      profile_totals: { work: 0 }
    }),
    rows,
    totals,
    { primaryBackendId: 'A' }
  )
  assert.equal(delta, 0)
  assert.equal(totals.work, 1)
  const page = composeUnifiedSessionResponse({}, [...rows.slice(1), live], 0, 1, 1, totals, [], { archivedOnly: false })
  assert.deepEqual(
    (page.sessions as (typeof live)[]).map(row => row.connection_id),
    ['A', 'B', 'C']
  )
  assert.deepEqual(mergeProfileSessionWindow(rows, 0, 1), rows)
  assert.deepEqual(mergeProfileSessionWindow(rows, 0, 1, { includeArchived: true }), rows)
})

test('merged profile windows retain pinned rows outside the recency window', () => {
  const rows = [
    { id: 'recent-default', profile: 'default', pinned: false },
    { id: 'shared-id', profile: 'default', pinned: false },
    { id: 'recent-remote', profile: 'remote-work', pinned: false },
    { id: 'shared-id', profile: 'remote-work', pinned: true },
    { id: 'old-remote', profile: 'remote-work', pinned: true },
    { id: 'old-unpinned', profile: 'remote-work', pinned: false }
  ]

  assert.deepEqual(mergeProfileSessionWindow(rows, 0, 3), [rows[0], rows[1], rows[2], rows[3], rows[4]])
})
