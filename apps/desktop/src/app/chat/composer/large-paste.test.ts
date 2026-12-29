import { describe, expect, it } from 'vitest'

import {
  LARGE_PASTE_ATTACHMENT_THRESHOLD,
  pasteSizeLabel,
  shouldConvertPasteToAttachment,
  SINGLE_LINE_PASTE_ATTACHMENT_THRESHOLD
} from './large-paste'

/** `length` characters of prose whose only line break, if any, is `lineBreak`. */
const prose = (length: number, lineBreak = '') => `one${lineBreak}`.padEnd(length, ' word')

describe('large paste policy', () => {
  it.each(['\n', '\r\n', '\r', '\u2028', '\u2029'])(
    'converts a multi-line paste (%j) past the lower limit',
    lineBreak => {
      expect(shouldConvertPasteToAttachment(prose(LARGE_PASTE_ATTACHMENT_THRESHOLD, lineBreak))).toBe(false)
      expect(shouldConvertPasteToAttachment(prose(LARGE_PASTE_ATTACHMENT_THRESHOLD + 1, lineBreak))).toBe(true)
    }
  )

  it('keeps a paste without line breaks inline up to the higher limit', () => {
    expect(shouldConvertPasteToAttachment(prose(LARGE_PASTE_ATTACHMENT_THRESHOLD + 1))).toBe(false)
    expect(shouldConvertPasteToAttachment(prose(SINGLE_LINE_PASTE_ATTACHMENT_THRESHOLD))).toBe(false)
    expect(shouldConvertPasteToAttachment(prose(SINGLE_LINE_PASTE_ATTACHMENT_THRESHOLD + 1))).toBe(true)
  })

  it('labels the chip by encoded byte size, not character count', () => {
    expect(pasteSizeLabel('a'.repeat(512))).toBe('512 B')
    expect(pasteSizeLabel('\u00e9'.repeat(1024))).toBe('2.0 KB')
  })
})
