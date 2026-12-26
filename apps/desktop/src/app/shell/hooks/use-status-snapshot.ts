import { useEffect, useState } from 'react'

import { getStatus } from '@/hermes'
import { queryClient } from '@/lib/query-client'
import { evaluateRuntimeReadiness, type RuntimeReadinessResult } from '@/lib/runtime-readiness'
import { isSignedOutStatus } from '@/lib/signed-out-status'
import { refreshFreeTierStatus, resetFreeTierStatus, setFreeTierRoute } from '@/store/free-tier'
import { $setupReadyTick } from '@/store/live-sync'
import { $desktopOnboarding, isLocalRuntimeUnavailable, settleLocalRuntimeNotice } from '@/store/onboarding'
import { $currentModel } from '@/store/session'
import { hasMessagingGatewayPlatform, setMessagingGatewayPlatformsEnabled } from '@/store/sidebar-messaging'
import type { StatusResponse } from '@/types/hermes'

// Shared query key for `/api/status` snapshots (`staleTime: 30_000`).
export const STATUS_SNAPSHOT_QUERY_KEY = ['status-snapshot'] as const
export const STATUS_SNAPSHOT_STALE_MS = 30_000

// Statusbar health is ambient chrome, not live data — nothing the user acts on
// within seconds. 60s + an actively-viewed check keeps traffic low; focus and
// visibility listeners refresh on return unless the last read is still fresh.
const REFRESH_MS = 60_000
// A return (focus + visibilitychange fire together; alt-tab bursts repeat them)
// within this long of a successful read reuses it instead of re-reading.
const RETURN_FRESH_MS = 20_000

// Re-check delays while the local model server stays down. Each check of an enabled server asks the
// backend to boot it and waits up to ~8 s; a server that cannot boot (no staged model, crashing
// engine) would pay that every tick, so the gap grows to a 5-minute cap. A model switch or a ready
// answer resets it; focus returns and `setup.ready` still check at once.
const LOCAL_DOWN_RECHECK_MS = [60_000, 120_000, 300_000]

// The scope the cached free-tier verdict was read under. Module-level because
// $freeTierStatus is one app-wide atom, not per hook instance.
let freeTierScope: string | undefined

type GatewayRequester = <T = unknown>(method: string, params?: Record<string, unknown>) => Promise<T>

interface StatusSnapshotValue {
  inferenceStatus: RuntimeReadinessResult | null
  statusSnapshot: StatusResponse | null
}

interface Subscriber {
  gatewayState: string | undefined
  onChange: (value: StatusSnapshotValue) => void
  requestGateway: GatewayRequester
}

class StatusScopeCoordinator {
  private readonly subscribers = new Set<Subscriber>()
  private statusSnapshot: StatusResponse | null = null
  private inferenceStatus: RuntimeReadinessResult | null = null
  private timer: number | undefined
  private readinessAnswered = false
  private localDownStreak = 0
  private localRecheckAt = 0
  private statusReadAt = -Infinity
  private statusReading = false
  // Readiness keeps its own clock and one shared in-flight round: a fresh
  // status (a status-only tick) says nothing about how old the verdict is.
  private readinessReadAt = -Infinity
  private readinessReading: Promise<void> | null = null
  private readinessRerun = false
  private disposed = false
  private lastGatewayState: string | undefined
  private refreshPromise: Promise<void> | null = null
  private refreshIncludesReadiness = false
  private pendingReadiness = false
  private pendingForce = false
  private unsubscribers: Array<() => void> = []
  private readonly scope: string

  constructor(scope: string) {
    this.scope = scope
  }

  private queryKey() {
    return [...STATUS_SNAPSHOT_QUERY_KEY, this.scope] as const
  }

  private primarySubscriber(): Subscriber | undefined {
    let latest: Subscriber | undefined

    for (const sub of this.subscribers) {
      latest = sub
    }

    return latest
  }

  private effectiveGatewayState(): string | undefined {
    for (const sub of this.subscribers) {
      if (sub.gatewayState === 'open') {
        return 'open'
      }
    }

    return this.primarySubscriber()?.gatewayState
  }

