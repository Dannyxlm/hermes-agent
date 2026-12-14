import { queryClient, useQuery, useValue } from '@hermes/plugin-sdk'
import { useSyncExternalStore } from 'react'

import { $boardSlug, boardKey, boardKeyPrefix, fetchBoard, fetchBoardStats, routedToScope, useKanbanScope } from './api'
import type { KanbanBoard } from './types'

function counts(board: KanbanBoard) {
  const count = (name: string) => board.columns.find(col => col.name === name)?.tasks.length ?? 0

  return { ready: count('ready'), running: count('running') }
}

function isNotFound(error: unknown): boolean {
  return /(?:^|\b)404(?:\b|:)|not found/i.test(error instanceof Error ? error.message : String(error ?? ''))
}

// Follow an open board, including optimistic moves. Observing it via useQuery
// here would keep its full snapshot and polling alive after the page closed.
function subscribe(notify: () => void) {
  return queryClient.getQueryCache().subscribe(({ query, type }) => {
    const [plugin, resource, , , mode] = query.queryKey
    if (plugin !== 'kanban' || resource !== 'board' || typeof mode !== 'boolean') {
      return
    }

    if (type === 'observerAdded' || type === 'observerRemoved' || type === 'updated' || type === 'removed') {
      notify()
    }
  })
}

function openBoard(scope: string, slug: string) {
  for (const archived of [false, true]) {
    const query = queryClient.getQueryCache().find<KanbanBoard>({ queryKey: boardKey(scope, slug, archived) })
    if (query?.isActive() && query.state.data) {
      return query.state.data
    }
  }

  return null
}

export function useBoardActivity() {
  const scope = useKanbanScope()
  const slug = useValue($boardSlug)
  const board = useSyncExternalStore(subscribe, () => openBoard(scope, slug))
  // The socket and mutations already invalidate this prefix. Keep the count
  // separate from the full snapshot and the cursor used for event replay.
  const queryKey = [...boardKeyPrefix(scope), slug, 'activity'] as const
  const current = () => routedToScope({ queryKey }) && $boardSlug.get() === slug
  const { data } = useQuery({
    enabled: () => !board && current(),
    queryFn: async () => {
      // A delayed retry may have been scheduled before a switch.
      if (!current()) {
        throw new Error('Kanban selection changed')
      }

      try {
        const { by_status: totals } = await fetchBoardStats()

        return { ready: totals.ready ?? 0, running: totals.running ?? 0 }
      } catch (error) {
        // Older board-only gateways still support the original read.
        if (!isNotFound(error) || !current()) {
          throw error
        }

        return counts(await fetchBoard(false))
      }
    },
    queryKey,
    retry: (failureCount, error) => current() && !isNotFound(error) && failureCount < 2,
    refetchInterval: query => (isNotFound(query.state.error) ? false : 60_000),
    refetchIntervalInBackground: false,
    refetchOnWindowFocus: query => !isNotFound(query.state.error)
  })

  return board ? counts(board) : data ?? { ready: 0, running: 0 }
}
