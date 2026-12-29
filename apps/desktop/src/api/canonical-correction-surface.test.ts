// @vitest-environment node
import { expect, test } from 'vitest'

import { HermesGateway } from './client'

// `surface` on a steer or redirect tells the owner a person typed it. An older owner's closed params
// refuse the whole correction over that key, so the words must reach it without the key.
async function correctThrough(capabilities: Record<string, unknown>, dial = 'native_dial=fixture&ticket=t') {
  const wsPackage = 'ws'
  const { WebSocketServer } = await import(wsPackage)
  const server = new WebSocketServer({ host: '127.0.0.1', port: 0 })
  await new Promise<void>(resolve => server.once('listening', resolve))
  const corrections: Record<string, unknown>[] = []
  let advertised = 0

  server.on('connection', (socket: any) => {
    socket.send(JSON.stringify({ jsonrpc: '2.0', method: 'event', params: { type: 'gateway.ready', payload: {} } }))
    socket.on('message', (bytes: Buffer) => {
      const frame = JSON.parse(bytes.toString())
      const reply = (result: unknown) => socket.send(JSON.stringify({ jsonrpc: '2.0', id: frame.id, result }))

      if (frame.method === 'client.capabilities') {
        if (frame.params.server_requests) { advertised++ }

        return reply({ server_requests: ['clarify'], ...capabilities })
      }

      if (frame.method === 'session.resume') {
        return reply({ session_id: 's', revision: 1, execution_generation: 1, replay_epoch: 'e', last_sequence: 0, prompts: [] })
      }

      if (frame.method === 'session.steer' || frame.method === 'session.redirect') { corrections.push(frame.params) }

      reply({ status: 'queued', text: frame.params.text, authority_epoch: 1, execution_generation: 1 })
    })
  })
  const client = new HermesGateway()

  try {
    await client.connect(`ws://127.0.0.1:${(server.address() as { port: number }).port}/api/ws?${dial}`)
    await expect.poll(() => advertised).toBe(1)
    // Let the capability answer land before the correction, as the app's boot does.
    await new Promise(resolve => setTimeout(resolve, 20))
    await client.request('session.steer', { session_id: 's', text: 'one', surface: 'desktop' })
    await client.request('session.redirect', { session_id: 's', text: 'two', surface: 'desktop' })
    await client.request('session.steer', { session_id: 's', text: 'hidden note' })

    return corrections
  } finally {
    client.close()

    for (const socket of server.clients) { socket.terminate() }

    await new Promise<void>(resolve => server.close(() => resolve()))
  }
}

test('typed corrections name their surface to an owner that advertises it, an unmarked one stays unmarked', async () => {
  const sent = await correctThrough({ canonical_correction_surface: true })
  expect(sent.map(params => params.surface)).toEqual(['desktop', 'desktop', undefined])
})

test.each([
  ['an older owner', 'native_dial=fixture&ticket=t'],
  ['a legacy backend', 'token=t']
])('%s still gets the words, without the key it would refuse', async (_name, dial) => {
  const sent = await correctThrough({ canonical_clarify_batch: true }, dial)
  expect(sent.map(params => params.text)).toEqual(['one', 'two', 'hidden note'])
  expect(sent.some(params => 'surface' in params)).toBe(false)
})
