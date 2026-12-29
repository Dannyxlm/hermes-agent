/**
 * Large-paste-to-attachment policy.
 *
 * Pasting more than ~3k characters converts the content into a text
 * attachment instead of inserting it inline, keeping the composer clean and
 * preventing a single paste from flooding the input. Text without a line break
 * gets a higher limit: dictation apps paste a whole message as one unbroken
 * line, and the user must still be able to edit it. Short pastes stay inline;
 * the thresholds live here so every paste handler shares one policy.
 */

/** Characters beyond which a multi-line plain-text paste becomes a `.txt` attachment. */
export const LARGE_PASTE_ATTACHMENT_THRESHOLD = 3_000

/** The same limit for a paste without line breaks (dictated text). */
export const SINGLE_LINE_PASTE_ATTACHMENT_THRESHOLD = 20_000

const LINE_BREAK_RE = /[\n\r\u2028\u2029]/

/** savePastedText's byte cap (`electron/hardening.ts` COMPOSER_PASTE_MAX_BYTES); a paste kept inline honours it too. */
export const LARGE_PASTE_MAX_BYTES = 64 * 1024 * 1024

/** Maximum source text retained exclusively for automatic title generation. */
export const LARGE_PASTE_TITLE_PREVIEW_CHARS = 1_000

/**
 * True when a plain-text paste should be converted into a text attachment
 * rather than inserted inline. Only size and line breaks count — rich clipboard
 * data, images, and files never route through this path (they have their own
 * pipelines upstream of this check).
 */
export function shouldConvertPasteToAttachment(text: string): boolean {
  const threshold = LINE_BREAK_RE.test(text) ? LARGE_PASTE_ATTACHMENT_THRESHOLD : SINGLE_LINE_PASTE_ATTACHMENT_THRESHOLD

  return text.length > threshold
}

// `electron/composer-paste.ts` names every saved paste `pasted_content_<stamp>_<hex>.txt`;
// staging into the session may append `-N`. Anything else is a real file.
const PASTED_CONTENT_FILE_RE = /(?:^|[\\/])pasted_content_[\w-]+\.txt$/

/** True for a large-paste file, whose chip reads "Pasted content" instead of its path. */
export function isPastedContentPath(path: string): boolean {
  return PASTED_CONTENT_FILE_RE.test(path)
}

/** Human-readable size of a paste's UTF-8 bytes, for the attachment chip. */
export function pasteSizeLabel(text: string): string {
  const bytes = new TextEncoder().encode(text).length

  if (bytes < 1024) {
    return `${bytes} B`
  }

  if (bytes < 1024 * 1024) {
    return `${(bytes / 1024).toFixed(1)} KB`
  }

  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}
