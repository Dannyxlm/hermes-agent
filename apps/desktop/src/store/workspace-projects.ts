import { useEffect } from 'react'

import { $activeConnectionId } from './connections'
import { $gateway, activeGateway } from './gateway'
import { $gatewayReadyAt } from './live-sync'
import { $activeGatewayProfile, $profiles, $profileScope } from './profile'
import { captureProjectTreeSource, prepareWorkspaceTree, refreshProjectTree, scanAndRecordRepos } from './projects'
import { $gatewayState } from './session'

let pending: (() => boolean) | undefined

// Hover, focus and open can all arrive in one gesture. Only share picker
// reads. A real project invalidation still refreshes immediately.
export function warmWorkspaceProjects(scanCached = false): void {
  if ($gatewayState.get() !== 'open' || pending?.()) {
    return
  }

  const source = captureProjectTreeSource()

  if (prepareWorkspaceTree()) {
    if (scanCached && source.profile) {
      void scanAndRecordRepos()
    }

    return
  }

  const gateway = activeGateway()
  const current = () => gateway === activeGateway() && source.current()
  pending = current
  const finish = () => {
    if (pending === current) {
      pending = undefined
      // Repo discovery requires a single concrete owner.
      if (source.profile && $gatewayState.get() === 'open' && current()) {
        void scanAndRecordRepos()
      }
    }
  }

  void refreshProjectTree().then(finish, finish)
}

// Subscribe only for the lifetime of an open picker, including Cmd+K.
// A roster update with the same effective scope requires no new read.
export function useWorkspaceProjects(open: boolean): void {
  useEffect(() => {
    if (!open) {
      return
    }

    let source: ReturnType<typeof captureProjectTreeSource> | undefined
    const update = () => {
      if ($gatewayState.get() !== 'open') {
        source = undefined
      } else if (!source?.current()) {
        source = captureProjectTreeSource()
        // A change notice can hydrate the tree before the first picker opens.
        // Discovery owns its own per-gateway, per-profile deduplication.
        warmWorkspaceProjects(true)
      }
    }
    const stops = [
      $gatewayState,
      $gatewayReadyAt,
      $profileScope,
      $profiles,
      $activeConnectionId,
      $activeGatewayProfile,
      $gateway
    ].map(store => store.listen(update))
    update()

    return () => stops.forEach(stop => stop())
  }, [open])
}
