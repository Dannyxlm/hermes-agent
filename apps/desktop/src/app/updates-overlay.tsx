import { useStore } from '@nanostores/react'
import { useEffect, useState } from 'react'

import { BrandMark } from '@/components/brand-mark'
import { Button } from '@/components/ui/button'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
  preventCloseButtonAutoFocus
} from '@/components/ui/dialog'
import { ErrorIcon, ErrorState } from '@/components/ui/error-state'
import { Loader } from '@/components/ui/loader'
import { Progress } from '@/components/ui/progress'
import type {
  DesktopUpdateCommit,
  DesktopUpdateStage,
  DesktopUpdateStatus,
  DesktopVersionInfo,
  UpdaterMechanismClient
} from '@/global'
import { useI18n } from '@/i18n'
import { askAvaToUpdate } from '@/lib/ava-update-handoff'
import { writeClipboardText } from '@/lib/clipboard'
import { officialChangesUrl, usesCodexUpdates } from '@/lib/codex-update'
import { AlertCircle, Check, Copy, Terminal } from '@/lib/icons'
import { extractOfficialStableTag } from '@/lib/update-notes'
import { cn } from '@/lib/utils'
import { $backendUpdateWait, refreshBackendUpdatePreflight } from '@/store/backend-update-wait'
import { usePortalShell } from '@/store/shell-variant'
import {
  $backendUpdateApply,
  $backendUpdateChecking,
  $backendUpdateStatus,
  $desktopVersion,
  $updateApply,
  $updateChecking,
  $updateOverlayOpen,
  $updateOverlayTarget,
  $updateStatus,
  $upstreamTrackingChecking,
  applyBackendUpdate,
  applyUpdates,
  cancelBackendUpdate,
  checkBackendUpdates,
  checkUpdates,
  checkUpstreamTracking,
  dismissDiscontinuedNotice,
  forceBackendUpdate,
  resetUpdateApplyState,
  setUpdateOverlayOpen,
  type UpdateApplyState,
  type UpdateTarget,
  verifiedManagedBehind
} from '@/store/updates'

import { BackendUpdateWaitingView } from './backend-update-wait-panel'
import { DiscontinuedNotice } from './retirement-view'
import { UpdateErrorReport } from './update-error-report'
import { UpdatesOverlayIdleView } from './updates-overlay-idle'
import { PortalUpdateApplying, updatesDialogClass } from './updates-portal-views'

function overlayPhase(apply: UpdateApplyState): 'idle' | 'applying' | 'manual' | 'guiSkew' | 'error' {
  if (apply.stage === 'manual' || apply.stage === 'guiSkew') {
    return apply.stage
  }

  if (apply.applying || apply.stage === 'restart') {
    return 'applying'
  }

  return apply.stage === 'error' ? 'error' : 'idle'
}

function canResetApplyOnClose(next: boolean, phase: string, stage: DesktopUpdateStage): boolean {
  if (next || phase === 'applying') {
    return false
  }

  return stage === 'error' || stage === 'restart' || stage === 'manual' || stage === 'guiSkew'
}

function OverlayApplyingPhase({
  apply,
  backendWait,
  isBackend,
  onCancelWait,
  onClose,
  onForceInstall,
  statusMechanism
}: {
  apply: UpdateApplyState
  backendWait: ReturnType<typeof $backendUpdateWait.get>
  isBackend: boolean
  onCancelWait: () => void
  onClose: () => void
  onForceInstall: () => void
  statusMechanism?: UpdaterMechanismClient
}) {
  if (isBackend && backendWait.waitingForIdle) {
    return (
      <BackendUpdateWaitingView
        onCancel={onCancelWait}
        onContinueInBackground={onClose}
        onForce={onForceInstall}
        wait={backendWait}
      />
    )
  }

  return <ApplyingView apply={apply} isBackend={isBackend} statusMechanism={statusMechanism} />
}

interface OverlayBodyProps {
  apply: UpdateApplyState
  backendWait: ReturnType<typeof $backendUpdateWait.get>
  behind: number
  building: boolean
  buildMessage?: string
  checking: boolean
  desktopVersion: DesktopVersionInfo | null
  isBackend: boolean
  onCancelWait: () => void
  onCheck: () => void
  onClose: () => void
  onForceInstall: () => void
  onInstall: () => void
  phase: ReturnType<typeof overlayPhase>
  status: DesktopUpdateStatus | null
  target: UpdateTarget
  updateAvailable: boolean
}

