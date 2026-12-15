import type { CurrentProfileSnapshot } from '@/global'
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

  if (!profiles) {
    return prepare(names, () => undefined)
  }

  const read = profileListRead(profiles)
  const activeProfiles = read.current(read.connectionId)
  const currentProfiles =
    read.connectionId && activeProfiles
      ? {
          connectionId: read.connectionId,
          profiles: activeProfiles.map(raw => {
            const profile = raw as CurrentProfileSnapshot

            return {
              name: profile.name,
              ...(typeof profile.display_name === 'string' ? { display_name: profile.display_name } : {}),
              ...(typeof profile.bot_title === 'string' ? { bot_title: profile.bot_title } : {}),
              ...(typeof profile.description === 'string' ? { description: profile.description } : {}),
              ...(profile.ui_meta && typeof profile.ui_meta === 'object' ? { ui_meta: profile.ui_meta } : {}),
              ...(typeof profile.has_avatar === 'boolean' ? { has_avatar: profile.has_avatar } : {})
            }
          })
        }
      : undefined

  return prepare(names, read.current, currentProfiles ? { currentProfiles } : undefined)
}