  private publishState(): void {
    const value: StatusSnapshotValue = {
      inferenceStatus: this.inferenceStatus,
      statusSnapshot: this.statusSnapshot
    }

    for (const sub of this.subscribers) {
      sub.onChange(value)
    }
  }

  private resetLocalBackoff = (): void => {
    this.localDownStreak = 0
    this.localRecheckAt = 0
  }

  private publishInferenceStatus(next: RuntimeReadinessResult | null): void {
    // A down local model server is not settled: it may be starting, so the tick keeps checking,
    // on a growing gap.
    const localDown = next !== null && isLocalRuntimeUnavailable(next)
    this.readinessAnswered = next !== null && !localDown

    if (localDown) {
      this.localRecheckAt = Date.now() + LOCAL_DOWN_RECHECK_MS[Math.min(this.localDownStreak, LOCAL_DOWN_RECHECK_MS.length - 1)]
      this.localDownStreak += 1
    } else {
      this.resetLocalBackoff()
    }

    this.inferenceStatus = next
    this.publishState()
  }

  private readinessDue(): boolean {
    return !this.readinessAnswered && Date.now() >= this.localRecheckAt
  }

  private isViewed(): boolean {
    // macOS commonly leaves an occluded BrowserWindow `visible`; focus is
    // the missing signal that prevents status + readiness RPCs while the
    // user is working in another app.
    return document.visibilityState === 'visible' && document.hasFocus()
  }

  private clearTimer(): void {
    if (this.timer !== undefined) {
      window.clearTimeout(this.timer)
      this.timer = undefined
    }
  }

  private scheduleRefresh(): void {
    if (!this.disposed && this.subscribers.size > 0) {
      this.clearTimer()
      this.timer = window.setTimeout(() => void this.refresh({ readiness: this.readinessDue() }), REFRESH_MS)
    }
  }

  // Inference readiness + the free-tier verdict. Returns share a pending round;
  // a change signal (`setup.ready`, OAuth success) may postdate that round's
  // reads, so it queues one more after it.
  private refreshReadiness(change = false): Promise<void> {
    if (this.effectiveGatewayState() !== 'open') {
      return Promise.resolve()
    }

    this.readinessReadAt = Date.now()

    if (this.readinessReading) {
      this.readinessRerun ||= change

      return this.readinessReading
    }

    this.readinessReading = this.readReadiness().finally(() => {
      this.readinessReading = null

      if (this.readinessRerun && !this.disposed && this.subscribers.size > 0) {
        this.readinessRerun = false

        return this.refreshReadiness()
      }
    })

    return this.readinessReading
  }

  private async readReadiness(): Promise<void> {
    const subscriber = this.primarySubscriber()

    if (!subscriber || this.effectiveGatewayState() !== 'open') {
      return
    }

    const requestGateway = subscriber.requestGateway
    const activeToken = this.scope

    const [inferenceResult] = await Promise.allSettled([
      evaluateRuntimeReadiness(requestGateway),
      refreshFreeTierStatus(requestGateway, () => !this.disposed && this.subscribers.size > 0 && freeTierScope === activeToken)
    ])

    if (this.disposed || this.subscribers.size === 0 || inferenceResult.status !== 'fulfilled') {
      return
    }

    const inference = inferenceResult.value

    if (inference.source !== 'fallback') {
      this.publishInferenceStatus(inference)
      settleLocalRuntimeNotice(inference)
      setFreeTierRoute(inference.freeTier)
    }
  }