function isHealthyManagedSource(status: DesktopUpdateStatus | null): boolean {
  const source = status?.managedSource

  if (!source) {
    return false
  }

  return (
    (source.availability === 'ready' || source.availability === 'stale') &&
    (Boolean(status.managedStable) || verifiedManagedBehind(source) !== null)
  )
}

function ManagedTechnicalDetails({
  checking,
  onCheckNow,
  status
}: {
  checking: boolean
  onCheckNow: () => void
  status: DesktopUpdateStatus
}) {
  const { t } = useI18n()
  const u = t.updates
  const source = status.managedSource

  if (!source) {
    return null
  }

  const currentTag = status.managedStable?.currentTag ?? extractOfficialStableTag(status)
  const rawBehind = verifiedManagedBehind(source)
  const overlayCount = rawBehind === null ? null : source.overlayCount
  const canCheck = source.refreshRequestAvailable && !checking
  const availabilityCopy = source.stale ? u.managedStale : u.managedReady

  return (
    <details className="min-w-0 px-4 text-xs">
      <summary className="cursor-pointer select-none text-muted-foreground hover:text-foreground">
        {u.technicalDetails}
      </summary>
      <div className="mt-3 grid min-w-0 grid-cols-[minmax(0,1fr)] gap-3">
        <div className="min-w-0 rounded-md border border-border/70 bg-muted/25 px-3 py-2">
          <p className="font-medium">{availabilityCopy}</p>
          {source.runningRelease ? (
            <p className="mt-1 truncate font-mono text-[11px] text-muted-foreground" title={source.runningRelease}>
              {u.managedRunningRelease}: {source.runningRelease}
            </p>
          ) : null}
        </div>

        <dl className="grid min-w-0 grid-cols-2 gap-2 text-xs">
          {currentTag ? (
            <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
              <dt className="text-muted-foreground">{u.managedCurrentVersion}</dt>
              <dd className="mt-1 truncate font-semibold">{currentTag}</dd>
            </div>
          ) : null}
          <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
            <dt className="text-muted-foreground">{u.managedLocalPatches}</dt>
            <dd className="mt-1 font-semibold">{overlayCount ?? u.managedUnknown}</dd>
          </div>
          <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
            <dt className="text-muted-foreground">{u.managedUpstream}</dt>
            <dd className="mt-1 truncate font-semibold">
              {rawBehind === null ? u.managedUnknown : u.managedCommitsBehind(rawBehind)}
            </dd>
          </div>
          <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
            <dt className="text-muted-foreground">{u.managedSourceRefs}</dt>
            <dd className="mt-1 font-semibold">
              {source.sourceRefsRemotelyReachable === true
                ? u.managedReachable
                : source.sourceRefsRemotelyReachable === false
                  ? u.managedNotReachable
                  : u.managedUnknown}
            </dd>
          </div>
        </dl>

        <div className="flex items-center justify-between gap-2">
          {source.refreshRequest?.requested ? (
            <span className="text-muted-foreground">{u.managedRefreshRequested}</span>
          ) : (
            <span />
          )}
          <Button disabled={!canCheck} onClick={onCheckNow} size="sm" variant="secondary">
            {checking ? u.checking : u.managedCheckNow}
          </Button>
        </div>
      </div>
    </details>
  )
}

