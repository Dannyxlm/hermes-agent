import type { HermesApiRequest } from '@/global'

import type { UiPreferencesBridge, UiPreferencesSnapshot } from './ui-preferences/sync'

const PATH = '/api/ui-preferences'
const POLL_MS = 60_000
const FOCUS_MIN_GAP_MS = 10_000

let bootSnapshot: null | UiPreferencesSnapshot = null

export function setBrowserUiPreferencesBootSnapshot(snapshot: null | UiPreferencesSnapshot): void {
  bootSnapshot = snapshot
}

function takeBootSnapshot(): null | UiPreferencesSnapshot {
  const snapshot = bootSnapshot
  bootSnapshot = null

  return snapshot
}

/**
 * The Webapp's door to the serving machine's UI preferences store. The server
 * cannot push, so changes made by another device, origin or native Desktop on
 * that machine arrive by a cheap poll while this tab is visible, and at once
 * when the tab regains focus.
 */
export function createBrowserUiPreferences(
  api: <T>(request: HermesApiRequest) => Promise<T>,
  initialSnapshot: null | UiPreferencesSnapshot = takeBootSnapshot()
): UiPreferencesBridge {
  const read = () => api<UiPreferencesSnapshot>({ path: PATH, timeoutMs: 10_000 })

  return {
    ...(initialSnapshot ? { snapshot: initialSnapshot } : {}),
    read,
    write: payload => api<UiPreferencesSnapshot>({ body: payload, method: 'PATCH', path: PATH, timeoutMs: 10_000 }),
    onChanged: callback => {
      let inFlight = false
      let lastEventPollAt = -Infinity

      const isViewed = () =>
        document.visibilityState === 'visible' && (typeof document.hasFocus !== 'function' || document.hasFocus())

      const runRead = () => {
        if (inFlight || !isViewed()) {
          return
        }

        inFlight = true
        void read()
          .then(callback, () => undefined)
          .finally(() => {
            inFlight = false
          })
      }

      const pollOnReturn = () => {
        if (!isViewed()) {
          return
        }

        const now = Date.now()

        if (now - lastEventPollAt < FOCUS_MIN_GAP_MS) {
          return
        }

        lastEventPollAt = now
        runRead()
      }

      const timer = window.setInterval(runRead, POLL_MS)
      window.addEventListener('focus', pollOnReturn)
      document.addEventListener('visibilitychange', pollOnReturn)

      return () => {
        window.clearInterval(timer)
        window.removeEventListener('focus', pollOnReturn)
        document.removeEventListener('visibilitychange', pollOnReturn)
      }
    }
  }
}