  private refresh({ force = false, invalidate = false, readiness }: { force?: boolean; invalidate?: boolean; readiness: boolean }): Promise<void> {
    if (!force && !this.isViewed()) {
      this.scheduleRefresh()

      return Promise.resolve()
    }

    if (this.refreshPromise && !invalidate) {
      // Never swallow a readiness request behind an in-flight status-only refresh
      // (or a forced auth-recovery check behind a pre-auth readiness poll): queue
      // one follow-up readiness pass once the in-flight refresh settles.
      if (readiness && (!this.refreshIncludesReadiness || force)) {
        this.pendingReadiness = true
        this.pendingForce = this.pendingForce || force
      }

      return this.refreshPromise
    }

    let promise: Promise<void>
    this.refreshIncludesReadiness = readiness

    if (readiness) {
      this.pendingReadiness = false
      this.pendingForce = false
    }

    const run = async () => {
      this.statusReading = true

      try {
        if (invalidate) {
          void queryClient.invalidateQueries({ queryKey: this.queryKey(), exact: true })
        }

        const [statusResult] = await Promise.allSettled([
          queryClient.fetchQuery({
            queryFn: () => getStatus(),
            queryKey: this.queryKey(),
            staleTime: STATUS_SNAPSHOT_STALE_MS
          }),
          // Only the OAuth-success path forces; it is a change signal.
          readiness ? this.refreshReadiness(force) : Promise.resolve()
        ])

        if (this.disposed || this.subscribers.size === 0) {
          return
        }

        if (statusResult.status === 'fulfilled' && !isSignedOutStatus(statusResult.value)) {
          const next = statusResult.value
          this.statusReadAt = Date.now()
          this.statusSnapshot =
            JSON.stringify(this.statusSnapshot) === JSON.stringify(next) ? this.statusSnapshot : next
          setMessagingGatewayPlatformsEnabled(hasMessagingGatewayPlatform(next.gateway_platforms))
          this.publishState()
        }
      } finally {
        this.statusReading = false
        let queuedReadinessForce: boolean | null = null

        if (this.refreshPromise === promise) {
          this.refreshPromise = null
          this.refreshIncludesReadiness = false

          if (this.pendingReadiness && !this.disposed && this.subscribers.size > 0) {
            const pendingForce = this.pendingForce
            this.pendingReadiness = false
            this.pendingForce = false

            if (pendingForce || this.isViewed()) {
              queuedReadinessForce = pendingForce
            }
          }
        }

        if (queuedReadinessForce !== null) {
          void this.refresh({ force: queuedReadinessForce, readiness: true })
        } else {
          this.scheduleRefresh()
        }
      }
    }

    promise = run()
    this.refreshPromise = promise

    return promise
  }

  private start(invalidate = false): void {
    this.disposed = false
    this.statusSnapshot = null
    setMessagingGatewayPlatformsEnabled(false)
    this.inferenceStatus = null
    this.readinessAnswered = false
    this.statusReadAt = -Infinity
    this.statusReading = false
    this.readinessReadAt = -Infinity
    this.readinessReading = null
    this.readinessRerun = false
    this.resetLocalBackoff()

    // The free-tier verdict belongs to one profile too. Drop it on a real switch
    // only: a flap on the same scope keeps the last answer (refreshFreeTierStatus).
    if (freeTierScope !== undefined && freeTierScope !== this.scope) {
      resetFreeTierStatus()
    }

    freeTierScope = this.scope

    const onReturn = () => {
      if (!this.isViewed() || this.disposed || this.subscribers.size === 0) {
        return
      }

      // Each half answers the return on its own clock; a read in flight (or one
      // younger than RETURN_FRESH_MS) already answers it.
      const now = Date.now()

      if (this.readinessDue() || now - this.readinessReadAt >= RETURN_FRESH_MS) {
        void this.refreshReadiness()
      }

      if (this.statusReading || now - this.statusReadAt < RETURN_FRESH_MS) {
        return
      }

      this.clearTimer()
      void this.refresh({ readiness: false })
    }

    const unsubscribeSetupReady = $setupReadyTick.listen(() => void this.refreshReadiness(true))
    const unsubscribeModel = $currentModel.listen(this.resetLocalBackoff)

    let lastFlowStatus = $desktopOnboarding.get().flow.status
    const unsubscribeOnboarding = $desktopOnboarding.listen(state => {
      const status = state.flow.status
      const becameSuccess = status === 'success' && lastFlowStatus !== 'success'
      lastFlowStatus = status

      if (becameSuccess && !this.disposed && this.subscribers.size > 0) {
        this.clearTimer()
        void this.refresh({ force: true, readiness: true })
      }
    })

    document.addEventListener('visibilitychange', onReturn)
    window.addEventListener('focus', onReturn)

    this.unsubscribers = [
      unsubscribeOnboarding,
      unsubscribeSetupReady,
      unsubscribeModel,
      () => document.removeEventListener('visibilitychange', onReturn),
      () => window.removeEventListener('focus', onReturn)
    ]

    this.lastGatewayState = this.effectiveGatewayState()
    void this.refresh({ invalidate, readiness: true })
  }