function OverlayBody({
  apply,
  backendWait,
  behind,
  building,
  buildMessage,
  checking,
  desktopVersion,
  isBackend,
  onCancelWait,
  onCheck,
  onClose,
  onForceInstall,
  onInstall,
  phase,
  status,
  target,
  updateAvailable
}: OverlayBodyProps) {
  if (phase === 'applying') {
    return (
      <OverlayApplyingPhase
        apply={apply}
        backendWait={backendWait}
        isBackend={isBackend}
        onCancelWait={onCancelWait}
        onClose={onClose}
        onForceInstall={onForceInstall}
        statusMechanism={status?.mechanism}
      />
    )
  }

  if (phase === 'manual') {
    return <ManualView command={apply.command ?? null} isBackend={isBackend} message={apply.message} onDone={onClose} />
  }

  if (phase === 'guiSkew') {
    return <GuiSkewView message={apply.message} onDone={onClose} />
  }

  if (phase === 'error') {
    return (
      <ErrorView
        // One report per failure: switching target remounts the box.
        key={target}
        log={apply.log.map(entry => entry.message)}
        message={apply.message}
        onDismiss={onClose}
        onRetry={onInstall}
      />
    )
  }

  if (!isBackend && status?.retirement?.state === 'discontinued') {
    return (
      <DiscontinuedNotice
        onDismiss={() => {
          dismissDiscontinuedNotice(status.retirement!)
          onClose()
        }}
        retirement={status.retirement}
      />
    )
  }

  if (!isBackend && status?.retirement) {
    return null
  }

  if (status && target === 'client-upstream') {
    return <DesktopUpstreamTrackingView checking={checking} onCheckNow={onCheck} onDone={onClose} status={status} />
  }

  if (status && isBackend && status.managedSource && !isHealthyManagedSource(status)) {
    return (
      <ManagedSourceUpdateView
        building={building}
        buildMessage={buildMessage}
        checking={checking}
        onBuildCandidate={onInstall}
        onCheckNow={onCheck}
        status={status}
      />
    )
  }

  return (
    <UpdatesOverlayIdleView
      backendWait={backendWait}
      behind={behind}
      checking={checking}
      commits={status?.commits ?? []}
      footerDetails={
        status && isBackend && status.managedSource ? (
          <ManagedTechnicalDetails checking={checking} onCheckNow={onCheck} status={status} />
        ) : undefined
      }
      onForceInstall={isBackend ? onForceInstall : undefined}
      onInstall={onInstall}
      onLater={onClose}
      onRetryCheck={onCheck}
      status={status}
      target={target === 'client-upstream' ? 'client' : target}
      updateAvailable={updateAvailable}
      version={desktopVersion}
    />
  )
}

