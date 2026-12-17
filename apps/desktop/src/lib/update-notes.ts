/**
 * "What's in this update" for the updates overlay, read from public GitHub.
 *
 * Stable channel: the release's own notes (Highlights headlines, else its first
 * bullet list). Main: the newest merged PR titles. Both are best-effort; the
 * caller keeps the commit changelog when nothing comes back.
 */

import type { DesktopManagedStableSummary } from '@/global'

const REPOSITORY = 'NousResearch/hermes-agent'
const API = `https://api.github.com/repos/${REPOSITORY}`
const SITE = `https://github.com/${REPOSITORY}`
const MAX_ITEMS = 5
// Recent merges move constantly; re-read them, but not on every dialog open.
const PULLS_TTL_MS = 10 * 60_000
// Official stable releases change infrequently; cache for 15 minutes unless forced.
const STABLE_RELEASES_TTL_MS = 15 * 60_000
// Back off briefly after a failed GitHub read so offline checks don't stall every poll.
const STABLE_RELEASES_FAILURE_TTL_MS = 60_000
const STABLE_RELEASES_TIMEOUT_MS = 4000
const STABLE_TAG_RE = /^v?(\d+)\.(\d+)\.(\d+)(?:\+.*)?$/

export type UpdateNotesSource = { kind: 'release'; tag: null | string } | { kind: 'prs' }

export interface GitHubReleaseRow {
  body?: null | string
  draft?: boolean
  html_url?: null | string
  prerelease?: boolean
  published_at?: null | string
  tag_name?: null | string
}

interface NotesStatus {
  branch?: string
  channel?: string
  commits?: readonly { sha?: string }[]
  behind?: null | number
  currentSha?: string
  latestTag?: null | string
  rollback?: boolean
  sourceVersion?: string
  targetSha?: string
}

interface PullRow {
  title?: string
  merged_at?: null | string
  merge_commit_sha?: null | string
}

/** The release a stable update installs: packaged feeds name a tag, source checks a version. */
export function updateReleaseTag(status: NotesStatus): null | string {
  return status.latestTag || (status.channel === 'stable' && status.sourceVersion ? `v${status.sourceVersion}` : null)
}

/** Which notes describe this update; null when neither fits (custom branch, canary, rollback). */
export function updateNotesSource(status: NotesStatus): null | UpdateNotesSource {
  if (status.rollback) {
    return null
  }

  if (status.channel === 'stable') {
    return { kind: 'release', tag: updateReleaseTag(status) }
  }

  // A named branch decides on its own; only a branch-less status (packaged feed) goes by channel.
  return (status.branch ?? status.channel) === 'main' ? { kind: 'prs' } : null
}

const isSha = (value?: string): value is string => Boolean(value && /^[0-9a-f]{7,40}$/i.test(value))

/** Where "more info" lives: the release page, or the compare view of exactly this update. */
export function updateNotesUrl(source: UpdateNotesSource, status: NotesStatus): string {
  if (source.kind === 'release') {
    return source.tag ? `${SITE}/releases/tag/${encodeURIComponent(source.tag)}` : `${SITE}/releases/latest`
  }

  return isSha(status.currentSha) && isSha(status.targetSha)
    ? `${SITE}/compare/${status.currentSha}...${status.targetSha}`
    : `${SITE}/commits/main`
}

