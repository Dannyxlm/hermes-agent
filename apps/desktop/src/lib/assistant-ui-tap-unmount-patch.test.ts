import fs from 'node:fs'
import { createRequire } from 'node:module'
import path from 'node:path'

import type { Plugin } from 'vite'
import { describe, expect, it } from 'vitest'

import {
  isTapUnmountGuardTarget,
  patchAssistantUiTapUnmount,
  transformAssistantUiTapUnmount
} from '../../scripts/assistant-ui-tap-unmount-patch.mjs'

const require = createRequire(import.meta.url)

function resolveTapHookFile(name: 'useResource.js' | 'useResources.js' | 'useTapHost.js'): string {
  const entryPath = require.resolve('@assistant-ui/tap')

  return path.join(path.dirname(entryPath), 'hooks', name)
}

function invokePluginHook(hook: unknown, ...args: unknown[]): unknown {
  if (!hook) {
    throw new Error('Expected plugin hook to be defined')
  }

  const fn =
    typeof hook === 'function'
      ? (hook as (...hookArgs: unknown[]) => unknown)
      : (hook as { handler: (...hookArgs: unknown[]) => unknown }).handler

  return fn.apply({}, args)
}

describe('patchAssistantUiTapUnmount', () => {
  it('guards every unguarded unmountResourceFiber call in real @assistant-ui/tap hook sources without double-wrapping', () => {
    const expectedCounts: Array<['useResource.js' | 'useResources.js' | 'useTapHost.js', number]> = [
      ['useResource.js', 1],
      ['useResources.js', 2],
      ['useTapHost.js', 1]
    ]

    for (const [fileName, expected] of expectedCounts) {
      const filePath = resolveTapHookFile(fileName)
      const source = fs.readFileSync(filePath, 'utf8')

      expect(isTapUnmountGuardTarget(filePath)).toBe(true)
      expect(isTapUnmountGuardTarget(`${filePath}?v=123`)).toBe(true)

      const first = transformAssistantUiTapUnmount(source)
      expect(first.replacements).toBe(expected)

      // Every remaining unmountResourceFiber call in the patched file is isMounted-guarded
      // (excluding the import statement itself).
      const callLines = first.code
        .split('\n')
        .filter(line => line.includes('unmountResourceFiber(') && !line.trimStart().startsWith('import '))

      expect(callLines.length).toBeGreaterThan(0)

      for (const line of callLines) {
        expect(line).toMatch(/isMounted\)\s+unmountResourceFiber\(|isMounted\s&&\sunmountResourceFiber\(/)
      }

      // Already-guarded delete branch in useResources.js must not be double-wrapped.
      if (fileName === 'useResources.js') {
        expect(first.code).toContain('if (state.fiber.isMounted) unmountResourceFiber(state.fiber);')
        expect(first.code).not.toContain('if (state.fiber.isMounted) (state.fiber.isMounted &&')
      }

      // Idempotent on a second pass.
      const second = transformAssistantUiTapUnmount(first.code)
      expect(second.replacements).toBe(0)
      expect(second.code).toBe(first.code)
    }
  })

  it('succeeds in build mode when real @assistant-ui/tap hook files are transformed', () => {
    const plugin: Plugin = patchAssistantUiTapUnmount('build')
    invokePluginHook(plugin.buildStart)

    for (const fileName of ['useResource.js', 'useResources.js', 'useTapHost.js'] as const) {
      const filePath = resolveTapHookFile(fileName)
      const source = fs.readFileSync(filePath, 'utf8')
      const transformed = invokePluginHook(plugin.transform, source, filePath) as { code: string } | null

      expect(transformed).not.toBeNull()
    }

    expect(() => invokePluginHook(plugin.buildEnd)).not.toThrow()
  })

  it('fails loudly in buildEnd if target files are missing or upstream renamed unmountResourceFiber', () => {
    // Case 1: no target file ever reached transform (e.g. upstream moved/renamed hook files).
    const noMatchPlugin = patchAssistantUiTapUnmount('build')
    invokePluginHook(noMatchPlugin.buildStart)
    expect(() => invokePluginHook(noMatchPlugin.buildEnd)).toThrow(
      /did not apply during build.*no @assistant-ui\/tap hook files matched/
    )

    // Case 2: target file matched path, but upstream renamed unmountResourceFiber.
    const renamedPlugin = patchAssistantUiTapUnmount('build')
    invokePluginHook(renamedPlugin.buildStart)
    const fakePath = '/node_modules/@assistant-ui/tap/dist/hooks/useResources.js'
    const result = invokePluginHook(
      renamedPlugin.transform,
      'export function useResources() { renamedUnmount(fiber); }',
      fakePath
    )
    expect(result).toBeNull()
    expect(() => invokePluginHook(renamedPlugin.buildEnd)).toThrow(
      /did not apply during build.*0 unguarded unmountResourceFiber\(\) call sites matched/
    )

    // Case 3: earlier build error is never masked.
    expect(() => invokePluginHook(noMatchPlugin.buildEnd, new Error('earlier syntax error'))).not.toThrow()

    // Case 4: dev/serve mode does not throw in buildEnd.
    const servePlugin = patchAssistantUiTapUnmount('serve')
    invokePluginHook(servePlugin.buildStart)
    expect(() => invokePluginHook(servePlugin.buildEnd)).not.toThrow()
  })
})