export function UpdatesOverlay() {
  const open = useStore($updateOverlayOpen)
  const target = useStore($updateOverlayTarget)

  const clientStatus = useStore($updateStatus)
  const clientChecking = useStore($updateChecking)
  const upstreamChecking = useStore($upstreamTrackingChecking)
  const clientApply = useStore($updateApply)
  const backendStatus = useStore($backendUpdateStatus)
  const backendChecking = useStore($backendUpdateChecking)
  const backendApply = useStore($backendUpdateApply)
  const backendWait = useStore($backendUpdateWait)
  const desktopVersion = useStore($desktopVersion)

  const isBackend = target === 'backend'
  const readOnlyUpstream = target === 'client-upstream'
  const status = isBackend ? backendStatus : clientStatus
  const checking = isBackend ? backendChecking : readOnlyUpstream ? upstreamChecking : clientChecking
  const apply = isBackend ? backendApply : clientApply
  const check = isBackend ? checkBackendUpdates : readOnlyUpstream ? checkUpstreamTracking : checkUpdates
  const install = isBackend ? applyBackendUpdate : applyUpdates

  useEffect(() => {
    if (open && !status && !checking) {
      void check()
    }
  }, [check, checking, open, status])

  const behind = status?.behind ?? 0
  const updateAvailable = status?.updateAvailable || behind > 0

  const phase = readOnlyUpstream ? 'idle' : overlayPhase(apply)
  const portal = usePortalShell()

  const healthyManaged = isBackend && isHealthyManagedSource(status)
  const codexManaged = usesCodexUpdates(status)

  useEffect(() => {
    if (
      open &&
      isBackend &&
      phase === 'idle' &&
      !codexManaged &&
      !$backendUpdateWait.get().preflightLoading
    ) {
      void refreshBackendUpdatePreflight()
    }
  }, [codexManaged, isBackend, open, phase])

  const canCloseApplying = isBackend
  // Only degraded managed-source and read-only upstream status panels stay on the narrow ops shell;
  // healthy managed updates flow through the native Portal / classic update sheet.
  const managedView = phase === 'idle' && (readOnlyUpstream || (isBackend && Boolean(status?.managedSource) && !healthyManaged))

  const dialogClassName = managedView
    ? 'max-w-sm'
    : updatesDialogClass(portal, phase, status, updateAvailable, isBackend)

  const handleClose = (next: boolean) => {
    if (phase === 'applying' && !canCloseApplying) {
      return
    }

    setUpdateOverlayOpen(next)

    if (!readOnlyUpstream && canResetApplyOnClose(next, phase, apply.stage)) {
      resetUpdateApplyState(target)
    }
  }

  const handleInstall = () => {
    if (isBackend) {
      void applyBackendUpdate({
        owner: backendWait.preflightOwner ?? undefined,
        ownerMode: backendWait.preflightOwnerMode
      })

      return
    }

    void install()
  }

  const handleCheckNow = () => {
    void (isBackend
      ? checkBackendUpdates({ force: true })
      : readOnlyUpstream
        ? checkUpstreamTracking()
        : checkUpdates({ force: true }))
  }

  const handleForceInstall = () => {
    void forceBackendUpdate()
  }

  const handleCancelWait = () => {
    void cancelBackendUpdate()
  }

  return (
    <Dialog onOpenChange={handleClose} open={open}>
      {/* This dialog has no inputs, so Radix's default autofocus would land on
          the close button and trigger its tooltip immediately on open. */}
      <DialogContent
        // The error box grows (output, inline report notice), and so does a
        // failed check's message: let the body scroll there so short windows
        // still reach Upload and the end of the error. The read-only upstream
        // details must stay reachable in short windows too.
        bodyClassName={cn(
          'p-0 gap-0',
          phase !== 'error' && !isBackend && !readOnlyUpstream && !status?.error && 'overflow-hidden'
        )}
        className={dialogClassName}
        onOpenAutoFocus={preventCloseButtonAutoFocus}
        showCloseButton={phase !== 'applying' || canCloseApplying}
      >
        <OverlayBody
          apply={apply}
          backendWait={backendWait}
          behind={behind}
          building={isBackend && backendApply.applying}
          buildMessage={isBackend ? backendApply.message : undefined}
          checking={checking}
          desktopVersion={desktopVersion}
          isBackend={isBackend}
          onCancelWait={handleCancelWait}
          onCheck={handleCheckNow}
          onClose={() => handleClose(false)}
          onForceInstall={handleForceInstall}
          onInstall={handleInstall}
          phase={phase}
          status={status}
          target={target}
          updateAvailable={updateAvailable}
        />
      </DialogContent>
    </Dialog>
  )
}

function OfficialUpdateDetails({
  base,
  commits,
  target
}: {
  base?: string | null
  commits: readonly DesktopUpdateCommit[]
  target?: string | null
}) {
  const { t } = useI18n()
  const url = officialChangesUrl(base, target)

  return (
    <section className="grid gap-2">
      <p className="text-sm font-medium">{t.updates.seeWhatsNew}</p>
      {commits.length > 0 ? (
        <ul className="grid max-h-48 gap-2 overflow-y-auto text-xs">
          {commits.map(commit => (
            <li key={commit.sha}>{commit.summary}</li>
          ))}
        </ul>
      ) : null}
      <Button asChild size="sm" variant="textStrong">
        <a
          href={url}
          onClick={event => {
            if (window.hermesDesktop?.openExternal) {
              event.preventDefault()
              void window.hermesDesktop.openExternal(url)
            }
          }}
          rel="noreferrer"
          target="_blank"
        >
          {t.updates.releaseNotes}
        </a>
      </Button>
    </section>
  )
}

