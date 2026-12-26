import assert from 'node:assert/strict'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'

import { test } from 'vitest'

import { uncachedStylesheets, vitestModuleCacheDir } from './vitest-module-cache.mjs'

function setup() {
  const repo = fs.mkdtempSync(path.join(os.tmpdir(), 'vitest-module-cache-'))
  const root = path.join(repo, 'apps/desktop')

  const write = (name, text = '') => {
    const file = path.join(root, name)
    fs.mkdirSync(path.dirname(file), { recursive: true })
    fs.writeFileSync(file, text)
  }

  write('../../node_modules/.pnpm/lock.yaml', 'installed: 1')
  write('tsconfig.json', '{}')
  write('src/menu.tsx', 'export const Menu = 1')
  write('../shared/src/index.ts')

  return {
    root,
    write,
    dir: (env = {}) => vitestModuleCacheDir(root, { env }),
    cleanup: () => fs.rmSync(repo, { recursive: true, force: true })
  }
}

test('edited modules and new test files keep the cache; anything that changes resolution or the toolchain starts a new one', () => {
  const t = setup()

  try {
    const first = t.dir()
    t.write('src/menu.tsx', 'export const Menu = 2') // the module's own key covers its text
    t.write('src/menu.test.tsx')
    assert.equal(t.dir(), first)

    const seen = new Set([first])

    for (const change of [
      () => t.write('src/menu/index.tsx'), // './menu' may now mean another file
      () => fs.rmSync(path.join(t.root, 'src/menu.tsx')),
      () => t.write('../shared/src/color.ts'),
      () => t.write('tsconfig.json', '{"compilerOptions":{}}'),
      () => t.write('vite.config.ts', 'export default {}'),
      () => t.write('../../node_modules/.pnpm/lock.yaml', 'installed: 2')
    ]) {
      change()
      const next = t.dir()
      assert.ok(!seen.has(next), String(change))
      seen.add(next)
    }
  } finally {
    t.cleanup()
  }
})

test('CI and a checkout without a pnpm install run without the cache', () => {
  const t = setup()

  try {
    assert.equal(t.dir({ CI: 'true' }), undefined)
    fs.rmSync(path.join(t.root, '../../node_modules'), { recursive: true })
    assert.equal(t.dir(), undefined)
    assert.equal(fs.existsSync(path.join(t.root, 'node_modules')), false)
  } finally {
    t.cleanup()
  }
})

test('idle caches are pruned; one another run may still be reading is kept', () => {
  const t = setup()

  try {
    const cacheRoot = path.dirname(t.dir())
    const hour = 60 * 60 * 1000

    for (const [name, idle] of Object.entries({ busy: 0, a: 2 * hour, old: 100 * hour })) {
      fs.mkdirSync(path.join(cacheRoot, name))
      const used = new Date(Date.now() - idle)
      fs.utimesSync(path.join(cacheRoot, name), used, used)
    }

    const current = path.basename(t.dir())
    assert.deepEqual(fs.readdirSync(cacheRoot).sort(), [current, 'busy'].sort())
  } finally {
    t.cleanup()
  }
})

test('stylesheets are never cached, whatever their query', () => {
  let keyOf
  uncachedStylesheets.configureVitest({ experimental_defineCacheKeyGenerator: generator => (keyOf = generator) })
  assert.equal(keyOf({ id: '/src/styles.css' }), false)
  assert.equal(keyOf({ id: '/src/styles.css?inline' }), false)
  assert.equal(keyOf({ id: '/src/menu.tsx' }), undefined)
})
