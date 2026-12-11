/** True only while this window is both visible and focused. On macOS an
 *  unfocused or app-hidden BrowserWindow commonly stays
 *  `visibilityState === "visible"`, so visibility alone is not "being viewed".
 *  Lives in its own module so the background-sync and scoped sessions-changed
 *  hooks can share it without importing each other. */
export function windowIsActivelyViewed({
  focused,
  visibilityState
}: {
  focused: boolean
  visibilityState: DocumentVisibilityState
}): boolean {
  return visibilityState === 'visible' && focused
}

/** `windowIsActivelyViewed` for the current document. */
export function documentIsActivelyViewed(): boolean {
  return windowIsActivelyViewed({ focused: document.hasFocus(), visibilityState: document.visibilityState })
}