export function DesktopUpstreamTrackingView({
  checking,
  onCheckNow,
  onDone,
  status
}: {
  checking: boolean
  onCheckNow: () => void
  onDone: () => void
  status: DesktopUpdateStatus
}) {
  const { t } = useI18n()
  const u = t.updates
  const source = status.upstreamTracking

  if (!source) {
    return (
      <div className="grid gap-4 px-6 pb-6 pt-8 pr-8">
        <div className="flex flex-col items-center gap-3 text-center">
          <ErrorIcon />
          <DialogTitle className="text-center text-lg">{u.desktopUpstreamError}</DialogTitle>
          <DialogDescription className="text-center text-sm">{u.desktopUpstreamUnavailable}</DialogDescription>
        </div>
        <div className="flex justify-center">
          <Button disabled={checking} onClick={onCheckNow} size="sm">
            {u.tryAgain}
          </Button>
        </div>
      </div>
    )
  }

  const stateCopy = {
    error: u.desktopUpstreamError,
    ready: u.desktopUpstreamReady,
    stale: u.desktopUpstreamStale
  }[source.state]

  const installedIdentity =
    [source.installedRepository, source.installedSha?.slice(0, 12)].filter(Boolean).join('@') || u.managedUnknown

  const officialIdentity = source.targetSha
    ? `${source.repository}@${source.targetSha.slice(0, 12)}`
    : `${source.repository}/${source.branch}`

  const degraded = source.state !== 'ready' || source.identityDirty

  return (
    <div className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-5 px-6 pb-6 pt-7 pr-8">
      <div className="flex flex-col items-center gap-3 text-center">
        <BrandMark className="size-14" />
        <DialogTitle className="text-center text-xl">
          {!degraded && (source.behind ?? 0) > 0 ? u.availableTitle : u.desktopUpstreamTitle}
        </DialogTitle>
        <DialogDescription className="max-w-prose text-center text-sm leading-5">
          {usesCodexUpdates(status) ? u.managedSubtitle : u.desktopUpstreamSubtitle}
        </DialogDescription>
      </div>

      <div className="min-w-0 rounded-md border border-border/70 bg-muted/25 px-4 py-3">
        <div className="flex items-start gap-2">
          {degraded ? (
            <AlertCircle className="mt-0.5 size-4 shrink-0 text-ds-warning" />
          ) : (
            <Check className="mt-0.5 size-4 shrink-0 text-ds-success" />
          )}
          <div className="min-w-0">
            <p className="text-sm font-medium">
              {!degraded && (source.behind ?? 0) > 0 ? u.managedCommitsBehind(source.behind!) : stateCopy}
            </p>
            {source.message ? <p className="mt-1 text-xs text-muted-foreground">{source.message}</p> : null}
            {source.identityDirty ? <p className="mt-1 text-xs text-ds-warning">{u.desktopUpstreamDirty}</p> : null}
          </div>
        </div>
      </div>

      <OfficialUpdateDetails base={source.officialBaseSha} commits={source.commits ?? []} target={source.targetSha} />
      {usesCodexUpdates(status) ? (
        <Button onClick={() => askAvaToUpdate(status)}>{u.askAvaUpdateAction}</Button>
      ) : null}

      <details className="min-w-0 text-xs">
        <summary className="cursor-pointer text-muted-foreground">{u.technicalDetails}</summary>
        <div className="mt-3">
          <dl className="grid min-w-0 grid-cols-2 gap-2 text-xs">
            <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
              <dt className="text-muted-foreground">{u.desktopUpstreamBehind}</dt>
              <dd className="mt-1 font-semibold">{source.behind === null ? u.managedUnknown : source.behind}</dd>
            </div>
            <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
              <dt className="text-muted-foreground">{u.desktopUpstreamAhead}</dt>
              <dd className="mt-1 font-semibold">{source.ahead === null ? u.managedUnknown : source.ahead}</dd>
            </div>
            <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
              <dt className="text-muted-foreground">{u.desktopUpstreamInstalled}</dt>
              <dd className="mt-1 truncate font-mono text-[11px] font-semibold">{installedIdentity}</dd>
            </div>
            <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
              <dt className="text-muted-foreground">{u.desktopUpstreamOfficial}</dt>
              <dd className="mt-1 truncate font-mono text-[11px] font-semibold">{officialIdentity}</dd>
            </div>
          </dl>
        </div>
        <p className="mt-3 text-muted-foreground">{u.desktopUpstreamReadOnlyNotice}</p>
      </details>

      <div className="grid grid-cols-2 gap-2">
        <Button disabled={checking} onClick={onCheckNow} variant="secondary">
          {checking ? u.checking : u.managedCheckNow}
        </Button>
        <Button onClick={onDone}>{u.done}</Button>
      </div>
    </div>
  )
}

