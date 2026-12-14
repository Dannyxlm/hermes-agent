import { getApiRequestConnection } from '@/api/client'
import { $profiles, refreshProfiles } from '@/store/profile'

export async function routeProfiles() {
  const source = getApiRequestConnection() || 'local'
  let profiles = $profiles.get()
  let received = false
  try {
    profiles = await refreshProfiles()
    received = true
  } catch {
    // Keep cached route candidates, never reuse them as installed or served.
  }

  const current = (id: string) =>
    received && id === source && profiles === $profiles.get() && (getApiRequestConnection() || 'local') === source
      ? profiles
      : undefined

  return { names: profiles.map(profile => profile.name), current }
}

/** A browser roster poll can use one inventory per source.
 *  Native Desktop owns its registry separately and keeps the two doors. */
export async function rosterInventory() {
  const prepare = window.hermesDesktop?.getRosterInventory
  if (!prepare) {
    return null
  }

  const { names, current } = await routeProfiles()

  return prepare(names, current)
}
