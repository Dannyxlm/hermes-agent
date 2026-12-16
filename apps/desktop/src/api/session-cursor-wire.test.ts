// @vitest-environment node
import { expect, it, vi } from 'vitest'

import { type FixtureSocket, listen, publicUrl, readyFrame, reply, shut } from '@/test/ws-gateway-fixture'

import { HermesGateway } from './client'

it.each([
  { folded: true, supported: true },
  { folded: false, supported: true },
  { folded: false, supported: false }
])('negotiates cursor events (folded $folded, supported $supported)', async ({ folded, supported }) => {
  const server = await listen()
  const client = new HermesGateway()
  const notices: unknown[] = []
  client.on('sessions.changed', event => notices.push(event.payload))
  const payload = { profile: 'ops', cursor: 'c1' }
  const legacy = { changes: [{ profile: 'ops', seq: 2, session_ids: ['s1'] }] }
  let subscribed = false
  server.on('connection', (socket: FixtureSocket) => {
    socket.send(readyFrame({ change_events: true, resumed_handshake: folded }))
    socket.on('message', bytes => {
      const frame = JSON.parse(bytes.toString())
      const probe = frame.method === 'mobile.capabilities'
      reply(socket, frame, probe ? { features: supported ? ['session_change_cursor'] : [] } : {})
      const subscribe = frame.method === 'client.capabilities' && frame.params.session_change_cursor === true
      subscribed ||= subscribe
      if (subscribe || (probe && !supported)) {
        socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: {
          type: 'sessions.changed', payload: supported ? payload : legacy
        } }))
      }
    })
  })
  try {
    await client.connect(publicUrl(server))
    const expected = supported ? { ...payload, profiles: ['ops'] } : legacy
    await vi.waitFor(() => expect(notices).toEqual([expected]))
    expect(subscribed).toBe(supported)
  } finally {
    await shut(client, server)
  }
})
