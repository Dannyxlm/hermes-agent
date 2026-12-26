import { atom } from 'nanostores'

/** Monotonic counter bumped on every completed `refreshProfiles()` read for the active epoch,
 *  even when `sameProfileList` keeps `$profiles`'s array identity stable to avoid repainting the rail. */
export const $profileListReadRevision = atom(0)
