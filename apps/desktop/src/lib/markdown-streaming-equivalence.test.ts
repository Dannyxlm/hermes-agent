import { parseMarkdownIntoBlocks } from '@assistant-ui/react-streamdown'
import { describe, expect, it } from 'vitest'

import { parseMarkdownIntoBlocksCached } from './markdown-blocks'
import { preprocessMarkdown, preprocessMarkdownFull } from './markdown-preprocess'

function streamChunks(text: string, step: number): string[] {
  const chunks: string[] = []

  for (let i = step; i < text.length; i += step) {
    chunks.push(text.slice(0, i))
  }

  chunks.push(text)

  return chunks
}

const PADDING = Array.from(
  { length: 14 },
  (_, i) => `Paragraph ${i + 1}: settled prose with $x_${i} + 1$ and https://example.com/item/${i}.`
).join('\n\n')

describe('markdown streaming full-equivalence (incremental vs full)', () => {
  const cases: [string, string][] = [
    [
      'Setext headings and retroactive underline collapse',
      `${PADDING}\n\n#e\n5\n-\n\nNext paragraph\n===\n\nHeading two\n---\n\n#e\n5\n-p2=kj:c`
    ],
    [
      'Late Sources citations retroactively retaining earlier [n] markers',
      `${PADDING}\n\nAccording to the study [1] and follow-up [2], results improved [99].\n\nMore analysis here.\n\n## Sources\n[1] https://example.com/study\n[2] https://example.com/followup`
    ],
    [
      'Backtick and tilde fences (closed, nested, math, and open tail)',
      `${PADDING}\n\n\`\`\`ts\nconst price = "$50"\nconst x = 1\n\`\`\`\n\n~~~python\ndef f(a):\n    return a + 1\n~~~\n\n\`\`\`latex\n\\frac{a}{b}\n\`\`\`\n\n\`\`\`js\nfunction openFence(n) {\n  return n * 2\n`
    ],
    [
      'Nested lists, tables, blockquotes, and footnotes',
      `${PADDING}\n\n- outer item 1\n  - nested a\n  - nested b\n- outer item 2\n\n| Col A | Col B |\n| --- | --- |\n| 1 | 2 |\n| 3 | 4 |\n\n> Quoted line 1\n> > Nested quote\n\nFootnote reference[^1].\n\n[^1]: Footnote body text.`
    ],
    [
      'HTML blocks and inline tags',
      `${PADDING}\n\n<details>\n<summary>Details</summary>\n\nInner paragraph.\n\n</details>\n\nAfter HTML.`
    ],
    [
      'Partial delimiters (display math, links, reasoning prefix)',
      `${PADDING}\n\n$$E = mc^2$$\n\n\\[\na^2 + b^2 = c^2\n\\]\n\nCheck [this link](https://example.com/path_(1)) and partial [pending](https://example.com/wip`
    ]
  ]

  it.each(cases)(
    'preprocessMarkdown matches preprocessMarkdownFull byte-for-byte while streaming: %s',
    (_name, doc) => {
      for (const prefix of streamChunks(doc, 37)) {
        expect(preprocessMarkdown(prefix)).toBe(preprocessMarkdownFull(prefix))
      }

      // Final settled pass
      expect(preprocessMarkdown(doc)).toBe(preprocessMarkdownFull(doc))
    }
  )

  it.each(cases)(
    'parseMarkdownIntoBlocksCached matches parseMarkdownIntoBlocks byte-for-byte while streaming: %s',
    (_name, doc) => {
      for (const prefix of streamChunks(doc, 41)) {
        const cached = parseMarkdownIntoBlocksCached(prefix, true)
        const full = parseMarkdownIntoBlocks(prefix)

        expect(cached).toEqual(full)
        expect(cached.join('')).toBe(prefix)
      }

      // Final settled settlement
      const settled = parseMarkdownIntoBlocksCached(doc, false)
      expect(settled).toEqual(parseMarkdownIntoBlocks(doc))
      expect(settled.join('')).toBe(doc)
    }
  )

  it('handles mid-block edits cleanly without serving stale prefix blocks', () => {
    const base = `${PADDING}\n\nAlpha block.\n\nBeta block.\n\nGamma block.`
    expect(parseMarkdownIntoBlocksCached(base, true)).toEqual(parseMarkdownIntoBlocks(base))
    expect(preprocessMarkdown(base)).toBe(preprocessMarkdownFull(base))

    const edited = base.replace('Alpha block.', 'Alpha EDITED block [1].') + '\n\nSources\n[1] https://example.com/a'
    expect(parseMarkdownIntoBlocksCached(edited, false)).toEqual(parseMarkdownIntoBlocks(edited))
    expect(preprocessMarkdown(edited)).toBe(preprocessMarkdownFull(edited))
  })
})
