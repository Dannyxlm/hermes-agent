// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { $apiRequestScope } from '@/api/client'
import * as hermes from '@/hermes'
import { queryClient } from '@/lib/query-client'
import { $defaultProfileRoute } from '@/store/default-profile'
import { $activeGatewayProfile, $profiles } from '@/store/profile'
import { $connection } from '@/store/session'
import { $shellChoice } from '@/store/shell-variant'
import type { ProfileInfo } from '@/types/hermes'

import { $lastViewedAgent } from '../agent-settings/landing'
import { prefetchLandingAgentOverview } from '../agent-settings/overview-queries'

import { prefetchCapabilitiesInventory } from './prefetch'
import { skillsQueryKey } from './skills/skills-data'
import { toolsetsQueryKey } from './toolsets/toolsets-data'

beforeEach(() => {
  queryClient.clear()
  $shellChoice.set(true)
  $lastViewedAgent.set(null)
  $defaultProfileRoute.set(null)
  $activeGatewayProfile.set('default')
  $connection.set({ connectionId: 'local', mode: 'local' } as never)
  $apiRequestScope.set({ connectionId: 'local', profile: 'default' })
  $profiles.set([
    {
      name: 'default',
      is_default: true,
      path: '/t/default',
      has_env: false,
      model: null,
      provider: null,
      skill_count: 0
    }
  ] as ProfileInfo[])
})

afterEach(() => {
  vi.restoreAllMocks()
  queryClient.clear()
  $shellChoice.set(false)
  $connection.set(null)
  $activeGatewayProfile.set('default')
  $apiRequestScope.set({ connectionId: null, profile: null })
  $profiles.set([])
})

describe('inventory prefetch cache key normalization', () => {
  it('shares the exact React Query cache key between Agent Overview and Capabilities prefetch within 60s', async () => {
    const getSkills = vi.spyOn(hermes, 'getSkills').mockResolvedValue([] as never)
    const getToolsets = vi.spyOn(hermes, 'getToolsets').mockResolvedValue([] as never)
    vi.spyOn(hermes, 'getProfiles').mockResolvedValue({ profiles: [] } as never)
    vi.spyOn(hermes, 'getHermesConfigRecord').mockResolvedValue({} as never)
    vi.spyOn(hermes, 'getProfileSoul').mockResolvedValue({ content: '' } as never)
    vi.stubGlobal('hermesDesktop', { api: vi.fn(async () => ({})) })

    try {
      await prefetchLandingAgentOverview()
      await prefetchCapabilitiesInventory()

      expect(getSkills).toHaveBeenCalledTimes(1)
      expect(getToolsets).toHaveBeenCalledTimes(1)
      expect(skillsQueryKey({ connectionId: 'local', profile: 'default' })).toEqual(skillsQueryKey(null))
      expect(toolsetsQueryKey({ connectionId: 'local', profile: 'default' })).toEqual(toolsetsQueryKey(null))
    } finally {
      vi.unstubAllGlobals()
    }
  })
})
