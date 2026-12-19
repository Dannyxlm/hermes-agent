import { afterEach, beforeAll, beforeEach, describe, expect, it, vi } from 'vitest'

import type { setSessionPinnedRemote } from '@/api/sessions'
import type { HermesConnection } from '@/global'
import type { SessionInfo } from '@/types/hermes'

type PinScope = Parameters<typeof setSessionPinnedRemote>[2]

const patch = vi.fn<(id: string, pinned: boolean, profile?: PinScope) => Promise<{ ok: boolean }>>(() =>
  Promise.resolve({ ok: true })
)

vi.mock('@/hermes', () => ({
  // The layout store reaches the profile store, which sets the request profile
  // at import time; this suite only cares about the pin call.
  setApiRequestProfile: () => {},
  setSessionPinnedRemote: (id: string, pinned: boolean, profile?: PinScope) => patch(id, pinned, profile)
}))

import { $primaryGatewayRoute } from '@/store/gateway-primary-route'
import { $pinnedSessionIds, pinSession, unpinSession } from '@/store/layout'
import { $activeGatewayProfile } from '@/store/profile'
import { $cronRunReadOnlyVerdicts, $sessionWriteVerdicts, recordSessionWriteVerdict } from '@/store/read-only-transcript'
import {
  $connection,
  $cronSessions,
  $messagingSessions,
  $sessions,
  applySessionTitle,
  setConnection,
  touchSessionActivity
} from '@/store/session'

import {
  $unconfirmedPinWrites,
  _resetSessionPinRefusalsForTests,
  forgetPinSyncState,
  localPinToggleCount,
  resetSessionPinMirror,
  settleRemotePinWrite,
  watchSessionPins
} from './session-pin-sync'

const row = (id: string, extra: Partial<SessionInfo> = {}): SessionInfo =>
  ({ id, message_count: 1, source: 'cli', started_at: 0, title: id, ...extra }) as SessionInfo

const flush = () => Promise.resolve()

beforeAll(() => {
  ;(globalThis as { window?: unknown }).window ??= {}
  ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = {}
  // Attach the listeners once — module state is process-global.
  watchSessionPins()
})

beforeEach(() => {
  $primaryGatewayRoute.set({ connectionId: null, mode: null })
  $activeGatewayProfile.set('default')
  $connection.set(null)
  $sessionWriteVerdicts.set(new Map())
  $cronRunReadOnlyVerdicts.set(new Map())
  $sessions.set([])
  $cronSessions.set([])
  $messagingSessions.set([])
  $pinnedSessionIds.set([])
  // The mirror/pending/unconfirmed maps are module-global, so one test's
  // bookkeeping would otherwise suppress the next test's PATCH (or fence out
  // its page). Same reset the gateway switch uses.
  resetSessionPinMirror()
  _resetSessionPinRefusalsForTests()
  patch.mockClear()
})

afterEach(() => {
  $primaryGatewayRoute.set({ connectionId: null, mode: null })
  $activeGatewayProfile.set('default')
  $connection.set(null)
  $sessionWriteVerdicts.set(new Map())
  $cronRunReadOnlyVerdicts.set(new Map())
  $sessions.set([])
  $cronSessions.set([])
  $messagingSessions.set([])
  $pinnedSessionIds.set([])
  _resetSessionPinRefusalsForTests()
})

