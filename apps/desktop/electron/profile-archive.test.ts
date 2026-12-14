import { EventEmitter } from 'node:events'
import * as fs from 'node:fs/promises'
import http from 'node:http'
import os from 'node:os'
import path from 'node:path'
import { Readable } from 'node:stream'
import { gzipSync } from 'node:zlib'

import { expect, test, vi } from 'vitest'

import { downloadViaTokenToFile as downloadViaNative } from './gateway-download-transport'
import { finalizeGatewayDownload, type GatewayFileSaveContext, type GatewayFileSaveResult } from './gateway-file-download'
import { downloadViaTokenToFile } from './gateway-file-download-transport'
import { saveProfileArchive } from './profile-archive'

const route = { connectionId: 'vps', profile: 'work', desktopJson: '{"version":1}', title: 'Export profile' }

function fixture(connection: { mode: string; backendProfile?: string; sharedPrimary?: boolean; sharedRemote?: boolean }) {
  return {
    ensureLegacy: vi.fn(async () => connection),
    ensureRegistry: vi.fn(async (_id: string, _profile: string | null) => connection),
    showSaveDialog: vi.fn(async () => ({ canceled: false, filePath: '/chosen/file.tar.gz' })),
    postLocal: vi.fn(async () => ({ ok: true, archive: '/chosen/file.tar.gz' })),
    download: vi.fn(async (_owner: typeof connection, _path: string, _context: GatewayFileSaveContext): Promise<GatewayFileSaveResult> => ({
      saved: true, path: '/chosen/file.tar.gz'
    }))
  }
}

test.each([
  { backendProfile: 'other', sharedRemote: true, expected: 'work' },
  { backendProfile: 'other', sharedPrimary: true, expected: 'work' },
  { backendProfile: 'default', expected: 'default' },
  { backendProfile: 'work', expected: 'work' }
])('remote profile archive uses the selected gateway and its own namespace ($expected)', async input => {
  const owner = { mode: 'remote', ...input }
  const deps = fixture(owner)
  await expect(saveProfileArchive(route, deps)).resolves.toEqual({ saved: true, path: '/chosen/file.tar.gz' })
  expect(deps.ensureRegistry).toHaveBeenCalledWith('vps', 'work')
  expect(deps.ensureLegacy).not.toHaveBeenCalled()
  expect(deps.postLocal).not.toHaveBeenCalled()
  expect(deps.download).toHaveBeenCalledTimes(1)
  const [resolved, path, context] = deps.download.mock.calls[0]
  expect(resolved).toBe(owner)
  expect(path).toBe('/api/profiles/' + input.expected + '/export/download')
  expect(context.profileArchive?.destination).toBe('/chosen/file.tar.gz')
  expect(JSON.parse(context.profileArchive!.body)).toEqual({ extra_files: { 'desktop.json': route.desktopJson } })
})

test.each(['local', null])('local profile archive preserves dialog and owner (%s)', async connectionId => {
  const owner = { mode: 'local', backendProfile: 'unrelated', sharedPrimary: true }
  const deps = fixture(owner)
  await expect(saveProfileArchive({ ...route, connectionId }, deps)).resolves.toEqual({
    saved: true, path: '/chosen/file.tar.gz'
  })
  if (connectionId) {
    expect(deps.ensureRegistry).toHaveBeenCalledWith('local', 'work')
    expect(deps.ensureLegacy).not.toHaveBeenCalled()
  } else {
    expect(deps.ensureLegacy).toHaveBeenCalledWith('work')
    expect(deps.ensureRegistry).not.toHaveBeenCalled()
  }
  expect(deps.postLocal).toHaveBeenCalledWith(owner, '/api/profiles/work/export', {
    method: 'POST', timeoutMs: 3_660_000,
    body: { output: '/chosen/file.tar.gz', extra_files: { 'desktop.json': route.desktopJson } }
  })
  expect(deps.download).not.toHaveBeenCalled()
})

test.each(['local', 'remote'])('cancelling the %s dialog submits nothing and invalid routes never dial', async mode => {
  const deps = fixture({ mode })
  await expect(saveProfileArchive({ ...route, profile: '../missing' }, deps)).rejects.toThrow(/profile/i)
  expect(deps.ensureRegistry).not.toHaveBeenCalled()
  deps.showSaveDialog.mockResolvedValueOnce({ canceled: true, filePath: '' })
  await expect(saveProfileArchive({ ...route, connectionId: mode }, deps)).resolves.toEqual({ saved: false, canceled: true })
  expect(deps.download).not.toHaveBeenCalled()
  expect(deps.postLocal).not.toHaveBeenCalled()
})

