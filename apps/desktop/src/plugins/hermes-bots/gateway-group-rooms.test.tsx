/**
 * The Bots roster lists gateway Group Chats by itself: no Refresh button and
 * no raw transport text. Rooms appear once the socket opens; a failed read
 * keeps the last good list; a window whose connection has no registry id (a
 * legacy remote) lists none instead of "Canonical groups require an explicit
 * connection"; a backend without gateway Group Chats lists none.
 *
 * Real SDK components and stores; only the gateway transport is mocked.
 */

import type * as HermesSdk from '@hermes/plugin-sdk'
import { act, cleanup, screen, waitFor } from '@testing-library/react'
import { atom } from 'nanostores'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { translateBotsIn } from './i18n-test-helper'

const { connection, gateway, onEvent, requestProfile } = vi.hoisted(() => ({
  connection: { id: null as unknown },
  gateway: { state: null as unknown },
  onEvent: vi.fn(() => () => undefined),
  requestProfile: vi.fn()
}))

vi.mock('@hermes/plugin-sdk', async importOriginal => {
  const sdk = await importOriginal<typeof HermesSdk>()
  const state = atom('connecting')
  const connectionId = atom<null | string>('local')
  gateway.state = state
  connection.id = connectionId

  return {
    ...sdk,
    host: { ...sdk.host, onEvent, requestProfile, state: { ...sdk.host.state, connectionId, gateway: state, profile: atom('default') } },
    usePluginI18n: () => translateBotsIn('en')
  }
})

import {
  $canonicalGroupBindings,
  $disbandedGatewayRooms,
  forgetCanonicalGroup,
  refreshGatewayGroupRooms
} from './canonical-group-registry'
import { renderGatewayRooms } from './gateway-group-rooms-test-harness'

const gatewayState = () => gateway.state as ReturnType<typeof atom<string>>
const connectionId = () => connection.id as ReturnType<typeof atom<null | string>>
const room = { room_id: 'room-1', name: 'Launch crew', members: [], updated_at: Date.now() / 1000 }

beforeEach(() => {
  requestProfile.mockImplementation(async () => {
    if (gatewayState().get() !== 'open') {
      throw new Error('Hermes gateway is not connected')
    }

    return { rooms: [room], next_offset: null }
  })
})

afterEach(() => {
  cleanup()
  vi.useRealTimers()
  $canonicalGroupBindings.set({})
  $disbandedGatewayRooms.set(new Set())
  vi.clearAllMocks()
  gatewayState().set('connecting')
  connectionId().set('local')
})

it('lists rooms once the socket opens, with no Refresh button and no error text', async () => {
  renderGatewayRooms()
  await act(async () => { await Promise.resolve() })
  expect(requestProfile).not.toHaveBeenCalled()

  await act(async () => { gatewayState().set('open') })

  expect(await screen.findByRole('button', { name: 'Launch crew' })).toBeTruthy()
  expect(screen.queryByRole('button', { name: /refresh/i })).toBeNull()
  expect(screen.queryByRole('alert')).toBeNull()
})

it('refreshes rooms on an owning groups.changed and ignores other gateways', async () => {
  gatewayState().set('open')
  renderGatewayRooms()
  await screen.findByRole('button', { name: 'Launch crew' })
  const event = vi.mocked(onEvent).mock.calls.at(-1) as unknown as [string, (evt: { connectionId: string }) => void]
  expect(event[0]).toBe('groups.changed')
  requestProfile.mockClear()
  await act(async () => { event[1]({ connectionId: 'elsewhere' }) })
  expect(requestProfile).not.toHaveBeenCalled()
  await act(async () => { event[1]({ connectionId: 'local' }) })
  expect(requestProfile).toHaveBeenCalledOnce()
})

it('polls until this gateway actually broadcasts groups.changed and rechecks after reconnect', async () => {
  vi.useFakeTimers()
  gatewayState().set('open')
  renderGatewayRooms()
  const advance = async () => act(async () => { await vi.advanceTimersByTimeAsync(10_000) })
  const [, emit] = onEvent.mock.calls.at(-1) as unknown as [string, (event: { connectionId: string }) => void]
  await act(async () => { emit({ connectionId: 'elsewhere' }) })
  requestProfile.mockClear()
  await advance()
  expect(requestProfile).toHaveBeenCalledOnce()
  await act(async () => { emit({ connectionId: 'local' }) })
  requestProfile.mockClear()
  await advance()
  expect(requestProfile).not.toHaveBeenCalled()
  await act(async () => { gatewayState().set('connecting') })
  await act(async () => { gatewayState().set('open') })
  requestProfile.mockClear()
  await advance()
  expect(requestProfile).toHaveBeenCalledOnce()
})

it('keeps the last good list when a re-read fails', async () => {
  gatewayState().set('open')
  renderGatewayRooms()
  await screen.findByRole('button', { name: 'Launch crew' })

  requestProfile.mockRejectedValue(new Error('groups.list exploded'))
  await act(async () => { refreshGatewayGroupRooms() })
  await waitFor(() => expect(requestProfile.mock.calls.length).toBeGreaterThan(1))

  expect(screen.getByRole('button', { name: 'Launch crew' })).toBeTruthy()
  expect(screen.queryByText(/exploded/)).toBeNull()
})

it('lists nothing, and says nothing, on a connection with no registry id or no gateway Group Chats', async () => {
  gatewayState().set('open')
  connectionId().set(null)
  const view = renderGatewayRooms()
  await act(async () => { await Promise.resolve() })

  expect(requestProfile).not.toHaveBeenCalled()
  expect(view.container.textContent).toBe('')

  view.unmount()
  connectionId().set('local')
  requestProfile.mockRejectedValue(Object.assign(new Error('unknown method: groups.list'), { code: -32601 }))
  const older = renderGatewayRooms()
  await waitFor(() => expect(requestProfile).toHaveBeenCalled())
  expect(older.container.textContent).toBe('')
})

it('a disbanded room never comes back: not from a slow read, a failed re-read or a bind', async () => {
  gatewayState().set('open')
  renderGatewayRooms()
  await screen.findByRole('button', { name: 'Launch crew' })
  expect($canonicalGroupBindings.get()).toEqual({})

  // The gateway still answers with the room (a read issued before the disband), then fails.
  forgetCanonicalGroup({ connectionId: 'local', profile: 'default', roomId: 'room-1', roomName: 'Launch crew' })
  requestProfile.mockResolvedValueOnce({ rooms: [room], next_offset: null }).mockRejectedValue(new Error('offline'))
  await act(async () => { refreshGatewayGroupRooms() })

  await waitFor(() => expect(screen.queryByRole('button', { name: 'Launch crew' })).toBeNull())
  expect($canonicalGroupBindings.get()).toEqual({})
})