describe('watchSessionPins', () => {
  it('mirrors a new pin as pinned=true with the row profile', async () => {
    $sessions.set([row('a', { profile: 'work' })])
    $pinnedSessionIds.set(['a'])
    await flush()

    expect(patch).toHaveBeenCalledWith('a', true, 'work')
  })

  it('mirrors an unpin as pinned=false', async () => {
    $sessions.set([row('b')])
    $pinnedSessionIds.set(['b'])
    await flush()
    patch.mockClear()

    $pinnedSessionIds.set([])
    await flush()

    expect(patch).toHaveBeenCalledWith('b', false, undefined)
  })

  it('defers a pin whose row is not loaded, then flushes once it appears', async () => {
    $pinnedSessionIds.set(['c'])
    await flush()
    // No row yet -> nothing sent.
    expect(patch).not.toHaveBeenCalled()

    $sessions.set([row('c', { profile: 'p2' })])
    await flush()

    expect(patch).toHaveBeenCalledWith('c', true, 'p2')
  })

  it('matches a pin id against the lineage root', async () => {
    // pin id is the lineage root; the live row carries it as _lineage_root_id.
    $sessions.set([row('tip', { _lineage_root_id: 'root' })])
    $pinnedSessionIds.set(['root'])
    await flush()

    expect(patch).toHaveBeenCalledWith('root', true, undefined)
  })

  it('does not re-PATCH an already-mirrored pin on unrelated session updates', async () => {
    $sessions.set([row('d')])
    $pinnedSessionIds.set(['d'])
    await flush()
    patch.mockClear()

    // A session-list refresh that doesn't change the pinned set.
    $sessions.set([row('d'), row('e')])
    await flush()

    expect(patch).not.toHaveBeenCalled()
  })

  it('forgetPinSyncState suppresses the re-PATCH of a rowless pin being pruned', async () => {
    // The dead-session prune unpins a rowless (dead) pin; without forgetting
    // its pending bookkeeping first, the reconcile would re-PATCH the dead id
    // (a fresh 404 on every boot — the noise the prune exists to remove).
    $pinnedSessionIds.set(['c'])
    await flush()
    expect(patch).not.toHaveBeenCalled()

    forgetPinSyncState('c')
    $pinnedSessionIds.set([])
    await flush()

    expect(patch).not.toHaveBeenCalled()
  })

  it('does not re-pin an older chat unpinned elsewhere once its row loads', async () => {
    // A local pin for a chat outside the loaded window waits, pending, for its row.
    $pinnedSessionIds.set(['old'])
    await flush()
    expect(patch).not.toHaveBeenCalled()

    // The sidebar unpinned it on the backend directly.
    settleRemotePinWrite(row('old', { pinned: false }), false)
    await flush()
    expect($pinnedSessionIds.get()).not.toContain('old')
    expect(patch).not.toHaveBeenCalled()

    // The chat loads later (opened, or back in the recents window).
    $sessions.set([row('old', { pinned: false })])
    await flush()

    expect(patch).not.toHaveBeenCalled()
    expect($pinnedSessionIds.get()).not.toContain('old')
  })

  it('keeps a settled unpin when the loaded row, or a late page, still says pinned', async () => {
    $sessions.set([row('stale', { pinned: true })])
    await flush()
    expect($pinnedSessionIds.get()).toContain('stale')
    patch.mockClear()

    settleRemotePinWrite(row('stale', { pinned: false }), false)
    await flush()
    expect($pinnedSessionIds.get()).not.toContain('stale')
    expect($sessions.get()[0].pinned).toBe(false)

    // A page requested before the sidebar's PATCH lands after it.
    $sessions.set([row('stale', { pinned: true })])
    await flush()

    expect($pinnedSessionIds.get()).not.toContain('stale')
    expect(patch).not.toHaveBeenCalled()
  })

  it('settles an unpin under an older tip of the lineage the pin set holds', async () => {
    // Held under an earlier tip, from before a compression rotated the id.
    $pinnedSessionIds.set(['tip1'])
    await flush()
    const current = { _lineage_ids: ['root', 'tip1', 'tip2'], _lineage_root_id: 'root' }

    settleRemotePinWrite(row('tip2', { ...current, pinned: false }), false)
    await flush()
    expect($pinnedSessionIds.get()).toEqual([])

    // The chat loads; a page from before the write still says pinned.
    $sessions.set([row('tip2', { ...current, pinned: true })])
    await flush()

    expect($pinnedSessionIds.get()).toEqual([])
    expect(patch).not.toHaveBeenCalled()
  })

  it("keeps an older tip's pin when that id is a same-id chat in the active profile", async () => {
    $activeGatewayProfile.set('work')
    // 'tip1' is both an older tip of home's chat and a pinned chat of its own in work.
    $sessions.set([row('tip1', { profile: 'work', pinned: true })])
    await flush()
    $pinnedSessionIds.set(['tip1', 'root'])
    await flush()

    settleRemotePinWrite(
      row('tip2', { _lineage_ids: ['root', 'tip1', 'tip2'], _lineage_root_id: 'root', profile: 'home', pinned: false }),
      false
    )
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['tip1'])
    $activeGatewayProfile.set('default')
  })

  it('settles an unpin under the lineage root the pin set holds', async () => {
    $pinnedSessionIds.set(['root'])
    await flush()

    settleRemotePinWrite(row('tip', { _lineage_root_id: 'root', pinned: false }), false)
    await flush()

    expect($pinnedSessionIds.get()).toEqual([])
    expect(patch).not.toHaveBeenCalled()
  })

  it('fences a late pinned page for a chat the pin set does not hold', async () => {
    $sessions.set([row('recent', { pinned: false })])
    await flush()

    settleRemotePinWrite(row('recent', { pinned: false }), false)
    await flush()

    // A page requested before the sidebar's PATCH lands after it.
    $sessions.set([row('recent', { pinned: true })])
    await flush()

    expect($pinnedSessionIds.get()).not.toContain('recent')
    expect(patch).not.toHaveBeenCalled()
  })

  it('lets a sidebar pin right after a sidebar unpin show, without a PATCH from here', async () => {
    $sessions.set([row('again', { pinned: true })])
    await flush()
    patch.mockClear()

    settleRemotePinWrite(row('again', { pinned: false }), false)
    await flush()
    settleRemotePinWrite(row('again', { pinned: true }), true)
    await flush()

    // A page from between the two writes still says unpinned.
    $sessions.set([row('again', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['again'])
    expect(patch).not.toHaveBeenCalled()
  })

  it('takes a sidebar pin of a chat that is not loaded without PATCHing it again', async () => {
    settleRemotePinWrite(row('unloaded', { pinned: true }), true)
    await flush()
    expect($pinnedSessionIds.get()).toEqual(['unloaded'])

    $sessions.set([row('unloaded', { pinned: true })])
    await flush()

    expect(patch).not.toHaveBeenCalled()
  })

  it('makes no pin PATCH when a sidebar unpin settles over a failed pin', async () => {
    $sessions.set([row('failed', { pinned: false })])
    await flush()
    patch.mockRejectedValueOnce(new Error('offline'))
    $pinnedSessionIds.set(['failed'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledWith('failed', true, undefined)
    patch.mockClear()

    // The pin waits, pending, for a retry; the sidebar unpins the chat meanwhile.
    settleRemotePinWrite(row('failed', { pinned: false }), false)
    await flush()

    expect(patch).not.toHaveBeenCalled()
    expect($pinnedSessionIds.get()).not.toContain('failed')
  })

  it('counts pins made in the app, not ones adopted from a page or settled from the sidebar', async () => {
    const count = localPinToggleCount
    const before = { mine: count('mine'), theirs: count('theirs'), side: count('side') }

    $pinnedSessionIds.set(['mine'])
    await flush()
    $sessions.set([row('theirs', { pinned: true })])
    await flush()
    settleRemotePinWrite(row('side', { pinned: true }), true)
    await flush()
    $pinnedSessionIds.set($pinnedSessionIds.get().filter(id => id !== 'mine'))
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['theirs', 'side'])
    expect(count('mine') - before.mine).toBe(2)
    expect(count('theirs') - before.theirs).toBe(0)
    expect(count('side') - before.side).toBe(0)
  })

  it('does not take a row cached before the sidebar re-pin as its confirmation', async () => {
    $sessions.set([row('flip', { pinned: false })])
    await flush()
    settleRemotePinWrite(row('flip', { pinned: false }), false)
    await flush()
    // A page from before that unpin lands: fenced, but now cached as pinned.
    $sessions.set([row('flip', { pinned: true })])
    await flush()
    patch.mockClear()

    settleRemotePinWrite(row('flip', { pinned: true }), true)
    await flush()
    // An unrelated update reconciles against the cached row.
    $pinnedSessionIds.set([...$pinnedSessionIds.get(), 'unrelated'])
    await flush()
    // A still older page, from before both writes.
    $sessions.set([row('flip', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).toContain('flip')
  })

  it("leaves the pin set alone for another gateway's row", async () => {
    $pinnedSessionIds.set(['shared'])
    await flush()

    settleRemotePinWrite(row('shared', { connection_id: 'other-gateway', pinned: false }), false)
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['shared'])
  })

  it('keeps the pin when the id resolves to a same-id chat in the active profile', async () => {
    $activeGatewayProfile.set('work')
    $sessions.set([row('twin', { profile: 'work', pinned: true }), row('twin', { profile: 'home', pinned: false })])
    await flush()
    expect($pinnedSessionIds.get()).toEqual(['twin'])

    settleRemotePinWrite(row('twin', { profile: 'home', pinned: false }), false)
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['twin'])
    $activeGatewayProfile.set('default')
  })
})

describe('watchSessionPins remote pull', () => {
  it('adopts and durably unpins a backend-only messaging pin', async () => {
    $messagingSessions.set([row('photon-pin', { pinned: true, profile: 'messages', source: 'photon' })])
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['photon-pin'])
    patch.mockClear()

    $pinnedSessionIds.set([])
    await flush()

    expect(patch).toHaveBeenCalledWith('photon-pin', false, 'messages')
  })

  it('adopts and durably unpins a backend-only cron pin', async () => {
    $cronSessions.set([row('cron-pin', { pinned: true, profile: 'jobs', source: 'cron' })])
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['cron-pin'])
    patch.mockClear()

    $pinnedSessionIds.set([])
    await flush()

    expect(patch).toHaveBeenCalledWith('cron-pin', false, 'jobs')
  })

  it('routes a cross-slice unpin to the active profile', async () => {
    $activeGatewayProfile.set('work')

    try {
      $sessions.set([row('shared', { pinned: true, profile: 'default' })])
      $messagingSessions.set([row('shared', { pinned: true, profile: 'work', source: 'photon' })])
      await flush()
      expect($pinnedSessionIds.get()).toEqual(['shared'])
      patch.mockClear()

      $pinnedSessionIds.set([])
      await flush()

      expect(patch).toHaveBeenCalledWith('shared', false, 'work')
    } finally {
      $activeGatewayProfile.set('default')
    }
  })

  it('adopts a pin another app made', async () => {
    $sessions.set([row('remote', { pinned: true })])
    await flush()

    expect($pinnedSessionIds.get()).toContain('remote')
  })

  it('adopts a remote pin on the durable lineage root, not the live tip', async () => {
    $sessions.set([row('tip', { _lineage_root_id: 'root', pinned: true })])
    await flush()

    expect($pinnedSessionIds.get()).toEqual(['root'])
  })

  it('does not echo an adopted pin back as a redundant write', async () => {
    $sessions.set([row('adopted', { pinned: true })])
    await flush()

    expect(patch).not.toHaveBeenCalled()
  })

  it('drops a local pin the server reports as unpinned', async () => {
    $pinnedSessionIds.set(['gone'])
    $sessions.set([row('gone', { pinned: true })])
    await flush()
    patch.mockClear()

    // Another app unpinned it; our next refresh carries the new truth.
    $sessions.set([row('gone', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).not.toContain('gone')
  })

  it('leaves the local set alone when the backend omits the flag', async () => {
    $pinnedSessionIds.set(['legacy'])
    // No `pinned` key at all — a runtime predating the column.
    $sessions.set([row('legacy')])
    await flush()

    expect($pinnedSessionIds.get()).toContain('legacy')
  })

  it('does not revert a fresh local pin while the loaded row is still stale (#74570)', async () => {
    // The row is already loaded and says pinned=false when the user pins.
    // The pin listener fires reconcile synchronously — before any PATCH — and
    // the stale row must not win over the local intent.
    $sessions.set([row('fresh', { pinned: false })])
    await flush()
    patch.mockClear()

    $pinnedSessionIds.set(['fresh'])
    await flush()

    expect($pinnedSessionIds.get()).toContain('fresh')
    expect(patch).toHaveBeenCalledWith('fresh', true, undefined)
  })

  it('does not revert a fresh local unpin while the loaded row still says pinned (#74570)', async () => {
    // Adopt a server-side pin first, so it's held locally and mirrored.
    $sessions.set([row('sticky', { pinned: true })])
    await flush()
    expect($pinnedSessionIds.get()).toContain('sticky')
    patch.mockClear()

    // User unpins while the loaded row still says pinned=true.
    $pinnedSessionIds.set([])
    await flush()

    expect($pinnedSessionIds.get()).not.toContain('sticky')
    expect(patch).toHaveBeenCalledWith('sticky', false, undefined)
  })

  it('keeps a deferred pin (row not yet loaded) when a stale page finally arrives', async () => {
    $pinnedSessionIds.set(['deferred'])
    await flush()
    expect(patch).not.toHaveBeenCalled()

    // The page that loads the row still predates our intent.
    $sessions.set([row('deferred', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).toContain('deferred')
    expect(patch).toHaveBeenCalledWith('deferred', true, undefined)
  })

  it('ignores a stale page that contradicts a write still in flight', async () => {
    let settle: (v: { ok: boolean }) => void = () => {}

    patch.mockImplementationOnce(() => new Promise(resolve => (settle = resolve)))

    $sessions.set([row('race')])
    $pinnedSessionIds.set(['race'])
    await flush()
    expect(patch).toHaveBeenCalledWith('race', true, undefined)

    // A list request issued before the PATCH lands still says pinned=false.
    // Honouring it would silently undo the pin the user just made.
    $sessions.set([row('race', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).toContain('race')

    settle({ ok: true })
    await flush()
    await flush()

    expect($pinnedSessionIds.get()).toContain('race')
  })

  it('still ignores a pre-write page that lands AFTER the ack (#76919)', async () => {
    // The ack is not proof: a list request issued before the PATCH is slower
    // than the PATCH itself, so it can arrive afterwards still carrying the
    // old value. Reverting on it un-pins the session AND pushes the wrong
    // value back to the server, making the mistake durable.
    $sessions.set([row('acked')])
    $pinnedSessionIds.set(['acked'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledWith('acked', true, undefined)
    patch.mockClear()

    // Post-ack, but this page predates the write.
    $sessions.set([row('acked', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).toContain('acked')
    expect(patch).not.toHaveBeenCalled()
  })

  it('releases the guard once a page confirms the written value', async () => {
    $sessions.set([row('confirmed')])
    $pinnedSessionIds.set(['confirmed'])
    await flush()
    await flush()

    // The server catches up and echoes our value back.
    $sessions.set([row('confirmed', { pinned: true })])
    await flush()
    patch.mockClear()

    // With the write confirmed, a genuine remote unpin is authoritative again.
    $sessions.set([row('confirmed', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).not.toContain('confirmed')
  })

  it('stops fencing once the guard cooldown expires', async () => {
    vi.useFakeTimers()

    try {
      $sessions.set([row('stale')])
      $pinnedSessionIds.set(['stale'])
      await flush()
      await flush()

      // No page ever confirms the write. The guard must not fence forever —
      // after the cooldown the server's answer wins again.
      vi.advanceTimersByTime(11_000)

      $sessions.set([row('stale', { pinned: false })])
      await flush()

      expect($pinnedSessionIds.get()).not.toContain('stale')
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not resurrect an unpin from a stale row that outlives the guard', async () => {
    // A just-unpinned chat drops out of the backend's pinned back-fill, but it
    // stays in $sessions as a SURVIVOR (open tile / selected / recently
    // settled) — the same object that said pinned=true before the unpin. No
    // page ever replaces it, so once the write guard's cooldown expires the
    // next unrelated refresh must not read that frozen flag as a remote pin.
    vi.useFakeTimers()

    try {
      const sticky = row('survivor', { pinned: true })
      $sessions.set([sticky])
      await flush()
      expect($pinnedSessionIds.get()).toEqual(['survivor'])

      $pinnedSessionIds.set([])
      await flush()
      expect(patch).toHaveBeenCalledWith('survivor', false, undefined)

      vi.advanceTimersByTime(11_000)

      // An unrelated refresh: the survivor row object is carried forward.
      $sessions.set([...$sessions.get(), row('other')])
      await flush()

      expect($pinnedSessionIds.get()).not.toContain('survivor')
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not re-pin an unpinned row when the next shift-click lands after the guard', async () => {
    // The reported workflow: shift-click A to unpin, keep working through the
    // list, shift-click B more than 10 s later. A PATCH emits no list refresh,
    // so $sessions still holds A's pre-unpin row; B's toggle fires reconcile,
    // the guard has lapsed, and that frozen pinned=true used to re-adopt A.
    vi.useFakeTimers()

    try {
      $sessions.set([row('A', { pinned: true }), row('B', { pinned: false })])
      await flush()
      expect($pinnedSessionIds.get()).toEqual(['A'])

      $pinnedSessionIds.set([])
      await flush()

      vi.advanceTimersByTime(11_000)

      $pinnedSessionIds.set(['B'])
      await flush()

      expect($pinnedSessionIds.get()).toEqual(['B'])
      expect($unconfirmedPinWrites.get().has('A')).toBe(false)
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not resurrect a batch of shift-click unpins after the guard', async () => {
    vi.useFakeTimers()

    try {
      $sessions.set([row('s1', { pinned: true }), row('s2', { pinned: true }), row('s3', { pinned: true })])
      await flush()
      expect($pinnedSessionIds.get()).toEqual(['s1', 's2', 's3'])

      // Rapid, one-at-a-time unpins (shift+click each row).
      $pinnedSessionIds.set(['s2', 's3'])
      $pinnedSessionIds.set(['s3'])
      $pinnedSessionIds.set([])
      await flush()

      vi.advanceTimersByTime(11_000)
      $sessions.set([...$sessions.get()])
      await flush()

      expect($pinnedSessionIds.get()).toEqual([])
    } finally {
      vi.useRealTimers()
    }
  })

  it('does not let a value-copied painted row confirm the guard while the PATCH is in flight', async () => {
    // applyRowPinned paints the local intent onto a row object, but SessionInfo
    // rows are re-spread by value on ordinary user paths (touchSessionActivity on
    // send, applySessionTitle on rename). A copy carries the painted `pinned`
    // but not the optimistic marker, so it used to read as "a page agreeing
    // with what we wrote" and released the write guard while the PATCH was
    // still in flight — the exact revert this fix exists to close.
    let settle: (v: { ok: boolean }) => void = () => {}

    patch.mockImplementationOnce(() => new Promise(resolve => (settle = resolve)))

    $sessions.set([row('in-use', { pinned: true })])
    await flush()
    expect($pinnedSessionIds.get()).toEqual(['in-use'])

    // User unpins; the PATCH is held in flight so the guard stays armed.
    $pinnedSessionIds.set([])
    await flush()
    expect(patch).toHaveBeenCalledWith('in-use', false, undefined)

    // The very next message re-spreads the painted row by VALUE.
    touchSessionActivity('in-use', { at: 12345, preview: 'next message' })
    await flush()

    // The copied row agrees with what we wrote, but it is still OUR intent,
    // not a server confirmation. The guard must stay armed...
    expect($unconfirmedPinWrites.get().has('in-use')).toBe(true)
    // ...and a stale pre-PATCH page landing now must not resurrect the pin.
    $sessions.set([row('in-use', { pinned: true }), row('other')])
    await flush()

    expect($pinnedSessionIds.get()).not.toContain('in-use')

    settle({ ok: true })
    await flush()
    await flush()
  })

  it('does not let a title-applied copy of a painted row confirm the guard', async () => {
    // Same class, rename path: applySessionTitle re-spreads every matching row.
    let settle: (v: { ok: boolean }) => void = () => {}

    patch.mockImplementationOnce(() => new Promise(resolve => (settle = resolve)))

    $sessions.set([row('renamed', { pinned: true })])
    await flush()
    expect($pinnedSessionIds.get()).toEqual(['renamed'])

    $pinnedSessionIds.set([])
    await flush()
    expect(patch).toHaveBeenCalledWith('renamed', false, undefined)

    applySessionTitle('renamed', 'New Title')
    await flush()

    expect($unconfirmedPinWrites.get().has('renamed')).toBe(true)

    $sessions.set([row('renamed', { pinned: true, title: 'New Title' })])
    await flush()

    expect($pinnedSessionIds.get()).not.toContain('renamed')

    settle({ ok: true })
    await flush()
    await flush()
  })

  it.each([
    ['direct', '403: {"detail":"permission_denied"}'],
    ['ipc', "Error invoking remote method 'hermes:api': Error: 403: profile_mismatch"],
    ['unauthorized', '401: Unauthorized']
  ])('stops automatic pin replay after %s and permits a new user toggle', async (id, refusal) => {
    const api = await import('@/api/client')
    const { setSessionPinnedRemote } = await import('@/api/sessions')
    const transport = vi.spyOn(api, 'hermesApi').mockImplementation(async request => {
      if (!request.method || request.method === 'GET') {
        return { exists: true, runtime_revision: 3, runtime_generation: 1 } as never
      }

      throw new Error(refusal)
    })
    const settle = () => new Promise<void>(resolve => setTimeout(resolve, 0))

    try {
      patch.mockImplementation(setSessionPinnedRemote)
      $sessions.set([row(id, { pinned: false, profile: 'work' })])
      $pinnedSessionIds.set([id])
      await settle()

      for (let i = 0; i < 10; i++) {
        $messagingSessions.set([row('unrelated', { message_count: i })])
        await settle()
      }

      expect($pinnedSessionIds.get()).toContain(id)
      expect(transport.mock.calls.map(([req]) => req.method ?? 'GET')).toEqual(['GET', 'PATCH'])
      expect(transport.mock.calls[1][0].body).toMatchObject({ pinned: true, profile: 'work', expected_revision: 3 })
      $sessions.set([row(id, { pinned: false, profile: 'work' })])
      expect($pinnedSessionIds.get()).not.toContain(id)
      $pinnedSessionIds.set([id])
      await settle()
      // A 401 without a definitive mutation verdict keeps the first fenced
      // identity. A permission denial releases it for the next explicit edit.
      const expected = refusal.startsWith('401') ? ['GET', 'PATCH', 'PATCH'] : ['GET', 'PATCH', 'GET', 'PATCH']

      expect(transport.mock.calls.map(([req]) => req.method ?? 'GET')).toEqual(expected)
    } finally {
      transport.mockRestore()
      patch.mockImplementation(() => Promise.resolve({ ok: true }))
    }
  })

  it('does not let a late pin failure undo a newer sidebar settlement', async () => {
    const deferred = Promise.withResolvers<{ ok: boolean }>()
    patch.mockImplementationOnce(() => deferred.promise)
    const item = row('superseded', { pinned: false })
    $sessions.set([item])
    $pinnedSessionIds.set([item.id])
    settleRemotePinWrite(item, true)
    deferred.reject(new Error('offline'))
    await flush()
    await flush()
    $cronSessions.set([row('unrelated')])
    expect(patch).toHaveBeenCalledTimes(1)
    expect($unconfirmedPinWrites.get().has(item.id)).toBe(true)
  })

  it('keeps a delayed transport failure retryable after an optimistic row outlives the guard', async () => {
    vi.useFakeTimers()

    try {
      const deferred = Promise.withResolvers<{ ok: boolean }>()
      patch.mockImplementationOnce(() => deferred.promise)
      $sessions.set([row('slow', { pinned: false })])
      $pinnedSessionIds.set(['slow'])
      vi.advanceTimersByTime(11_000)
      $cronSessions.set([row('unrelated')])
      deferred.reject(new Error('offline'))
      await flush()
      await flush()
      $messagingSessions.set([row('unrelated')])
      expect(patch).toHaveBeenCalledTimes(2)
      expect($pinnedSessionIds.get()).toContain('slow')
    } finally {
      vi.useRealTimers()
    }
  })

  it('keeps the pin and retries when the write itself fails', async () => {
    patch.mockImplementationOnce(() => Promise.reject(new Error('offline')))

    $sessions.set([row('failed')])
    $pinnedSessionIds.set(['failed'])
    await flush()
    await flush()
    patch.mockClear()

    // The PATCH never landed, so the server legitimately still says unpinned —
    // but that's OUR undelivered intent, not a remote decision. The pin stays
    // and the next reconcile retries it rather than silently dropping it.
    $sessions.set([row('failed', { pinned: false })])
    await flush()

    expect($pinnedSessionIds.get()).toContain('failed')
    expect(patch).toHaveBeenCalledWith('failed', true, undefined)
  })

  it('does not oscillate when two profiles share a session id with conflicting pins', async () => {
    // The cross-profile list can hold the same durable id twice with opposite
    // `pinned` flags (copied/imported profile DBs). A profile-blind pull would
    // pin then unpin the id in one pass and re-fire reconcile forever,
    // overflowing nanostores' listenerQueue (RangeError: Invalid array length).
    $sessions.set([
      row('shared', { profile: 'default', pinned: true }),
      row('shared', { profile: 'hcoder', pinned: false })
    ])
    await flush()

    // Deterministic: exactly one row wins, so the local set settles and no
    // runaway re-entrant reconcile occurs.
    expect($pinnedSessionIds.get()).toEqual(['shared'])
  })

  it('publishes the fence so the sidebar can ignore the rows it covers', async () => {
    // The Pinned section falls back to the server flag for pins the local set
    // doesn't hold. Without the fence it reads a just-unpinned row's stale
    // pinned=true as a foreign pin and re-lists the session.
    $sessions.set([row('exposed', { pinned: true })])
    await flush()
    expect($pinnedSessionIds.get()).toContain('exposed')

    $pinnedSessionIds.set([])
    await flush()

    expect($unconfirmedPinWrites.get().has('exposed')).toBe(true)

    // Server catches up; nothing left to fence.
    $sessions.set([row('exposed', { pinned: false })])
    await flush()

    expect($unconfirmedPinWrites.get().has('exposed')).toBe(false)
  })

  it('keeps the published fence reference stable across an unrelated refresh', async () => {
    // The sidebar memoizes the Pinned section on this set; a fresh Set every
    // session refresh would rebuild the list for nothing.
    $sessions.set([row('quiet')])
    await flush()

    const before = $unconfirmedPinWrites.get()
    $sessions.set([row('quiet'), row('another')])
    await flush()

    expect($unconfirmedPinWrites.get()).toBe(before)
  })

  it('prefers the active gateway profile when duplicate ids disagree', async () => {
    $activeGatewayProfile.set('hcoder')
    $sessions.set([
      row('shared', { profile: 'default', pinned: true }),
      row('shared', { profile: 'hcoder', pinned: false })
    ])
    await flush()

    // The active profile's row is authoritative, so the pin is dropped.
    expect($pinnedSessionIds.get()).toEqual([])
    $activeGatewayProfile.set('default')
  })
})

describe('authoritative pin skip and 403 refusal caching', () => {
  const remoteConn = (overrides: Partial<HermesConnection> = {}): HermesConnection =>
    ({
      authMode: 'token',
      baseUrl: 'https://gw-a.example:8443',
      connectionId: 'gw-a',
      mode: 'remote',
      profile: 'work',
      remoteIdentity: 'alice@example.com',
      token: 'tok-a',
      wsUrl: 'wss://gw-a.example:8443/ws',
      ...overrides
    }) as HermesConnection

  it('skips redundant PATCH when an authoritative server snapshot already confirms pinned=true', async () => {
    // Pin is held locally before the server list loads (boot / post-rescope replay).
    $pinnedSessionIds.set(['root-confirmed'])
    await flush()
    expect(patch).not.toHaveBeenCalled()

    // Authoritative server row confirms pinned=true (even under a compressed tip).
    $sessions.set([row('tip-confirmed', { _lineage_root_id: 'root-confirmed', pinned: true, profile: 'work' })])
    await flush()

    expect(patch).not.toHaveBeenCalled()
    expect($pinnedSessionIds.get()).toEqual(['root-confirmed'])
    expect($unconfirmedPinWrites.get().has('root-confirmed')).toBe(false)

    // Even after a mirror reset, reloading the authoritative server row does not re-PATCH.
    resetSessionPinMirror()
    $sessions.set([row('tip-confirmed-2', { _lineage_root_id: 'root-confirmed', pinned: true, profile: 'work' })])
    await flush()

    expect(patch).not.toHaveBeenCalled()
    expect($pinnedSessionIds.get()).toEqual(['root-confirmed'])
  })

  it('does not skip re-pin PATCH when a non-optimistic pinned=true row is fenced by an unconfirmed unpin', async () => {
    // Adopt an authoritative server pin first.
    $sessions.set([row('flip-back', { pinned: true, profile: 'work' })])
    await flush()
    expect($pinnedSessionIds.get()).toEqual(['flip-back'])
    patch.mockClear()

    // User unpins: PATCH { pinned: false } arms the unconfirmed guard with value=false.
    $pinnedSessionIds.set([])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)
    expect(patch).toHaveBeenLastCalledWith('flip-back', false, 'work')
    expect($unconfirmedPinWrites.get().has('flip-back')).toBe(true)

    // A stale pre-unpin server page arrives with non-optimistic pinned=true.
    // The write guard fences it out of $pinnedSessionIds, leaving the stale row in $sessions.
    $sessions.set([row('flip-back', { pinned: true, profile: 'work' })])
    await flush()
    expect($pinnedSessionIds.get()).toEqual([])

    // User re-pins inside the guard window: the stale non-optimistic pinned=true row
    // must NOT suppress PATCH { pinned: true }, or the next pinned=false page drops the re-pin.
    $pinnedSessionIds.set(['flip-back'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(2)
    expect(patch).toHaveBeenLastCalledWith('flip-back', true, 'work')

    // A delayed page from the earlier unpin arrives with pinned=false -> fenced by the re-pin guard.
    $sessions.set([row('flip-back', { pinned: false, profile: 'work' })])
    await flush()
    expect($pinnedSessionIds.get()).toEqual(['flip-back'])
  })

  it('still calls PATCH for an optimistic-only local pin (including value copies and post-reset)', async () => {
    const deferred = Promise.withResolvers<{ ok: boolean }>()
    patch.mockImplementationOnce(() => deferred.promise)

    $sessions.set([row('optimistic-only', { pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['optimistic-only'])
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)
    expect($sessions.get()[0].pinned).toBe(true)

    // Value-copying the painted row must keep the optimistic marker so a retry still PATCHes.
    touchSessionActivity('optimistic-only', { at: 500, preview: 'echo' })
    deferred.reject(new Error('offline'))
    await flush()
    await flush()

    $messagingSessions.set([row('trigger')])
    await flush()

    expect(patch).toHaveBeenCalledTimes(2)

    // Even if resetSessionPinMirror() clears bookkeeping while only the optimistic row is cached,
    // the next reconcile still PATCHes because no authoritative server row confirmed pinned=true.
    resetSessionPinMirror()
    $messagingSessions.set([row('trigger-2')])
    await flush()

    expect(patch).toHaveBeenCalledTimes(3)
  })

  it.each([
    ['permission_denied', '403: {"detail":"permission_denied"}'],
    ['session_read_only', '403: {"detail":"session_read_only"}'],
    ['ipc session_read_only', "Error invoking remote method 'hermes:api': Error: 403: session_read_only"]
  ])(
    'caches explicit 403 (%s) across resetSessionPinMirror scoped to (backend, profile, lineage, intent)',
    async (_label, errorMessage) => {
      patch.mockRejectedValueOnce(new Error(errorMessage))

      $sessions.set([
        row('tip-1', {
          _lineage_ids: ['root-ro', 'tip-1'],
          _lineage_root_id: 'root-ro',
          pinned: false,
          profile: 'work'
        })
      ])
      $pinnedSessionIds.set(['root-ro'])
      await flush()
      await flush()
      expect(patch).toHaveBeenCalledTimes(1)

      // Rescope clears mirror bookkeeping, but the 403 refusal persists for the same
      // (backend, profile, lineage, intent) — including across compression tip rotation.
      resetSessionPinMirror()
      $sessions.set([
        row('tip-2', {
          _lineage_ids: ['root-ro', 'tip-1', 'tip-2'],
          _lineage_root_id: 'root-ro',
          profile: 'work'
        })
      ])
      await flush()

      expect(patch).toHaveBeenCalledTimes(1)

      // Different lineage in the same profile is NOT suppressed.
      $sessions.set([
        ...$sessions.get(),
        row('other-chat', { pinned: false, profile: 'work' })
      ])
      pinSession('other-chat')
      await flush()

      expect(patch).toHaveBeenCalledTimes(2)
      expect(patch).toHaveBeenLastCalledWith('other-chat', true, 'work')

      // Same lineage in a different profile is NOT suppressed.
      $activeGatewayProfile.set('personal')
      resetSessionPinMirror()
      $sessions.set([
        row('tip-personal', {
          _lineage_root_id: 'root-ro',
          pinned: false,
          profile: 'personal'
        })
      ])
      await flush()

      expect(patch).toHaveBeenCalledTimes(3)
      expect(patch).toHaveBeenLastCalledWith('root-ro', true, 'personal')

      // Different intent (unpin=false) on the refused (backend, work, root-ro) is NOT suppressed.
      $activeGatewayProfile.set('work')
      $sessions.set([
        row('tip-2', {
          _lineage_ids: ['root-ro', 'tip-1', 'tip-2'],
          _lineage_root_id: 'root-ro',
          pinned: false,
          profile: 'work'
        })
      ])
      await flush()
      patch.mockClear()

      unpinSession('root-ro')
      await flush()

      expect(patch).toHaveBeenCalledWith('root-ro', false, 'work')
    }
  )

  it('does not suppress a second connection and clears refusal on identity change', async () => {
    const connA = remoteConn({
      baseUrl: 'https://gw-a.example:8443',
      connectionId: 'gw-a',
      remoteIdentity: 'viewer@example.com',
      token: 'tok-a'
    })
    const connB = remoteConn({
      baseUrl: 'https://gw-b.example:8443',
      connectionId: 'gw-b',
      remoteIdentity: 'viewer@example.com',
      token: 'tok-b'
    })

    setConnection(connA)
    patch.mockRejectedValueOnce(new Error('403: {"detail":"permission_denied"}'))
    $sessions.set([row('shared-id', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['shared-id'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    // Still suppressed on connA after rescope.
    resetSessionPinMirror()
    $sessions.set([row('shared-id', { connection_id: 'gw-a', profile: 'work' })])
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    // Second connection (gw-b) with identical profile/lineage/intent is NOT blocked by gw-a's refusal.
    setConnection(connB)
    $sessions.set([row('shared-id', { connection_id: 'gw-b', pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['shared-id'])
    await flush()
    expect(patch).toHaveBeenCalledTimes(2)
    expect(patch).toHaveBeenLastCalledWith('shared-id', true, { connectionId: 'gw-b', profile: 'work' })

    // Returning to connA with a NEW auth identity clears connA's refusal and re-attempts.
    setConnection({ ...connA, remoteIdentity: 'owner@example.com' })
    $sessions.set([row('shared-id', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['shared-id'])
    await flush()
    expect(patch).toHaveBeenCalledTimes(3)
    expect(patch).toHaveBeenLastCalledWith('shared-id', true, { connectionId: 'gw-a', profile: 'work' })
  })

  it('clears cached 403 refusal and retries immediately when identity changes on the same connection', async () => {
    const connA = remoteConn({
      baseUrl: 'https://gw-a.example:8443',
      connectionId: 'gw-a',
      remoteIdentity: 'viewer@example.com',
      token: 'tok-1'
    })

    setConnection(connA)
    patch.mockRejectedValueOnce(new Error('403: {"detail":"permission_denied"}'))
    $sessions.set([row('id-change', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['id-change'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    // Rescope with same identity remains suppressed.
    resetSessionPinMirror()
    $messagingSessions.set([row('unrelated', { connection_id: 'gw-a' })])
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    // Identity changes on the SAME backend -> refusal cleared and PATCH re-attempted automatically.
    setConnection({ ...connA, remoteIdentity: 'owner@example.com' })
    await flush()
    expect(patch).toHaveBeenCalledTimes(2)
    expect(patch).toHaveBeenLastCalledWith('id-change', true, { connectionId: 'gw-a', profile: 'work' })
  })

  it('clears cached 403 refusal and retries on permission change', async () => {
    const connA = remoteConn({ connectionId: 'gw-a' })
    setConnection(connA)

    patch.mockRejectedValueOnce(new Error('403: {"detail":"session_read_only"}'))
    $sessions.set([row('perm-chat', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['perm-chat'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    resetSessionPinMirror()
    $messagingSessions.set([row('unrelated', { connection_id: 'gw-a' })])
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    recordSessionWriteVerdict('perm-chat', true, { connectionId: 'gw-a', profile: 'work' })
    await flush()
    expect(patch).toHaveBeenCalledTimes(2)
    expect(patch).toHaveBeenLastCalledWith('perm-chat', true, { connectionId: 'gw-a', profile: 'work' })
  })

  it('clears cached 403 refusal and retries on explicit user toggle', async () => {
    const connA = remoteConn({ connectionId: 'gw-a' })
    setConnection(connA)

    patch.mockRejectedValueOnce(new Error('403: {"detail":"permission_denied"}'))
    $sessions.set([row('user-retry', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['user-retry'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    // Server page drops the un-persisted pin without triggering another PATCH across rescope.
    resetSessionPinMirror()
    $sessions.set([row('user-retry', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)
    expect($pinnedSessionIds.get()).not.toContain('user-retry')

    // User explicitly clicks Pin again -> refusal cleared and PATCH re-attempted.
    pinSession('user-retry')
    await flush()
    expect(patch).toHaveBeenCalledTimes(2)
    expect(patch).toHaveBeenLastCalledWith('user-retry', true, { connectionId: 'gw-a', profile: 'work' })
  })

  it.each([
    ['direct 401', '401: Unauthorized'],
    ['ipc 401', "Error invoking remote method 'hermes:api': Error: 401: Unauthorized"],
    ['401 with permission_denied text', '401: {"detail":"permission_denied"}']
  ])('NEVER caches %s auth errors across resetSessionPinMirror or token refresh', async (_label, authError) => {
    const connA = remoteConn({ connectionId: 'gw-a', token: 'expired-tok' })
    setConnection(connA)

    patch.mockRejectedValueOnce(new Error(authError))
    $sessions.set([row('auth-retry', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    $pinnedSessionIds.set(['auth-retry'])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    // Unrelated sidebar refreshes still don't hammer the expired session before re-auth.
    $messagingSessions.set([row('noise', { connection_id: 'gw-a' })])
    await flush()
    expect(patch).toHaveBeenCalledTimes(1)

    // After resetSessionPinMirror() (reconnect / rescope), 401 is NOT cached -> retries cleanly.
    patch.mockRejectedValueOnce(new Error(authError))
    resetSessionPinMirror()
    $sessions.set([row('auth-retry', { connection_id: 'gw-a', pinned: false, profile: 'work' })])
    await flush()
    await flush()
    expect(patch).toHaveBeenCalledTimes(2)

    // Token refresh on the same connection also retries immediately and succeeds.
    setConnection({ ...connA, token: 'fresh-tok' })
    await flush()
    expect(patch).toHaveBeenCalledTimes(3)
    expect(patch).toHaveBeenLastCalledWith('auth-retry', true, { connectionId: 'gw-a', profile: 'work' })
  })
})