export function ManagedSourceUpdateView({
  building,
  buildMessage,
  checking,
  onBuildCandidate,
  onCheckNow,
  status
}: {
  building: boolean
  buildMessage?: string
  checking: boolean
  onBuildCandidate: () => void
  onCheckNow: () => void
  status: DesktopUpdateStatus
}) {
  const { t } = useI18n()
  const u = t.updates
  const source = status.managedSource

  if (!source) {
    return null
  }

  const availabilityCopy = {
    invalid: u.managedInvalid,
    missing: u.managedMissing,
    ready: source.stale ? u.managedStale : u.managedReady,
    stale: u.managedStale,
    unreadable: u.managedUnreadable
  }[source.availability]

  const candidate = source.candidateStatus ? u.managedCandidateStatuses[source.candidateStatus] : u.managedUnknown

  const behind = verifiedManagedBehind(source)
  const overlayCount = behind === null ? null : source.overlayCount
  const canCheck = source.refreshRequestAvailable && !checking
  const canBuild = source.canBuildCandidate && source.candidateRequestAvailable && !building

  return (
    <div className="grid min-w-0 grid-cols-[minmax(0,1fr)] gap-5 px-6 pb-6 pt-7 pr-8">
      <div className="flex flex-col items-center gap-3 text-center">
        <BrandMark className="size-14" />
        <DialogTitle className="text-center text-xl">
          {behind !== null && behind > 0 ? u.availableTitle : u.managedTitle}
        </DialogTitle>
        <DialogDescription className="max-w-prose text-center text-sm leading-5">{u.managedSubtitle}</DialogDescription>
      </div>

      <div className="min-w-0 rounded-md border border-border/70 bg-muted/25 px-4 py-3">
        <div className="flex items-start gap-2">
          {source.stale || source.availability !== 'ready' ? (
            <AlertCircle className="mt-0.5 size-4 shrink-0 text-ds-warning" />
          ) : (
            <Check className="mt-0.5 size-4 shrink-0 text-ds-success" />
          )}
          <div className="min-w-0">
            <p className="text-sm font-medium">{availabilityCopy}</p>
            {source.runningRelease ? (
              <p className="mt-1 truncate font-mono text-[11px] text-muted-foreground" title={source.runningRelease}>
                {u.managedRunningRelease}: {source.runningRelease}
              </p>
            ) : null}
          </div>
        </div>
      </div>

      <OfficialUpdateDetails
        base={source.runningUpstreamBase}
        commits={status.commits ?? []}
        target={source.upstreamHead}
      />
      <Button onClick={() => askAvaToUpdate(status)}>{u.askAvaUpdateAction}</Button>

      <dl className="grid min-w-0 grid-cols-2 gap-2 text-xs">
        <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
          <dt className="text-muted-foreground">{u.managedUpstream}</dt>
          <dd className="mt-1 font-semibold">{behind === null ? u.managedUnknown : u.managedCommitsBehind(behind)}</dd>
        </div>
        <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
          <dt className="text-muted-foreground">{u.managedCandidate}</dt>
          <dd className="mt-1 font-semibold">{candidate}</dd>
        </div>
        <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
          <dt className="text-muted-foreground">{u.managedLocalPatches}</dt>
          <dd className="mt-1 font-semibold">{overlayCount ?? u.managedUnknown}</dd>
        </div>
        <div className="min-w-0 rounded-md border border-border/70 px-3 py-2">
          <dt className="text-muted-foreground">{u.managedSourceRefs}</dt>
          <dd className="mt-1 font-semibold">
            {source.sourceRefsRemotelyReachable === true
              ? u.managedReachable
              : source.sourceRefsRemotelyReachable === false
                ? u.managedNotReachable
                : u.managedUnknown}
          </dd>
        </div>
      </dl>

      {source.blockers?.length ? (
        <div>
          <p className="text-xs font-semibold uppercase tracking-wide text-muted-foreground">{u.managedBlockers}</p>
          <ul className="mt-2 grid gap-1.5 text-xs">
            {source.blockers.map(blocker => (
              <li className="flex items-start gap-2" key={blocker}>
                <AlertCircle className="mt-0.5 size-3.5 shrink-0 text-ds-warning" />
                <span>{blocker}</span>
              </li>
            ))}
          </ul>
        </div>
      ) : null}

      {source.nextAction ? (
        <p className="rounded-md bg-muted/35 px-3 py-2 text-xs leading-5">
          <span className="font-semibold">{u.managedNextAction}: </span>
          {source.nextAction}
        </p>
      ) : null}

      {source.refreshRequest?.requested ? (
        <p className="text-center text-xs text-muted-foreground">{u.managedRefreshRequested}</p>
      ) : null}
      {buildMessage ? <p className="text-center text-xs text-muted-foreground">{buildMessage}</p> : null}

      <div className="grid grid-cols-2 gap-2">
        <Button disabled={!canCheck} onClick={onCheckNow} variant="secondary">
          {checking ? u.checking : u.managedCheckNow}
        </Button>
        <Button disabled={!canBuild} onClick={onBuildCandidate}>
          {building ? u.managedRequestingCandidate : u.managedBuildCandidate}
        </Button>
      </div>

      <p className="text-center text-[11px] leading-4 text-muted-foreground">{u.managedRequestOnlyNotice}</p>
    </div>
  )
}

