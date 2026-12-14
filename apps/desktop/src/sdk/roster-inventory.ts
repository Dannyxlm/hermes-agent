import { $profiles, profileListRead, refreshProfiles } from '@/store/profile'

export async function routeProfiles() {
  // Keep cached route candidates, never reuse them as installed or served.
  const cached = $profiles.get()
  const profiles = await refreshProfiles().catch(() => undefined)

  return { names: (profiles ?? cached).map(profile => profile.name), profiles }
}

/** Each host owns its inventory. Older shells keep the separate routes and roster calls. */
export async function rosterInventory() {
  const prepare = window.hermesDesktop?.getRosterInventory
  if (!prepare) {
    return null
  }

  const { names, profiles } = await routeProfiles()

  return prepare(names, profiles ? profileListRead(profiles).current : () => undefined)
}
