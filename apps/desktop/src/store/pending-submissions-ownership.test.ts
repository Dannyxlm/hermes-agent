// @vitest-environment jsdom
import { beforeEach, expect, it } from 'vitest'

import { draftStorageKey } from './composer-draft-owner'
import {
  $parkedQueueSessions, $queuedPromptsBySession, enqueueQueuedPrompt, getQueuedPrompts,
  isQueueParked, parkQueuedPrompts, queueCardForDraft, queuePausedOnLostTurn, simulateComposerQueueReloadForTests
} from './composer-queue'
import {
  reconcileBlockingUnknown, reconcileLocalQueueReceipts, reconcilePendingSubmissions, trackPendingSubmission
} from './pending-submissions'
import { $activeGatewayProfile } from './profile'
import { $connection, $sessions } from './session'

beforeEach(() => {
  $sessions.set([])
  $connection.set(null)
  $activeGatewayProfile.set('default')
  window.localStorage.clear()
  $queuedPromptsBySession.set({})
  $parkedQueueSessions.set({})
})

const snapshot = [{ admission_id: 'shared', status: 'queued' }]
const track = () => trackPendingSubmission('chat', { id: 'shared', text: 'A private', displayText: 'A label', status: 'queued' })
const visible = (profile: string) => getQueuedPrompts('chat').filter(entry => queueCardForDraft(entry, draftStorageKey('chat', profile)))

it('keeps overlapping unacknowledged send payloads distinct before and after the owner snapshot', () => {
  track()
  $activeGatewayProfile.set('beta')
  reconcilePendingSubmissions('chat', snapshot)
  expect(visible('beta')).toMatchObject([{ text: '' }])
  expect(visible('beta')[0].displayText).toBeUndefined()
  $activeGatewayProfile.set('default')
  reconcilePendingSubmissions('chat', snapshot)
  simulateComposerQueueReloadForTests()
  expect(visible('default')).toMatchObject([{ text: 'A private', displayText: 'A label' }])
  expect(visible('beta')).toMatchObject([{ text: '' }])
})

it('a tombstone retires only the reporting owner, including after switching back', () => {
  track()
  reconcilePendingSubmissions('chat', [])
  $activeGatewayProfile.set('beta')
  reconcilePendingSubmissions('chat', snapshot)
  expect(visible('beta')).toHaveLength(1)
  $activeGatewayProfile.set('default')
  reconcilePendingSubmissions('chat', snapshot)
  expect(visible('default')).toEqual([])
  expect(visible('beta')).toHaveLength(1)
})

it('new input in a namesake session leaves a stopped queue parked', () => {
  enqueueQueuedPrompt('chat', { text: 'hold', attachments: [] })
  expect(parkQueuedPrompts('chat')).toBe(true)
  $activeGatewayProfile.set('beta')
  enqueueQueuedPrompt('chat', { text: 'go', attachments: [] })
  expect(isQueueParked('chat')).toBe(false)
  $activeGatewayProfile.set('default')
  expect(isQueueParked('chat')).toBe(true)
})

it('a hold, its fence and any lost turn are local to that destination', () => {
  reconcilePendingSubmissions('fenced', [{ admission_id: 'unknown', status: 'unknown' }], { epoch: 'e', sequence: 11 }, true)
  expect(isQueueParked('fenced')).toBe(true)
  $activeGatewayProfile.set('beta')
  expect(queuePausedOnLostTurn('fenced')).toBe(false)
  expect(isQueueParked('fenced')).toBe(false)
  reconcilePendingSubmissions('fenced', [], { epoch: 'e', sequence: 4 }, true)
  expect(isQueueParked('fenced')).toBe(true)
  reconcilePendingSubmissions('fenced', [], { epoch: 'e', sequence: 12 }, false)
  $activeGatewayProfile.set('default')
  expect(isQueueParked('fenced')).toBe(true)
})

const local = [{ input_id: 'warning', session_id: 'chat', status: 'unknown', user: 'unsettled' }]

it('a newly appended local receipt publishes a new array and survives another enqueue', () => {
  enqueueQueuedPrompt('chat', { id: 'a', text: 'first', attachments: [] })
  const before = getQueuedPrompts('chat')
  reconcileLocalQueueReceipts('chat', local)
  expect(getQueuedPrompts('chat')).not.toBe(before)
  expect(before).toHaveLength(1)
  enqueueQueuedPrompt('chat', { id: 'b', text: 'second', attachments: [] })
  simulateComposerQueueReloadForTests()
  expect(getQueuedPrompts('chat').map(entry => entry.id)).toEqual(['a', 'local-queue:warning', 'b'])
})

it.each(['pending', 'local', 'barrier'])('%s projection keeps another window’s unsent input before the storage event', kind => {
  const first = enqueueQueuedPrompt('chat', { id: 'shared', text: 'first', attachments: [] })!
  const second = { ...first, id: 'b', text: 'other window' }
  window.localStorage.setItem('hermes.desktop.composerQueue.v1', JSON.stringify({ chat: [first, second] }))
  if (kind === 'local') {
    reconcileLocalQueueReceipts('chat', local)
  } else if (kind === 'pending') {
    reconcilePendingSubmissions('chat', snapshot)
  } else {
    reconcileBlockingUnknown('chat', [{ admission_id: 'observed', status: 'unknown', execution_generation: 4,
      controls: ['resolve_unknown'], ref: { session_id: 'chat', profile_id: 'default' } }])
  }
  simulateComposerQueueReloadForTests()
  expect(getQueuedPrompts('chat')).toContainEqual(second)
  expect(getQueuedPrompts('chat').some(row => row.serverStatus)).toBe(true)
})
