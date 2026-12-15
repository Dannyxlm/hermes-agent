import { useEffect, useState } from 'react'

import { getStatus } from '@/hermes'
import { type I18nContextValue, useI18n } from '@/i18n'
import { queryClient } from '@/lib/query-client'
import { evaluateRuntimeReadiness, type RuntimeReadinessResult } from '@/lib/runtime-readiness'
import { isSignedOutStatus } from '@/lib/signed-out-status'
import { $freeTierStatus, refreshFreeTierStatus, setFreeTierRoute } from '@/store/free-tier'
import { $setupReadyTick } from '@/store/live-sync'
import { dismissNotification, notify } from '@/store/notifications'
import { $desktopOnboarding, isLocalRuntimeUnavailable, settleLocalRuntimeNotice } from '@/store/onboarding'
import { $currentModel } from '@/store/session'
import {
  hasMessagingGatewayPlatform,
  setMessagingGatewayPlatformsEnabled
} from '@/store/sidebar-messaging'
import type { StatusResponse } from '@/types/hermes'

// Shared query key for `/api/status` snapshots (`staleTime: 30_000`).
export const STATUS_SNAPSHOT_QUERY_KEY = ['status-snapshot'] as const
export const STATUS_SNAPSHOT_STALE_MS = 30_000

// Statusbar health is ambient chrome, not live data — nothing the user acts on
// within seconds. 60s + an actively-viewed check keeps traffic low; focus and
// visibility listeners refresh immediately on return.
const REFRESH_MS = 60_000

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
  warningMessage: string
}

class StatusScopeCoordinator {
  private readonly subscribers = new Set<Subscriber>()
  private statusSnapshot: StatusResponse | null = null
  private inferenceStatus: RuntimeReadinessResult | null = null
  private timer: number | undefined
  private sharedProfileWarning = false
  private sharedProfileNoticeId: string | undefined
  private readinessAnswered = false
  private localDownStreak = 0
  private localRecheckAt = 0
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

  private async refreshReadiness(): Promise<void> {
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
          readiness ? this.refreshReadiness() : Promise.resolve()
        ])

        if (this.disposed || this.subscribers.size === 0) {
          return
        }

        if (statusResult.status === 'fulfilled' && !isSignedOutStatus(statusResult.value)) {
          const next = statusResult.value
          this.statusSnapshot =
            JSON.stringify(this.statusSnapshot) === JSON.stringify(next) ? this.statusSnapshot : next
          setMessagingGatewayPlatformsEnabled(hasMessagingGatewayPlatform(next.gateway_platforms))
          const warning = Boolean(next.shared_profile_warning)
          const warningMessage = this.primarySubscriber()?.warningMessage ?? ''

          if (warning !== this.sharedProfileWarning) {
            if (this.sharedProfileNoticeId) {
              dismissNotification(this.sharedProfileNoticeId)
            }

            this.sharedProfileWarning = warning
            this.sharedProfileNoticeId = warning && warningMessage ? notify({ kind: 'warning', message: warningMessage }) : undefined
          }

          this.publishState()
        }
      } finally {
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
    this.resetLocalBackoff()

    if (freeTierScope !== undefined && freeTierScope !== this.scope) {
      $freeTierStatus.set(null)
    }

    freeTierScope = this.scope

    const onReturn = () => {
      if (this.isViewed() && !this.disposed && this.subscribers.size > 0) {
        this.clearTimer()
        void this.refresh({ readiness: true })
      }
    }

    const unsubscribeSetupReady = $setupReadyTick.listen(() => void this.refreshReadiness())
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
    this.unsubscribers.forEach(fn => fn())
    this.unsubscribers = []
    this.clearTimer()

    if (this.sharedProfileNoticeId) {
      dismissNotification(this.sharedProfileNoticeId)
      this.sharedProfileNoticeId = undefined
    }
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
  const { t }: I18nContextValue = useI18n()
  const warningMessage: string = t.notifications.sharedProfileWarning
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
            prev.inferenceStatus === next.inferenceStatus && prev.statusSnapshot === next.statusSnapshot ? prev : next
          ),
        requestGateway,
        warningMessage
      },
      gatewayStateChanged
    )
  }, [gatewayScope, gatewayState, instanceKey, requestGateway, warningMessage])

  return state
}
