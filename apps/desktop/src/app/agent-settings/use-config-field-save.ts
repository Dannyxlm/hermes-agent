import { useQueryClient } from '@tanstack/react-query'
import { useCallback } from 'react'

import { retainConfigReadOrigin, saveHermesConfigRecord } from '@/hermes'
import type { HermesConfigRecord } from '@/types/hermes'

import { hermesConfigKey, useHermesConfigRecord } from '../hooks/use-config-record'
import { getNested, setNested } from '../settings/helpers'

import type { AgentRouteOwner } from './data'

/** One value this page writes the moment it is picked. */
export interface ConfigFieldWrite {
  key: string
  value: unknown
}

/** Save-on-change against the owner's own config record: the cache carries the new value at once, a
 *  failure rolls back the affected fields, and the caller decides what to say. Choice sheets and
 *  collection switches both write through this, so a revert is the same operation everywhere. */
export function useConfigFieldSave(owner: AgentRouteOwner) {
  const config = useHermesConfigRecord(owner)
  const client = useQueryClient()
  const key = hermesConfigKey(owner)

  const saveFields = useCallback(
    async (writes: readonly ConfigFieldWrite[]) => {
      // Leave the initial load alone. Snapshot after cancellation so a concurrent switch is visible.
      if (client.getQueryData(key)) {
        await client.cancelQueries({ queryKey: key, exact: true })
      }

      const previous = client.getQueryData<HermesConfigRecord>(key)

      if (!previous) {
        throw new Error('The agent config is still loading.')
      }

      const apply = (record: HermesConfigRecord) =>
        writes.reduce((current, write) => setNested(current, write.key, write.value), record)
      const next = retainConfigReadOrigin(apply(previous), previous)
      const optimistic = client.setQueryData<HermesConfigRecord>(key, next)

      try {
        // PUT merges on the gateway. Only the picked fields belong to this edit.
        await saveHermesConfigRecord(apply({}), owner)
      } catch (error) {
        client.setQueryData<HermesConfigRecord>(key, current => {
          if (!current || current === optimistic) {
            return current ? previous : undefined
          }

          // Another switch or refetch landed while this save was in flight.
          const restored = writes.reduce(
            (record, write) =>
              Object.is(getNested(record, write.key), write.value)
                ? setNested(record, write.key, getNested(previous, write.key))
                : record,
            current
          )

          return retainConfigReadOrigin(restored, current)
        })
        throw error
      }

      return next
    },
    [client, key, owner]
  )

  return {
    config,
    saveFields,
    get: (path: string) => getNested(config.data ?? {}, path)
  }
}