function ManualView({
  command,
  isBackend,
  message,
  onDone
}: {
  command: string | null
  isBackend: boolean
  message?: string
  onDone: () => void
}) {
  const { t } = useI18n()
  const u = t.updates
  const [copied, setCopied] = useState(false)
  const guidance: string | undefined = message && message !== command ? message : undefined

  const handleCopy = () => {
    if (!command) {
      return
    }

    void writeClipboardText(command).then(() => {
      setCopied(true)
      window.setTimeout(() => setCopied(false), 1800)
    })
  }

  // No command (e.g. the Linux sandbox-blocked relaunch): render the explanatory
  // message + a Done button, not a copy-a-command box.
  if (!command) {
    return (
      <div className="grid gap-5 px-6 pb-6 pt-7 pr-8">
        <div className="flex flex-col items-center gap-3 text-center">
          <Terminal className="size-8 text-primary" />

          <DialogTitle className="text-center text-xl">
            {isBackend ? u.manualUnavailableTitle : u.manualTitle}
          </DialogTitle>
          <DialogDescription className="text-center text-sm">{message || u.manualPickedUp}</DialogDescription>
        </div>

        <Button className="font-semibold" onClick={onDone} size="lg" variant="secondary">
          {u.done}
        </Button>
      </div>
    )
  }

  return (
    <div className="grid gap-5 px-6 pb-6 pt-7 pr-8">
      <div className="flex flex-col items-center gap-3 text-center">
        <Terminal className="size-8 text-primary" />

        <DialogTitle className="text-center text-xl">{u.manualTitle}</DialogTitle>
        <DialogDescription className="text-center text-sm">
          {guidance ?? (isBackend ? u.manualBodyBackend : u.manualBody)}
        </DialogDescription>
      </div>

      <button
        className={cn(
          'group flex w-full items-center justify-between gap-3 rounded-md border px-4 py-3 text-left transition-colors',
          copied ? 'border-primary/50' : 'border-(--stroke-nous) hover:border-(--ui-stroke-secondary)'
        )}
        onClick={handleCopy}
        type="button"
      >
        <code className="min-w-0 flex-1 truncate select-all font-mono text-sm text-foreground">
          <span className="select-none text-muted-foreground">$ </span>
          {command}
        </code>
        <span
          className={cn(
            'flex shrink-0 items-center gap-1 text-xs font-medium transition-colors',
            copied ? 'text-primary' : 'text-muted-foreground group-hover:text-foreground'
          )}
        >
          {copied ? <Check className="size-3.5" /> : <Copy className="size-3.5" />}
          {copied ? u.copied : u.copy}
        </span>
      </button>

      {!guidance && (
        <p className="text-center text-xs text-muted-foreground">
          {isBackend ? u.manualPickedUpBackend : u.manualPickedUp}
        </p>
      )}

      <Button className="font-semibold" onClick={onDone} size="lg" variant="secondary">
        {u.done}
      </Button>
    </div>
  )
}