  private stop(): void {
    this.disposed = true
    this.refreshPromise = null
    this.refreshIncludesReadiness = false
    this.pendingReadiness = false
    this.pendingForce = false
    this.statusReading = false
    this.readinessReading = null
    this.readinessRerun = false
    this.unsubscribers.forEach(fn => fn())
    this.unsubscribers = []
    this.clearTimer()
  }

  addSubscriber(subscriber: Subscriber, gatewayStateChanged = false): () => void {
    const first = this.subscribers.size === 0
    this.subscribers.add(subscriber)
    const nextState = this.effectiveGatewayState()

    if (first) {
      this.start(gatewayStateChanged)
    } else if (nextState !== this.lastGatewayState || gatewayStateChanged) {
      this.lastGatewayState = nextState

      if (nextState !== 'open') {
        this.publishInferenceStatus(null)
      }

      this.clearTimer()
      void this.refresh({ invalidate: true, readiness: true })
    } else {
      subscriber.onChange({
        inferenceStatus: this.inferenceStatus,
        statusSnapshot: this.statusSnapshot
      })
    }

    return () => {
      this.subscribers.delete(subscriber)

      if (this.subscribers.size === 0) {
        this.stop()
        coordinators.delete(this.scope)
      } else {
        const remainingState = this.effectiveGatewayState()

        if (remainingState !== this.lastGatewayState) {
          this.lastGatewayState = remainingState

          if (remainingState !== 'open') {
            this.publishInferenceStatus(null)
          }
        }
      }
    }
  }
}

const coordinators = new Map<string, StatusScopeCoordinator>()
const observedGatewayStates = new Map<symbol, { scope: string; state: string | undefined }>()

function coordinatorForScope(scope: string): StatusScopeCoordinator {
  let coordinator = coordinators.get(scope)

  if (!coordinator) {
    coordinator = new StatusScopeCoordinator(scope)
    coordinators.set(scope, coordinator)
  }

  return coordinator
}

export function useStatusSnapshot(
  gatewayState: string | undefined,
  requestGateway: GatewayRequester,
  gatewayScope: string = ''
): { inferenceStatus: RuntimeReadinessResult | null; statusSnapshot: StatusResponse | null } {
  const [state, setState] = useState<StatusSnapshotValue>({
    inferenceStatus: null,
    statusSnapshot: null
  })

  const [instanceKey] = useState(() => Symbol('useStatusSnapshot'))

  useEffect(() => () => {
    observedGatewayStates.delete(instanceKey)
  }, [instanceKey])

  useEffect(() => {
    setState({ inferenceStatus: null, statusSnapshot: null })
    const coordinator = coordinatorForScope(gatewayScope)
    const previous = observedGatewayStates.get(instanceKey)
    const gatewayStateChanged =
      previous !== undefined && previous.scope === gatewayScope && previous.state !== gatewayState
    observedGatewayStates.set(instanceKey, { scope: gatewayScope, state: gatewayState })

    return coordinator.addSubscriber(
      {
        gatewayState,
        onChange: next =>
          setState(prev =>
            prev.statusSnapshot === next.statusSnapshot && prev.inferenceStatus === next.inferenceStatus ? prev : next
          ),
        requestGateway
      },
      gatewayStateChanged
    )
  }, [gatewayScope, gatewayState, instanceKey, requestGateway])

  return state
}
