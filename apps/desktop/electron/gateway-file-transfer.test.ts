import { EventEmitter } from 'node:events'
import * as fs from 'node:fs/promises'
import os from 'node:os'
import path from 'node:path'
import { Readable } from 'node:stream'
import { gzipSync } from 'node:zlib'

import { expect, test, vi } from 'vitest'

import type { GatewayOauthRequestOptions } from './gateway-file-download-transport'
import { type GatewayFileConnection, transferGatewayFile } from './gateway-file-transfer'
import { saveProfileArchive } from './profile-archive'

test('switching the active gateway during the dialog keeps the original archive route and destination', async () => {
  const directory = await fs.mkdtemp(path.join(os.tmpdir(), 'gateway-file-transfer-'))
  const destination = path.join(directory, 'chosen.tgz')
  const selected: GatewayFileConnection = {
    mode: 'remote',
    authMode: 'oauth',
    baseUrl: 'https://first.invalid/prefix/',
    headers: { 'X-Fixture': 'first' },
    sharedRemote: true
  }
  let active = selected
  const showSaveDialog = vi.fn(async () => {
    active = { ...selected, baseUrl: 'https://second.invalid', headers: { 'X-Fixture': 'second' } }

    return { filePath: destination, canceled: false }
  })
  const bytes = gzipSync('complete synthetic profile')
  const response = Object.assign(Readable.from([bytes]), {
    statusCode: 200,
    headers: { 'content-type': 'application/gzip', 'content-length': String(bytes.length) }
  })
  const stream = new EventEmitter()
  const end = vi.fn((_body?: string) => {
    stream.emit('response', response)
  })
  const request = vi.fn((_options: GatewayOauthRequestOptions<string>) =>
    Object.assign(stream, { end, abort: () => response.destroy() })
  )
  const unexpected = async (): Promise<never> => {
    throw new Error('Unexpected local export')
  }
  try {
    const result = await saveProfileArchive<GatewayFileConnection>(
      {
        connectionId: 'saved',
        profile: 'work',
        desktopJson: '{}',
        title: 'Export'
      },
      {
        ensureLegacy: unexpected,
        ensureRegistry: async () => active,
        showSaveDialog,
        postLocal: unexpected,
        download: (owner, url, context) =>
          transferGatewayFile(owner, url, context, {
            ensureNativeAccessToken: async () => null,
            getSession: target => new URL(target).hostname,
            headersForRemoteRequest: () => active.headers ?? {},
            request,
            showSaveDialog
          })
      }
    )

    expect(showSaveDialog).toHaveBeenCalledTimes(1)
    expect(request).toHaveBeenCalledTimes(1)
    expect(request).toHaveBeenCalledWith(
      expect.objectContaining({
        url: 'https://first.invalid/prefix/api/profiles/work/export/download',
        session: 'first.invalid',
        method: 'POST',
        headers: expect.objectContaining({ 'X-Fixture': 'first' })
      })
    )
    expect(end).toHaveBeenCalledTimes(1)
    expect(JSON.parse(end.mock.calls[0]![0]!)).toEqual({ extra_files: { 'desktop.json': '{}' } })
    expect(result).toEqual({ path: destination, saved: true })
    expect(await fs.readFile(destination)).toEqual(bytes)
    expect(await fs.readdir(directory)).toEqual(['chosen.tgz'])
  } finally {
    await fs.rm(directory, { recursive: true, force: true })
  }
})