// Linux GUI/backend skew (#45205): backend updated, but the running desktop app
// package (AppImage/.deb/.rpm) was NOT changed. Closeable terminal state that
// tells the user to update/reinstall the desktop app — never claims the GUI was
// updated.
function GuiSkewView({ message, onDone }: { message?: string; onDone: () => void }) {
  const { t } = useI18n()
  const u = t.updates

  return (
    <div className="grid gap-5 px-6 pb-6 pt-7 pr-8">
      <div className="flex flex-col items-center gap-3 text-center">
        <AlertCircle className="size-8 text-ds-warning" />

        <DialogTitle className="text-center text-xl">{u.guiSkewTitle}</DialogTitle>
        <DialogDescription className="max-w-prose text-center text-sm leading-5 text-muted-foreground">
          {message || u.guiSkewBody}
        </DialogDescription>
      </div>

      <Button className="font-semibold" onClick={onDone} size="lg" variant="secondary">
        {u.done}
      </Button>
    </div>
  )
}

function ApplyingView({
  apply,
  isBackend,
  statusMechanism
}: {
  apply: UpdateApplyState
  isBackend: boolean
  statusMechanism?: UpdaterMechanismClient
}) {
  const { t } = useI18n()
  const u = t.updates
  const portal = usePortalShell()
  const label = u.stages[apply.stage as DesktopUpdateStage] ?? u.stages.idle
  const isWindowsPackage = statusMechanism === 'app-installer' || statusMechanism === 'microsoft-store'

  const body = isWindowsPackage ? u.applyingBodyAppInstaller : isBackend ? u.applyingBodyBackend : u.applyingBody

  const currentMessage = apply.message.trim()
  const recentLog = apply.log.slice(-4)

  const percent =
    typeof apply.percent === 'number' && Number.isFinite(apply.percent)
      ? Math.max(2, Math.min(100, Math.round(apply.percent)))
      : null

  if (portal) {
    return <PortalUpdateApplying apply={apply} body={body} closeNote={u.applyingClose} label={u.stages.update} />
  }

  return (
    <div className="grid gap-5 px-6 pb-6 pt-7">
      <div className="flex flex-col items-center gap-3 text-center">
        <Loader className="size-16" label={label} type="lemniscate-bloom" />

        <DialogTitle className="text-center text-xl">{label}</DialogTitle>
        <DialogDescription className="text-center text-sm">{body}</DialogDescription>

        {currentMessage ? (
          <p className="max-w-lg break-words text-center text-xs leading-5 text-muted-foreground">{currentMessage}</p>
        ) : null}
      </div>

      <Progress
        aria-label={label}
        indeterminate={percent === null}
        size="lg"
        value={percent === null ? 0 : percent / 100}
      />

      {recentLog.length > 1 ? (
        <div className="max-h-24 overflow-hidden rounded-md border border-border/70 bg-muted/35 px-3 py-2 text-left font-mono text-[11px] leading-4 text-muted-foreground">
          {recentLog.map((entry, index) => (
            <div className="truncate" key={`${entry.at}-${index}`}>
              {entry.message}
            </div>
          ))}
        </div>
      ) : null}

      <p className="text-center text-xs text-muted-foreground">{u.applyingClose}</p>
    </div>
  )
}

function ErrorView({
  log,
  message,
  onDismiss,
  onRetry
}: {
  log: readonly string[]
  message: string
  onDismiss: () => void
  onRetry: () => void
}) {
  const { t } = useI18n()
  const u = t.updates

  return (
    <ErrorState
      className="px-6 pb-6 pt-7 pr-8"
      description={
        <DialogDescription className="max-w-prose text-center text-sm leading-5 text-muted-foreground">
          {message || u.errorBody}
        </DialogDescription>
      }
      title={<DialogTitle className="text-center text-xl font-semibold tracking-tight">{u.errorTitle}</DialogTitle>}
    >
      <div className="flex flex-wrap items-center justify-end gap-2">
        <Button onClick={onDismiss} variant="text">
          {u.notNow}
        </Button>
        <Button className="font-semibold" onClick={onRetry} size="lg">
          {u.tryAgain}
        </Button>
      </div>
      <UpdateErrorReport log={log} message={message || u.errorBody} />
    </ErrorState>
  )
}
