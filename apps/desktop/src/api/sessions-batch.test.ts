// @vitest-environment jsdom
import { afterEach, expect, it } from 'vitest'

import { $sessionsChangeTick, createSessionsChangeBatch, mergeSessionsChangeBatch, notifySessionsChanged,
  resetLiveSync, sessionsChangeNoticeForTick } from '@/store/live-sync'
import { $sessions, setSessions } from '@/store/session'
import { applySessionsChangeDelta, discoverSessionChanges } from '@/store/session-delta-patch'
import { installRestBridge } from '@/test/rest-bridge'
import { makeSessionInfo } from '@/test/session-info'

import { getSessionsBatch } from './sessions'

const original = window.hermesDesktop
const owner = { connectionId: 'remote', profile: 'ops' }

afterEach(() => {
  resetLiveSync()
  setSessions([])
  window.hermesDesktop = original
})

it.each([404, 405, 501])('falls back on batch status %i without dropping the owner', async status => {
  const api = installRestBridge(() => { throw Object.assign(new Error(), { status }) })
  expect(await getSessionsBatch(['a', 'b'], owner)).toBeNull()
  expect(api.mock.calls[0][0]).toMatchObject({ ...owner, path: '/api/sessions/batch?ids=a%2Cb&profile=ops' })
})

it('discovers rows and tombstones since the previous cursor and repairs a journal gap', async () => {
  const api = installRestBridge(() => ({
    change_cursor: 'c3', delta: true, sessions: [{ id: 'unhinted' }], tombstones: ['gone']
  }))
  const cursors = new Map<string, string>()
  async function notice(cursor: string) {
    notifySessionsChanged({ profile: 'ops', cursor, changed: ['hint'], truncated: true }, owner)
    const batch = createSessionsChangeBatch()
    mergeSessionsChangeBatch(batch, sessionsChangeNoticeForTick($sessionsChangeTick.get()))
    await discoverSessionChanges(batch, cursors, 'local')
    return [...batch.byOwner.values()][0]
  }
  expect((await notice('c1')).fullRefresh).toBe(true)
  const entry = await notice('c2')
  expect(api.mock.calls[0][0]).toMatchObject({ ...owner, path: expect.stringContaining('changed_since=c1') })
  const query = new URL(api.mock.calls[0][0].path, window.location.origin).searchParams
  expect(query.get('exclude_sources')?.split(',').sort()).toEqual(['kanban', 'oneshot', 'subagent', 'tool'])
  expect([...entry.sessionIds]).toEqual(['unhinted'])
  expect([...entry.deletedIds]).toEqual(['gone'])
  api.mockResolvedValueOnce({ delta: true, repair: true })
  expect((await notice('c4')).fullRefresh).toBe(true)
  expect(api.mock.calls[1][0].path).toContain('changed_since=c3')
})

it('hydrates the named rows together and never treats a missing result as a tombstone', async () => {
  const known = makeSessionInfo({ id: 'known', message_count: 1, title: 'New title', profile: 'default' })
  setSessions([{ ...known, title: 'Old title' }, { ...known, id: 'missing' }])
  const api = installRestBridge(() => ({ sessions: [known], missing: ['missing'], errors: {}, repair: false }))
  const result = await applySessionsChangeDelta([{
    connectionId: null, profile: 'default', sessionIds: new Set(['known', 'missing']),
    deletedIds: new Set(), fullRefresh: false, treeChanged: false
  }], 'local')
  expect(api).toHaveBeenCalledOnce()
  expect(api.mock.calls[0][0].path).toBe('/api/sessions/batch?ids=known%2Cmissing&profile=default')
  expect($sessions.get().find(row => row.id === 'known')?.title).toBe('New title')
  expect($sessions.get().some(row => row.id === 'missing')).toBe(true)
  expect(result.fallbackToFullRefresh).toBe(true)
})
