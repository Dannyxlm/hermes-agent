/**
 * Client-side switch for painting next-prompt ghost suggestions in the composer.
 * Actual server-side generation is gated by `display.prompt_suggestions` (default false).
 */

import { Codecs, persistentAtom } from '@/lib/persisted'

const KEY = 'hermes.desktop.composerAutopredict.v1'

export const $composerAutopredict = persistentAtom(KEY, true, Codecs.bool)

export function setComposerAutopredict(enabled: boolean): void {
  $composerAutopredict.set(enabled)
}
