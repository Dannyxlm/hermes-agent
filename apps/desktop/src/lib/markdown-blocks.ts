import { parseMarkdownIntoBlocks } from '@assistant-ui/react-streamdown'

/**
 * Block splitting for the streaming markdown pipeline, without re-lexing the
 * whole message on every token flush.
 *
 * `parseMarkdownIntoBlocks` is a full `marked` lex of the entire text —
 * measured 3.4–9.6ms per call at 64–192KB. During streaming every flush is a
 * new string, so the stock splitter pays that O(full-text) cost ~30×/s on
 * long replies. Two caches remove it:
 *
 * 1. Exact-string cache — a cache hit returns the same block array. This is
 *    identity, not just cost: `parseMarkdownIntoBlocks` builds a fresh array
 *    every call, and Streamdown keys its per-block memos on the array, so a
 *    new array identity for unchanged text makes every Streamdown re-render
 *    itself and re-render every Block under it. Short messages used to skip
 *    the cache on the theory that re-lexing them was cheap — the lex is, but
 *    the churn it caused was not (measured: ~105 self-renders of Streamdown
 *    across five idle tiles in six seconds, cascading into 800 Block renders
 *    with nothing streaming). Every length is cached now; a streaming-only
 *    prefix leaves it once its lineage grows past it (see rememberAppend).
 * 2. Streaming-append cache — when the new text starts with a recently parsed
 *    text (the token-append case), the previous parse's blocks are reused up
 *    to a settled boundary and only the suffix is lexed. The boundary drops
 *    the previous parse's trailing whitespace-only blocks AND its last content
 *    block, because appended text can retroactively change how that last
 *    block parses (open fence, list/table continuation, setext underline, a
 *    lazy blockquote line). Blocks before it are separated by settled blank
 *    lines and cannot be affected. Cross-block reference links can't regress:
 *    Streamdown renders each block as an independent markdown document
 *    already. Verified property: `blocks.join('') === text`, and incremental
 *    output is asserted byte-identical to a full lex in tests across fences,
 *    lists, tables, setext headings, blockquotes, and HTML blocks.
 *
 * Any doubt — no prefix match, reconstruction mismatch — falls back to the
 * full lex, i.e. exactly the previous behavior.
 */

const EXACT_CACHE_MAX = 256
const exactCache = new Map<string, { blocks: string[]; settled: boolean }>()

// Streaming messages grow monotonically, and only a handful stream at once
// (main reply + reasoning part, maybe a tile). A tiny ring is enough; each
// entry holds the last parse for one growing text lineage alongside its
// precomputed settled prefix (dropping the last 2 content blocks for Setext
// underline safety) so each streaming append avoids O(blocks) rescans and
// O(prefix) slice copies.
const APPEND_CACHE_MAX = 4
const APPEND_CACHE_MIN_LENGTH = 512

interface AppendCacheEntry {
  blocks: string[]
  settledBlocks: string[]
  settledLength: number
  text: string
  valid: boolean
}

const appendCache: AppendCacheEntry[] = []

function computeSettledPrefix(
  text: string,
  blocks: string[]
): Pick<AppendCacheEntry, 'settledBlocks' | 'settledLength' | 'valid'> {
  let totalLength = 0

  for (const block of blocks) {
    totalLength += block.length
  }

  if (totalLength !== text.length) {
    return { settledBlocks: [], settledLength: 0, valid: false }
  }

  // Settled boundary: drop the last TWO content blocks (skipping any
  // whitespace-only blocks around them). Dropping only the single last content
  // block is unsound: appended text can retroactively merge the previous
  // parse's last two blocks into one. The trigger is a trailing Setext
  // underline — `marked` only treats `-`/`=` as an underline for the paragraph
  // ABOVE it, so a settled `"#e\n5\n-"` lexes as ["#e\n", "5\n-"], but growing
  // the tail to `"#e\n5\n-p2=kj:c"` collapses both into one paragraph. The
  // block before the last is the deepest an append can reach (the underline
  // consumes exactly one preceding block), so re-lexing the last two is safe;
  // earlier blocks are fenced off by settled blank lines.
  let keep = blocks.length

  for (let dropped = 0; dropped < 2 && keep > 0; dropped += 1) {
    while (keep > 0 && !blocks[keep - 1].trim()) {
      keep -= 1
    }

    if (keep > 0) {
      keep -= 1
    }
  }

  if (keep === 0) {
    return { settledBlocks: [], settledLength: 0, valid: true }
  }

  const settledBlocks = blocks.slice(0, keep)
  let settledLength = 0

  for (const block of settledBlocks) {
    settledLength += block.length
  }

  if (settledLength > text.length) {
    return { settledBlocks: [], settledLength: 0, valid: false }
  }

  return { settledBlocks, settledLength, valid: true }
}

