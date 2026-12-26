import crypto from 'node:crypto'
import fs from 'node:fs'
import path from 'node:path'

// Files whose text decides how a module is transformed or resolved, besides the module itself.
// Vitest's own key already holds the module's id and text, NODE_ENV, the resolved aliases and the
// text of vite.config.ts and its local imports; these are the inputs it does not see.
const TOOLCHAIN = [
  '../../node_modules/.pnpm/lock.yaml', // what is installed, not what the checkout asks for
  '../../pnpm-lock.yaml',
  'package.json',
  'tsconfig.json',
  'tsconfig.electron.json',
  'vite.config.ts',
  'vitest.config.ts',
  '../shared/package.json',
  '../shared/tsconfig.json'
]

const SOURCE_ROOTS = ['src', 'electron', 'e2e', 'scripts', '../shared/src']
const MAX_IDLE_MS = 3 * 24 * 60 * 60 * 1000
const KEEP = 2 // about 80 MB each

const read = file => {
  try {
    return fs.readFileSync(file)
  } catch {
    return ''
  }
}

/** Every path an import may resolve to. A cached module holds its imports already resolved, so a
 *  file added, moved or removed must not meet modules transformed before it. Nothing resolves to
 *  a test file, so adding one keeps the cache. */
function sourcePaths(root) {
  return SOURCE_ROOTS.flatMap(dir => {
    const base = path.join(root, dir)

    return fs.existsSync(base) ? fs.readdirSync(base, { recursive: true }).map(name => `${dir}/${name}`) : []
  })
    .filter(name => !/\.test\.[cm]?[jt]sx?$/.test(name))
    .sort()
}

/** Drop the caches of earlier toolchains and file lists: all but the newest few, and any left idle. */
function prune(cacheRoot, current) {
  const others = fs
    .readdirSync(cacheRoot)
    .filter(name => name !== current)
    .map(name => ({ dir: path.join(cacheRoot, name), used: fs.statSync(path.join(cacheRoot, name)).mtimeMs }))
    .sort((a, b) => b.used - a.used)

  for (const [index, { dir, used }] of others.entries()) {
    const idle = Date.now() - used

    // An hour's grace: another run may still be reading it.
    if (idle > MAX_IDLE_MS || (index >= KEEP - 1 && idle > 60 * 60 * 1000)) {
      fs.rmSync(dir, { recursive: true, force: true })
    }
  }
}

/**
 * Where this run may keep transformed modules on disk, or undefined for no cache.
 *
 * One test file loads ~1,300 modules, and transforming them (the React Compiler above all) took
 * ~14 s before a 0.3 s test ran, again on every run. CI never reads the cache, so its verdict
 * always comes from a fresh transform.
 *
 * @param {string} root the desktop package
 * @param {{ env?: Record<string, string | undefined>, cacheRoot?: string }} [options]
 * @returns {string | undefined}
 */
export function vitestModuleCacheDir(
  root,
  { env = process.env, cacheRoot = path.join(root, 'node_modules/.cache/hermes-vitest-modules') } = {}
) {
  if (env.CI || !fs.existsSync(path.join(root, TOOLCHAIN[0]))) {
    return undefined
  }

  const digest = crypto.createHash('sha256')

  for (const file of TOOLCHAIN) {
    digest.update(read(path.join(root, file))).update('\0')
  }

  digest.update(sourcePaths(root).join('\0'))
  const generation = digest.digest('hex').slice(0, 16)
  const dir = path.join(cacheRoot, generation)

  try {
    fs.mkdirSync(dir, { recursive: true })
    fs.utimesSync(dir, new Date(), new Date()) // reads do not touch it; pruning goes by last use
    prune(cacheRoot, generation)
  } catch {
    return undefined // a read-only or full disk: run without the cache
  }

  return dir
}

/** A stylesheet is built from other files (`@import`, Tailwind's scan of every source): never cached. */
export const uncachedStylesheets = {
  name: 'hermes:vitest-uncached-stylesheets',
  configureVitest({ experimental_defineCacheKeyGenerator }) {
    experimental_defineCacheKeyGenerator(({ id }) => (/\.css(?:$|\?)/.test(id) ? false : undefined))
  }
}
