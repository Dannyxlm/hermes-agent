import { afterEach, beforeEach, describe, expect, it } from 'vitest'

import { $sessions, _resetSessionOwnerHintsForTests, getSessionOwnerHint, setSessionOwnerHint } from '@/store/session'
import type { SessionInfo } from '@/types/hermes'

import { rememberedOwnerForResume } from './remembered-owner'

const REMOTE = { connectionId: 'ssh-proxmox', profile: 'bot' }

describe('rememberedOwnerForResume', () => {
  beforeEach(() => {
    _resetSessionOwnerHintsForTests({ storage: true })
    $sessions.set([])
  })

  afterEach(() => {
    _resetSessionOwnerHintsForTests({ storage: true })
    $sessions.set([])
  })

  it('keeps the hint of a session with no row (hidden Bot Chat)', () => {
    setSessionOwnerHint('stored-1', REMOTE)

    expect(rememberedOwnerForResume('stored-1')).toMatchObject(REMOTE)
    expect(getSessionOwnerHint('stored-1')).toMatchObject(REMOTE)
  })

  it('retires a lone legacy connection mismatch, preserving explicit multiplex siblings', () => {
    $sessions.set([{ connection_id: 'owner', id: 'stored-1', profile: 'bot' } as SessionInfo])
    setSessionOwnerHint('stored-1', REMOTE)
    expect(rememberedOwnerForResume('stored-1')).toBeUndefined()
    expect(getSessionOwnerHint('stored-1')).toBeUndefined()

    const sibling = { ...REMOTE, targetProfile: 'reviewer' }
    setSessionOwnerHint('stored-1', sibling)
    expect(rememberedOwnerForResume('stored-1')).toBeUndefined()
    expect(getSessionOwnerHint('stored-1')).toEqual(sibling)
    const route = { connectionId: 'owner', profile: 'bot' }
    setSessionOwnerHint('stored-1', route)
    expect(rememberedOwnerForResume('stored-1')).toEqual(route)
    expect(getSessionOwnerHint('stored-1', sibling)).toEqual(sibling)
  })

  it('drops a hint an untagged row contradicts (#97809)', () => {
    setSessionOwnerHint('stored-1', REMOTE)
    $sessions.set([{ id: 'stored-1' } as SessionInfo])

    expect(rememberedOwnerForResume('stored-1')).toBeUndefined()
    expect(getSessionOwnerHint('stored-1')).toBeUndefined()
  })
})
