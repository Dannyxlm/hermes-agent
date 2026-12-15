import { getProfiles, getSkills, getToolsets } from '@/hermes'
import { queryClient } from '@/lib/query-client'
import { $activeGatewayProfile } from '@/store/profile'

import { activeCapabilityConnectionId } from './scope-key'
import { CAPABILITY_PROFILES_KEY } from './scope-selector'
import { skillsQueryKey } from './skills/skills-data'
import { toolsetsQueryKey } from './toolsets/toolsets-data'

/** Warm what the Capabilities page reads before it can lay out (the installed Skills and Tools lists
 *  its tabs count and the Tools tab waits on, and the scope roster) for the scope it opens on, under
 *  the normalized connection-scoped keys, so hover prefetch and Agent Settings share one cache entry.
 *  The ~100k-row skill feed waits for the page to request it; parsing it on hover would block UI. */
const PREFETCH_STALE_MS = 60_000

export async function prefetchCapabilitiesInventory(): Promise<void> {
  const scope = $activeGatewayProfile.get() ?? null
  const connectionId = activeCapabilityConnectionId()

  await Promise.all([
    queryClient.prefetchQuery({
      queryFn: () => getSkills(scope),
      queryKey: skillsQueryKey(scope, connectionId),
      staleTime: PREFETCH_STALE_MS
    }),
    queryClient.prefetchQuery({
      queryFn: () => getToolsets(scope),
      queryKey: toolsetsQueryKey(scope, connectionId),
      staleTime: PREFETCH_STALE_MS
    }),
    queryClient.prefetchQuery({
      queryFn: () => getProfiles(),
      queryKey: CAPABILITY_PROFILES_KEY,
      staleTime: PREFETCH_STALE_MS
    })
  ])
}