function rememberAppend(text: string, blocks: string[]): void {
  if (text.length < APPEND_CACHE_MIN_LENGTH) {
    return
  }

  // Replace the lineage this text grew from (its cached prefix), else push.
  const index = appendCache.findIndex(entry => text.length >= entry.text.length && text.startsWith(entry.text))

  if (index !== -1) {
    // Another message can still render this prefix. Retain entries seen by a
    // settled surface in the bounded LRU, but drop superseded streaming-only
    // prefixes rather than retaining up to 256 full-length strings per stream.
    const prefix = appendCache[index].text

    if (!exactCache.get(prefix)?.settled) {
      exactCache.delete(prefix)
    }

    appendCache.splice(index, 1)
  }

  const { settledBlocks, settledLength, valid } = computeSettledPrefix(text, blocks)
  appendCache.push({ blocks, settledBlocks, settledLength, text, valid })

  if (appendCache.length > APPEND_CACHE_MAX) {
    appendCache.shift()
  }
}

// Streamdown's `parseMarkdownIntoBlocks` collapses the entire document into a
// single block whenever a footnote reference or definition (`[^id]`) is present
// so footnotes resolve across blocks. Fall back to a full lex if one appears.
const FOOTNOTE_RE = /\[\^[^\]\s]+\]/

function lexIncrementally(text: string): null | string[] {
  let entry: AppendCacheEntry | undefined

  for (let i = appendCache.length - 1; i >= 0; i -= 1) {
    const candidate = appendCache[i]

    if (
      candidate.valid &&
      candidate.settledLength > 0 &&
      text.length > candidate.text.length &&
      text.startsWith(candidate.text)
    ) {
      entry = candidate

      break
    }
  }

  if (!entry) {
    return null
  }

  const suffix = text.slice(entry.settledLength)

  if (FOOTNOTE_RE.test(suffix)) {
    return null
  }

  return [...entry.settledBlocks, ...parseMarkdownIntoBlocks(suffix)]
}

export function parseMarkdownIntoBlocksCached(markdown: string, streaming = true): string[] {
  try {
    return parseMarkdownIntoBlocksCachedUnsafe(markdown, streaming)
  } catch {
    // A message that the markdown lexer cannot parse must never take the whole
    // thread down: MessageRenderBoundary re-throws non-transient errors to the
    // root boundary, which blanks the entire transcript. Fall back to the raw
    // text as a single block so the message stays visible (join(blocks) ===
    // markdown still holds). Drop any partial cache entry the failed lex may
    // have left behind so a retry is not served stale data. See #80621.
    exactCache.delete(markdown)

    return [markdown]
  }
}

function parseMarkdownIntoBlocksCachedUnsafe(markdown: string, streaming: boolean): string[] {
  const hit = exactCache.get(markdown)

  if (hit) {
    // Refresh recency (Map iteration order is insertion order).
    hit.settled ||= !streaming
    exactCache.delete(markdown)
    exactCache.set(markdown, hit)

    return hit.blocks
  }

  const blocks = lexIncrementally(markdown) ?? parseMarkdownIntoBlocks(markdown)

  rememberAppend(markdown, blocks)
  exactCache.set(markdown, { blocks, settled: !streaming })

  if (exactCache.size > EXACT_CACHE_MAX) {
    exactCache.delete(exactCache.keys().next().value as string)
  }

  return blocks
}