// Full text: the dialog clamps the display and keeps the whole item for hover.
function plain(markdown: string): string {
  return markdown
    .replace(/\s+/g, ' ')
    .trim()
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/\*\*|__|`/g, '')
    .replace(/\s*\([^()]*#\d+[^()]*\)[\s.:;,]*$/, '')
    .replace(/[\s.:;,]+$/, '')
}

// How-to-install and credits sections are not "what changed".
const SKIPPED_SECTION = /updating|upgrad|install|contributor|changelog/i
const SKIPPED_PROSE_HEADING =
  /updating|upgrad|install|contributor|changelog|downloads?|about this release|windows app on|also in this patch|what's new|highlights/i

function extractBulletHeadline(bulletText: string): string {
  const boldLead = /^\*\*(.+?)\*\*(.*)$/.exec(bulletText)

  // A bold lead-in is the item's own headline unless it is a category label like "**Desktop:** ..."
  // or "**Chat**: ...", which needs the description after the colon to mean anything.
  if (boldLead && !boldLead[1]!.trim().endsWith(':') && !boldLead[2]!.trimStart().startsWith(':')) {
    return plain(boldLead[1]!)
  }

  return plain(bulletText)
}

function sentenceCase(text: string): string {
  return text ? `${text[0]!.toUpperCase()}${text.slice(1)}` : text
}

/** Split semicolon-separated highlights without breaking parenthetical notes like "(a; b)". */
function splitTopLevelSemicolons(text: string): string[] {
  const parts: string[] = []
  let depth = 0
  let start = 0

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i]

    if (ch === '(') {
      depth += 1
    } else if (ch === ')' && depth > 0) {
      depth -= 1
    } else if (ch === ';' && depth === 0) {
      parts.push(text.slice(start, i))
      start = i + 1
    }
  }

  parts.push(text.slice(start))

  return parts
}

/** Fallback for patch releases whose changes live in an "Also in the window: a; b; c" summary. */
function extractWindowRollupItems(lines: readonly string[], max: number): string[] {
  const items: string[] = []

  for (const line of lines) {
    const match = /^Also in the window(?:,\s*[^:]+)?:\s*(.+)$/i.exec(line.trim())

    if (!match) {
      continue
    }

    for (const rawPart of splitTopLevelSemicolons(match[1]!)) {
      const cleaned = plain(rawPart).replace(/^and\s+/i, '')

      if (!cleaned || /^(more|etc|others?)$/i.test(cleaned)) {
        continue
      }

      if (items.push(sentenceCase(cleaned)) >= max) {
        return items
      }
    }
  }

  return items
}

/** Fallback for focused prose releases (e.g. a single `## Feature heading` section or blockquote). */
function extractProseReleaseItems(lines: readonly string[], max: number): string[] {
  const items: string[] = []

  for (const line of lines) {
    const heading = /^#{2,4}\s+(.+)$/.exec(line.trim())

    if (!heading || SKIPPED_PROSE_HEADING.test(heading[1]!)) {
      continue
    }

    const text = plain(heading[1]!)

    if (text && items.push(text) >= max) {
      return items
    }
  }

  if (items.length > 0) {
    return items
  }

  for (const line of lines) {
    const quote = /^>\s+(.+)$/.exec(line.trim())

    if (!quote || /^\[!/.test(quote[1]!) || /published with waived test/i.test(quote[1]!)) {
      continue
    }

    const text = plain(quote[1]!)

    if (text && items.push(text) >= max) {
      break
    }
  }

  return items
}

/** Up to five headlines: the Highlights section's bullets, else the body's first change list
 *  (preserving any earlier prose-only feature heading), falling back to "Also in the window"
 *  rollups or non-download section headlines. */
export function extractReleaseHighlights(body: string, max = MAX_ITEMS): string[] {
  const lines = body.split(/\r?\n/)
  const start = lines.findIndex(line => /^#{1,6}\s.*highlights/i.test(line))
  const items: string[] = []
  const proseSectionHeadings: string[] = []
  let skipped = false
  let pendingProseHeading: null | string = null
  let pendingHeadingHasProse = false
  let pendingHeadingHasBullets = false

  const flushProseHeading = () => {
    if (pendingProseHeading && pendingHeadingHasProse && !pendingHeadingHasBullets) {
      proseSectionHeadings.push(pendingProseHeading)
    }
    pendingProseHeading = null
    pendingHeadingHasProse = false
    pendingHeadingHasBullets = false
  }

  for (const line of start >= 0 ? lines.slice(start + 1) : lines) {
    const heading = /^#{1,6}\s+(.*)$/.exec(line)

    if (heading) {
      flushProseHeading()

      if (start >= 0 || items.length > 0) {
        break
      }

      skipped = SKIPPED_SECTION.test(heading[1])
      const isSectionHeading = /^#{2,4}\s+/.test(line)
      const cleanedHeading = plain(heading[1])
      pendingProseHeading =
        start < 0 && isSectionHeading && cleanedHeading && !SKIPPED_PROSE_HEADING.test(heading[1])
          ? cleanedHeading
          : null

      continue
    }

    const bullet = skipped ? null : /^[-*]\s+(.+)$/.exec(line)

    if (!bullet) {
      const trimmed = line.trim()
      if (pendingProseHeading && trimmed && !trimmed.startsWith('|') && !trimmed.startsWith('<!--')) {
        pendingHeadingHasProse = true
      }

      continue
    }

    pendingHeadingHasBullets = true
    const text = extractBulletHeadline(bullet[1])

    if (text && items.push(text) >= max) {
      break
    }
  }

  flushProseHeading()

  if (items.length > 0) {
    if (start < 0 && proseSectionHeadings.length > 0) {
      return [...proseSectionHeadings, ...items].slice(0, max)
    }

    return items
  }

  const rollup = extractWindowRollupItems(lines, max)

  if (rollup.length > 0) {
    return rollup
  }

  return extractProseReleaseItems(lines, max)
}

/** Parse a stable semver tag like `v1.0.6` or `1.0.2+1036.g3c345fd`; ignores CalVer (`v2026.*`) and prereleases. */
export function parseStableSemver(value?: null | string): readonly [number, number, number] | null {
  const trimmed = value?.trim()

  if (!trimmed) {
    return null
  }

  const match = STABLE_TAG_RE.exec(trimmed)

  if (!match) {
    return null
  }

  const major = Number(match[1])
  const minor = Number(match[2])
  const patch = Number(match[3])

  if (!Number.isSafeInteger(major) || major >= 2000) {
    return null
  }

  return [major, minor, patch]
}

export function formatStableTag(value?: null | string): string | null {
  const parsed = parseStableSemver(value)

  return parsed ? `v${parsed[0]}.${parsed[1]}.${parsed[2]}` : null
}

export function compareStableSemver(a: string, b: string): number {
  const pa = parseStableSemver(a)
  const pb = parseStableSemver(b)

  if (!pa || !pb) {
    return 0
  }

  return pa[0] - pb[0] || pa[1] - pb[1] || pa[2] - pb[2]
}

export function extractOfficialStableTag(
  status: { currentVersion?: string; managedSource?: { officialReleaseTag?: null | string } } | null | undefined
): string | null {
  return formatStableTag(status?.managedSource?.officialReleaseTag) ?? formatStableTag(status?.currentVersion)
}

/** Summarize official stable releases relative to `currentTag` (e.g. `v1.0.2` → `v1.0.6`),
 *  gathering up to `maxHighlights` across all newer releases newest-first. */
export function summarizeStableReleases(
  releases: readonly GitHubReleaseRow[],
  currentTag: null | string,
  maxHighlights = MAX_ITEMS
): DesktopManagedStableSummary | null {
  const stable = releases
    .filter(release => !release.draft && !release.prerelease)
    .map(release => ({
      body: String(release.body ?? ''),
      tag: formatStableTag(release.tag_name),
      url: typeof release.html_url === 'string' && release.html_url.startsWith(`${SITE}/`) ? release.html_url : null
    }))
    .filter((entry): entry is { body: string; tag: string; url: null | string } => entry.tag !== null)
    .sort((a, b) => compareStableSemver(b.tag, a.tag))

  // Dedupe tags in case the API page repeats an entry.
  const unique: { body: string; tag: string; url: null | string }[] = []
  const seenTags = new Set<string>()

  for (const entry of stable) {
    if (!seenTags.has(entry.tag)) {
      seenTags.add(entry.tag)
      unique.push(entry)
    }
  }

  const latest = unique[0]

  if (!latest) {
    return null
  }

  const normalizedCurrent = formatStableTag(currentTag)
  const newer = normalizedCurrent
    ? unique.filter(entry => compareStableSemver(entry.tag, normalizedCurrent) > 0)
    : [latest]

  const highlights: string[] = []
  const seenItems = new Set<string>()

  for (const entry of newer) {
    const remaining = maxHighlights - highlights.length

    if (remaining <= 0) {
      break
    }

    for (const item of extractReleaseHighlights(entry.body, remaining)) {
      const key = item.toLowerCase()

      if (!seenItems.has(key)) {
        seenItems.add(key)
        highlights.push(item)

        if (highlights.length >= maxHighlights) {
          break
        }
      }
    }
  }

  return {
    currentTag: normalizedCurrent,
    highlights,
    latestTag: latest.tag,
    releasesBehind: normalizedCurrent ? newer.length : 0,
    releaseUrl: latest.url ?? `${SITE}/releases/tag/${encodeURIComponent(latest.tag)}`
  }
}

/**
 * The newest merged PRs. A complete commit list pins them to this update exactly
 * (a merged PR's merge_commit_sha is a commit on main); otherwise the newest
 * merges stand in for it.
 */
export function latestMergedPrTitles(
  pulls: readonly PullRow[],
  commits: readonly { sha?: string }[],
  behind: null | number | undefined,
  max = MAX_ITEMS
): string[] {
  const shas = commits.map(commit => commit.sha).filter(isSha)
  const complete = shas.length > 0 && behind === shas.length

  return pulls
    .filter(pull => pull.merged_at && pull.title?.trim())
    .filter(pull => !complete || shas.some(sha => pull.merge_commit_sha?.startsWith(sha)))
    .sort((a, b) => String(b.merged_at).localeCompare(String(a.merged_at)))
    .slice(0, max)
    .map(pull => (pull.title ?? '').replace(/\s+/g, ' ').trim())
}

async function getJson(url: string, timeoutMs = 8000): Promise<unknown> {
  const response = await fetch(url, {
    headers: { Accept: 'application/vnd.github+json' },
    signal: AbortSignal.timeout(timeoutMs)
  })

  if (!response.ok) {
    throw new Error(`GitHub answered ${response.status} for ${url}`)
  }

  return response.json()
}

const releases = new Map<string, Promise<string[]>>()
let pulls: null | { at: number; rows: Promise<readonly PullRow[]> } = null
let stableReleasesCache: null | { at: number; rows: Promise<readonly GitHubReleaseRow[]> } = null
let stableReleasesLastGood: null | { at: number; rows: readonly GitHubReleaseRow[] } = null
let stableReleasesFailedAt = 0

export function resetManagedStableReleasesCacheForTests(): void {
  stableReleasesCache = null
  stableReleasesLastGood = null
  stableReleasesFailedAt = 0
}

function recentStableReleases(force = false): Promise<readonly GitHubReleaseRow[]> {
  const now = Date.now()

  if (!force && stableReleasesCache && now - stableReleasesCache.at <= STABLE_RELEASES_TTL_MS) {
    return stableReleasesCache.rows
  }

  if (!force && stableReleasesFailedAt && now - stableReleasesFailedAt <= STABLE_RELEASES_FAILURE_TTL_MS) {
    return stableReleasesLastGood ? Promise.resolve(stableReleasesLastGood.rows) : Promise.reject(new Error('backed off'))
  }

  const rows = getJson(`${API}/releases?per_page=50`, STABLE_RELEASES_TIMEOUT_MS).then(
    (json): readonly GitHubReleaseRow[] => {
      const parsed = Array.isArray(json) ? (json as readonly GitHubReleaseRow[]) : []
      stableReleasesLastGood = { at: Date.now(), rows: parsed }
      stableReleasesFailedAt = 0

      return parsed
    }
  )

  stableReleasesCache = { at: now, rows }
  rows.catch(() => {
    stableReleasesFailedAt = Date.now()

    if (stableReleasesCache?.rows === rows) {
      stableReleasesCache = stableReleasesLastGood
        ? { at: stableReleasesLastGood.at, rows: Promise.resolve(stableReleasesLastGood.rows) }
        : null
    }
  })

  return rows.catch(error => {
    if (stableReleasesLastGood) {
      return stableReleasesLastGood.rows
    }

    throw error
  })
}

/** Fetch public official stable releases and compare against `currentTag`; null when unreachable. */
export function fetchManagedStableSummary(
  currentTag: null | string,
  options?: { force?: boolean }
): Promise<DesktopManagedStableSummary | null> {
  return recentStableReleases(options?.force === true)
    .then(rows => summarizeStableReleases(rows, currentTag))
    .catch(() => null)
}

function recentPulls(): Promise<readonly PullRow[]> {
  if (!pulls || Date.now() - pulls.at > PULLS_TTL_MS) {
    // Recently updated closed PRs hold the newest merges; one request, no auth.
    const rows = getJson(`${API}/pulls?state=closed&base=main&sort=updated&direction=desc&per_page=100`).then(
      (json): readonly PullRow[] => (Array.isArray(json) ? json : [])
    )

    pulls = { at: Date.now(), rows }
    rows.catch(() => {
      pulls = null
    })
  }

  return pulls.rows
}

function releaseHighlights(tag: null | string): Promise<string[]> {
  const key = tag ?? 'latest'
  const cached = releases.get(key)

  if (cached) {
    return cached
  }

  const pending = getJson(tag ? `${API}/releases/tags/${encodeURIComponent(tag)}` : `${API}/releases/latest`).then(
    release => extractReleaseHighlights(String((release as { body?: unknown })?.body ?? ''))
  )

  releases.set(key, pending)
  pending.catch(() => releases.delete(key))

  return pending
}

/** The notes' items; [] when GitHub is unreachable or has none. Merged PRs are filtered per status. */
export function fetchUpdateNoteItems(source: UpdateNotesSource, status: NotesStatus): Promise<string[]> {
  const items =
    source.kind === 'release'
      ? releaseHighlights(source.tag)
      : recentPulls().then(rows => latestMergedPrTitles(rows, status.commits ?? [], status.behind))

  return items.catch(() => [])
}
