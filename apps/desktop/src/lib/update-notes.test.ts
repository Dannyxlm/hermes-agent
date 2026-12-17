import { afterEach, describe, expect, it, vi } from 'vitest'

import {
  compareStableSemver,
  extractOfficialStableTag,
  extractReleaseHighlights,
  fetchManagedStableSummary,
  formatStableTag,
  latestMergedPrTitles,
  resetManagedStableReleasesCacheForTests,
  summarizeStableReleases,
  updateNotesSource
} from './update-notes'

afterEach(() => {
  resetManagedStableReleasesCacheForTests()
  vi.unstubAllGlobals()
})

describe('update notes', () => {
  it('summarizes a release as its highlight headlines, and falls back to the first bullet list', () => {
    const major = [
      '# Hermes Agent v0.22.0',
      '> The Threshold Release.',
      '## ✨ Highlights',
      '- **A first launch that sets itself up** — Open the desktop app ([#1](https://x/pull/1) — @a)',
      '- **Connectors: Hermes works inside your apps** — The agent can now act.',
      '- Plain [linked](https://x) bullet with `code` ([#2](https://x/pull/2))',
      '## ⚠️ Upgrade notes',
      '- **Python 3.14 is the runtime** for managed installs.'
    ].join('\n')

    const patch = [
      '**What this patch ships:**',
      '- **Updates now follow tagged releases.** A source install updates to releases.',
      '- **Reasoning survives resume.** Signed thinking replays.',
      '## Updating',
      '- Desktop app: updates itself.'
    ].join('\n')

    expect(extractReleaseHighlights(major)).toEqual([
      'A first launch that sets itself up',
      'Connectors: Hermes works inside your apps',
      'Plain linked bullet with code'
    ])
    expect(extractReleaseHighlights(patch)).toEqual(['Updates now follow tagged releases', 'Reasoning survives resume'])
    expect(
      extractReleaseHighlights(
        '## Updating\r\n- Docker: pull :stable\r\n## Security Fixes\r\n**Auth**\r\n- Spoofed headers reset limits (#1)'
      )
    ).toEqual(['Spoofed headers reset limits'])
    // The dialog clamps the display; the item keeps its whole text for hover.
    expect(extractReleaseHighlights(`## Highlights\n- **${'word '.repeat(60).trim()}**`)[0]).toHaveLength(299)
  })

  it('lists the newest merged PRs, pinned to the update when its commit list is complete', () => {
    const pulls = [
      { title: 'closed unmerged', merged_at: null, merge_commit_sha: 'aaaaaaa1' },
      { title: 'older', merged_at: '2026-10-14T01:00:00Z', merge_commit_sha: 'bbbbbbb1' },
      { title: 'newest', merged_at: '2026-10-14T03:00:00Z', merge_commit_sha: 'ccccccc1' },
      { title: 'installed already', merged_at: '2026-10-13T00:00:00Z', merge_commit_sha: 'ddddddd1' }
    ]

    expect(latestMergedPrTitles(pulls, [], null)).toEqual(['newest', 'older', 'installed already'])
    // Backend rows carry 7-char SHAs; the update holds only these two commits.
    expect(latestMergedPrTitles(pulls, [{ sha: 'ccccccc' }, { sha: 'bbbbbbb' }], 2)).toEqual(['newest', 'older'])
    // An incomplete list (more behind than listed) cannot exclude anything.
    expect(latestMergedPrTitles(pulls, [{ sha: 'ccccccc' }], 300)).toHaveLength(3)

    expect(updateNotesSource({ channel: 'stable', sourceVersion: '0.22.0' })).toEqual({
      kind: 'release',
      tag: 'v0.22.0'
    })
    expect(updateNotesSource({ branch: 'main' })).toEqual({ kind: 'prs' })
    expect(updateNotesSource({ branch: 'my-feature' })).toBeNull()
    expect(updateNotesSource({ branch: 'my-feature', channel: 'main' })).toBeNull()
    expect(updateNotesSource({ channel: 'main' })).toEqual({ kind: 'prs' })
    expect(updateNotesSource({ channel: 'stable', rollback: true, sourceVersion: '0.21.0' })).toBeNull()
  })

  it('extracts highlights from full NousResearch v1.0.6 prose+bullets and window-rollup patch notes without collapsing category labels', () => {
    const fullV106 = [
      '# Hermes Agent v1.0.6',
      '',
      '## Mobile push notifications on Hermes Cloud',
      '',
      'Pairing could succeed while Team Gateway left push notifications disconnected.',
      '',
      '## Desktop downloads',
      '| Platform | Installer |',
      '|---|---|',
      '| macOS | [Download](https://example.com) |',
      '',
      '## Also in this patch',
      '',
      '- **Desktop:** Hermes tells you when it has recovered from a crash.',
      '- **Chat:** Hermes shrinks inline images and guards against resetting the session when a provider rejects an oversized request ([#167519](https://github.com/NousResearch/hermes-agent/pull/167519)).',
      '- **Terminal:** Gateway timeout messages explain what didn’t answer instead of showing an internal method name.',
      '',
      '## Updating',
      '- **CLI:** Run `hermes update`.'
    ].join('\n')

    const v104 = [
      '# Hermes Agent v1.0.4',
      '> Patch release. This tag rolls up the ~146 PRs merged since v1.0.3.',
      '## Desktop downloads',
      '| Platform | Installer |',
      '## About this release',
      'Also in the window, undocumented here on purpose: composer autocomplete from past prompts (a; b), like the CLI; model lists that refresh when opened; live mic words and a waveform in voice calls; and more.'
    ].join('\n')

    expect(extractReleaseHighlights(fullV106)).toEqual([
      'Mobile push notifications on Hermes Cloud',
      'Desktop: Hermes tells you when it has recovered from a crash',
      'Chat: Hermes shrinks inline images and guards against resetting the session when a provider rejects an oversized request',
      'Terminal: Gateway timeout messages explain what didn’t answer instead of showing an internal method name'
    ])
    expect(extractReleaseHighlights('- **Chat**: keeps full colon-after-bold text')).toEqual([
      'Chat: keeps full colon-after-bold text'
    ])
    expect(extractReleaseHighlights(v104)).toEqual([
      'Composer autocomplete from past prompts (a; b), like the CLI',
      'Model lists that refresh when opened',
      'Live mic words and a waveform in voice calls'
    ])
  })

  it('retains the last good stable release cache when a forced refresh fails', async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify([
            {
              tag_name: 'v1.0.6',
              prerelease: false,
              draft: false,
              html_url: 'https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.6',
              body: '## Mobile push notifications on Hermes Cloud\nFixed relay push.'
            }
          ]),
          { status: 200 }
        )
      )
      .mockRejectedValueOnce(new Error('offline'))

    vi.stubGlobal('fetch', fetchMock)

    const first = await fetchManagedStableSummary('v1.0.2')
    expect(first?.latestTag).toBe('v1.0.6')
    expect(first?.releasesBehind).toBe(1)

    const forcedDuringOutage = await fetchManagedStableSummary('v1.0.2', { force: true })
    expect(forcedDuringOutage?.latestTag).toBe('v1.0.6')
    expect(forcedDuringOutage?.highlights).toEqual(['Mobile push notifications on Hermes Cloud'])
  })

  it('summarizes official stable releases since the running tag while ignoring canaries and CalVer tags', () => {
    expect(formatStableTag('1.0.2+1036.gabcdef1')).toBe('v1.0.2')
    expect(formatStableTag('v2026.8.27')).toBeNull()
    expect(compareStableSemver('v1.0.6', 'v1.0.2')).toBeGreaterThan(0)
    expect(
      extractOfficialStableTag({
        currentVersion: '0.23.6+1036.gabcdef1',
        managedSource: { officialReleaseTag: 'v1.0.2' }
      })
    ).toBe('v1.0.2')

    const releases = [
      {
        tag_name: 'canary.20261217T064500Z-v1.0.6',
        prerelease: true,
        draft: false,
        body: '## Canary only'
      },
      {
        tag_name: 'v2026.8.27',
        prerelease: false,
        draft: false,
        body: '## Old CalVer'
      },
      {
        tag_name: 'v1.0.6',
        prerelease: false,
        draft: false,
        html_url: 'https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.6',
        body: '# Hermes Agent v1.0.6\n## Mobile push notifications on Hermes Cloud\nFixed relay push.'
      },
      {
        tag_name: 'v1.0.4',
        prerelease: false,
        draft: false,
        html_url: 'https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.4',
        body: 'Also in the window, undocumented here on purpose: composer autocomplete; model lists refresh on open.'
      },
      {
        tag_name: 'v1.0.2',
        prerelease: false,
        draft: false,
        body: '## Highlights\n- **Already installed feature**'
      }
    ]

    const behind = summarizeStableReleases(releases, 'v1.0.2')
    expect(behind).toEqual({
      currentTag: 'v1.0.2',
      highlights: [
        'Mobile push notifications on Hermes Cloud',
        'Composer autocomplete',
        'Model lists refresh on open'
      ],
      latestTag: 'v1.0.6',
      releasesBehind: 2,
      releaseUrl: 'https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.6'
    })

    const current = summarizeStableReleases(releases, 'v1.0.6')
    expect(current).toEqual({
      currentTag: 'v1.0.6',
      highlights: [],
      latestTag: 'v1.0.6',
      releasesBehind: 0,
      releaseUrl: 'https://github.com/NousResearch/hermes-agent/releases/tag/v1.0.6'
    })
  })
})