test.each(['file.tgz', 'file.tgz.tar.gz', 'file.custom'])('choosing %s locally cannot overwrite an unconfirmed .tar.gz sibling', async file => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'hermes-profile-save-'))
  const destination = path.join(dir, file)
  const sibling = path.join(dir, file === 'file.custom' ? 'file.custom.tar.gz' : 'file.tar.gz')
  const bytes = gzipSync('synthetic profile')
  const owner = { mode: 'local' }
  const deps = fixture(owner)
  try {
    await fs.writeFile(sibling, 'keep this file')
    deps.showSaveDialog.mockResolvedValue({ canceled: false, filePath: destination })
    deps.postLocal.mockImplementation(async () => {
      await fs.writeFile(sibling, bytes)

      return { ok: true, archive: sibling }
    })
    deps.download.mockImplementation(async (connection, url, context) => {
      expect(connection).toBe(owner)
      expect(url).toBe('/api/profiles/work/export/download')
      expect(context.profileArchive?.body).not.toContain(dir)
      const response = Object.assign(Readable.from([bytes]), {
        statusCode: 200, headers: { 'content-type': 'application/gzip', 'content-disposition': 'filename="file.tar.gz"' }
      })

      return finalizeGatewayDownload(response, context, () => response.destroy(), deps)
    })
    const result = await saveProfileArchive({ ...route, connectionId: 'local' }, deps)
    expect(await fs.readFile(sibling, 'utf8')).toBe('keep this file')
    expect(result).toEqual({ saved: true, path: destination })
    expect(await fs.readFile(destination)).toEqual(bytes)
    expect((await fs.readdir(dir)).sort()).toEqual([file, path.basename(sibling)].sort())
    expect(deps.showSaveDialog).toHaveBeenCalledTimes(1)
    expect(deps.postLocal).not.toHaveBeenCalled()
  } finally {
    await fs.rm(dir, { recursive: true, force: true })
  }
})

test('a pinned local failure never retries against the active remote', async () => {
  const deps = fixture({ mode: 'local' })
  const local = { ...route, connectionId: 'local' }
  deps.postLocal.mockRejectedValueOnce(new Error('gateway timed out'))
  await expect(saveProfileArchive(local, deps)).rejects.toThrow('gateway timed out')
  expect(deps.postLocal).toHaveBeenCalledTimes(1)
  expect(deps.ensureRegistry).toHaveBeenLastCalledWith('local', 'work')
  expect(deps.ensureLegacy).not.toHaveBeenCalled()
  expect(deps.download).not.toHaveBeenCalled()
})

test('a registry failure never falls back to the legacy gateway or opens the save dialog', async () => {
  const deps = fixture({ mode: 'remote' })
  deps.ensureRegistry.mockRejectedValueOnce(new Error('unavailable'))
  await expect(saveProfileArchive(route, deps)).rejects.toThrow('unavailable')
  expect(deps.ensureLegacy).not.toHaveBeenCalled()
  expect(deps.showSaveDialog).not.toHaveBeenCalled()
  expect(deps.download).not.toHaveBeenCalled()
  expect(deps.postLocal).not.toHaveBeenCalled()
})

test('unsupported remote commands surface the CLI option and never retry through a different transport', async () => {
  const deps = fixture({ mode: 'remote' })
  deps.download.mockRejectedValueOnce(Object.assign(new Error('405: unsupported'), { statusCode: 405 }))
  await expect(saveProfileArchive(route, deps)).resolves.toEqual({ saved: false, unsupported: true })
  expect(deps.download).toHaveBeenCalledTimes(1)
  expect(deps.ensureLegacy).not.toHaveBeenCalled()
  expect(deps.postLocal).not.toHaveBeenCalled()
  deps.download.mockRejectedValueOnce(Object.assign(new Error('404: {"detail":"Profile unavailable"}'), { statusCode: 404 }))
  await expect(saveProfileArchive(route, deps)).rejects.toThrow('Profile unavailable')
})

test('an old local gateway without streaming cannot publish at an unconfirmed alternative path', async () => {
  const deps = fixture({ mode: 'local' })
  deps.showSaveDialog.mockResolvedValueOnce({ canceled: false, filePath: '/chosen/file.tgz' })
  deps.download.mockRejectedValueOnce(Object.assign(new Error('405: unsupported'), { statusCode: 405 }))
  await expect(saveProfileArchive({ ...route, connectionId: null }, deps)).resolves.toEqual({ saved: false, unsupported: true })
  expect(deps.postLocal).not.toHaveBeenCalled()
  expect(deps.download).toHaveBeenCalledTimes(1)
})

test.each(['token', 'native'])('%s archive stream uses one POST without retry on a dropped connection', async mode => {
  const path = 'http://gateway.invalid/api/profiles/work/export/download'
  const body = JSON.stringify({ extra_files: { 'desktop.json': route.desktopJson } })
  const context = {
    suggested: 'work.tar.gz', fallbackName: 'work.tar.gz',
    profileArchive: { body, destination: '/never-used.tar.gz' }
  }
  const failed = Object.assign(new Error('socket hang up'), { code: 'ECONNRESET' })
  const outgoing = Object.assign(new EventEmitter(), {
    setTimeout: vi.fn(),
    end: vi.fn((_chunk: string) => queueMicrotask(() => outgoing.emit('error', failed)))
  })
  const send = vi.spyOn(http, 'request').mockReturnValue(outgoing as unknown as http.ClientRequest)
  const dialog = vi.fn(async () => ({ canceled: true }))

  try {
    const pending = mode === 'native'
      ? downloadViaNative(path, null, context, dialog)
      : downloadViaTokenToFile(path, null, context, { showSaveDialog: dialog })
    await expect(pending).rejects.toThrow('socket hang up')
    expect(send).toHaveBeenCalledTimes(1)
    expect(send).toHaveBeenCalledWith(
      expect.any(URL), expect.objectContaining({ method: 'POST' }), expect.any(Function)
    )
    expect(outgoing.setTimeout).toHaveBeenCalledWith(3_660_000, expect.any(Function))
    expect(outgoing.end).toHaveBeenCalledWith(body)
    expect(dialog).not.toHaveBeenCalled()
  } finally {
    send.mockRestore()
  }
})
