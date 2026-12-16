// @vitest-environment jsdom
import { execFileSync, spawn } from 'node:child_process'
import { resolve } from 'node:path'
import { createInterface } from 'node:readline'

import { afterEach, expect, it, vi } from 'vitest'

import { notifySessionsChanged, resetLiveSync } from '@/store/live-sync'
import { installRestBridge } from '@/test/rest-bridge'

import { hermesApi, setApiRequestConnection } from './client'
import { listSidebarSessions } from './sessions'

// One temporary U7A store, one warm read-plane cache. Hand the real watcher
// frame to the renderer, then forward its actual Fetch header to TestClient.
const exercise = `
import json, os, pytest, sqlite3, tempfile, time
from pathlib import Path
from tests.hermes_cli.test_read_plane_revision_floor_swr import _seed_store, TestClient, create_read_plane_app
from tui_gateway import change_watcher

with tempfile.TemporaryDirectory() as tmp, pytest.MonkeyPatch.context() as patch:
    root = _seed_store(Path(tmp), patch)
    patch.setattr(change_watcher, "_watched_profile_homes", lambda: {"default": root})
    patch.setenv("HERMES_READ_PLANE_ONLY", "1")
    app = create_read_plane_app(bound_host="127.0.0.1", bound_port=9121, webapp_home=root)
    headers = {"Host": "127.0.0.1", "X-Hermes-Session-Token": os.environ["HERMES_DASHBOARD_SESSION_TOKEN"]}
    with TestClient(app) as client, sqlite3.connect(root / "state.db") as db:
        def sidebar(path):
            response = client.get(path, headers=headers)
            response.raise_for_status()
            print(json.dumps(response.json()), flush=True)
        db.execute("UPDATE sessions SET last_read_at = 0 WHERE id = 'sess-1'")
        db.commit()
        before = change_watcher._sessions_sig()
        change_watcher._seed_sessions_fingerprints(before)
        sidebar(input())
        db.execute("UPDATE sessions SET last_read_at = ? WHERE id = 'sess-1'", (time.time(),))
        db.commit()
        print(json.dumps(change_watcher._sessions_changed_payload(before, change_watcher._sessions_sig())), flush=True)
        headers["X-Hermes-Min-Revision"] = input()
        sidebar(input())
`

const original = window.hermesDesktop
afterEach(() => {
  vi.unstubAllGlobals()
  resetLiveSync()
  setApiRequestConnection(null)
  delete document.documentElement.dataset.hermesDesktopHost
  window.hermesDesktop = original
})

function browser() {
  installRestBridge(() => { throw new Error('expected a read-plane request') })
  document.documentElement.dataset.hermesDesktopHost = 'browser'
  vi.stubGlobal('__HERMES_AUTH_REQUIRED__', true)
  setApiRequestConnection('local')
}

it('mark-read → watcher → revision floor → warm sidebar returns unread=false', async () => {
  browser()
  const python = process.env.__HERMES_TEST_PYTHON || execFileSync(
    'bash', ['scripts/run-in-hermes-env', 'sh', '-c', 'printf %s "$__HERMES_TEST_PYTHON"'],
    { cwd: resolve(process.cwd(), '../..'), encoding: 'utf8' }
  )
  const child = spawn(python, ['-c', exercise], {
    cwd: resolve(process.cwd(), '../..'), stdio: ['pipe', 'pipe', 'inherit']
  })
  const lines = createInterface({ input: child.stdout })[Symbol.asyncIterator]()
  const read = async () => JSON.parse((await lines.next()).value)
  const floors: (string | null)[] = []
  vi.stubGlobal('fetch', async (url: URL, options: RequestInit) => {
    const floor = new Headers(options.headers).get('X-Hermes-Min-Revision')
    if (floors.length) {
      child.stdin.write((floor ?? '') + '\n')
    }
    floors.push(floor)
    child.stdin.write(url.pathname + url.search + '\n')
    return Response.json(await read())
  })
  const pull = async () => {
    const result = await listSidebarSessions({
      cronLimit: 10, messagingExclude: [], messagingLimit: 10,
      recentsExclude: [], recentsLimit: 10, recentsProfile: 'default'
    })
    return result.recents.sessions.find(row => row.id === 'sess-1')
  }
  try {
    expect((await pull())?.unread).toBe(true)
    const payload = await read()
    notifySessionsChanged(payload, { connectionId: 'local' })
    expect((await pull())?.unread).toBe(false)
    const { list_revision, store_schema_cookie } = payload.changes[0]
    expect(JSON.parse(floors[1]!)).toEqual({ default: { list_revision, store_schema_cookie } })
    const treeFloors: (string | null)[] = []
    vi.stubGlobal('fetch', async (_url: URL, options: RequestInit) => {
      treeFloors.push(new Headers(options.headers).get('X-Hermes-Min-Revision'))
      return Response.json({ projects: [] })
    })
    for (const profile of ['default', 'other', 'all']) {
      await hermesApi({ path: '/api/profiles/projects/tree?profile=' + profile })
    }
    expect(treeFloors).toEqual([floors[1], null, floors[1]])
  } finally {
    child.stdin.end()
  }
})

it.each(['/api/profiles/projects/tree', '/api/profiles/sessions/sidebar'])('retries stale %s exactly once', async path => {
  browser()
  const fetch = vi.fn(async () => Response.json({}, { headers: { 'X-Hermes-Cache-Stale': '1' } }))
  vi.stubGlobal('fetch', fetch)
  await hermesApi({ path })
  expect(fetch).toHaveBeenCalledTimes(2)
})
