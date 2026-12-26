import { useCallback, useEffect, useEffectEvent } from 'react'

import {
  interruptedSessionTabs,
  type PendingTabRecovery,
  rememberPendingTab
} from '@/app/chat/pending-session-recovery'
import {
  $pendingSessionTiles,
  bindPendingSessionTile,
  failPendingSessionTile,
  openPendingSessionTile,
  pendingTileOpen
} from '@/app/chat/pending-session-tile'
import { defaultNewSessionTarget } from '@/app/session/new-session-route'
import type { useI18n } from '@/i18n'
import { takeSessionDraft } from '@/store/composer'
import { draftStorageKey } from '@/store/composer-draft-owner'
import { readDraftRetry } from '@/store/composer-draft-retry'
import { hasOutgoingSend } from '@/store/composer-outbox'
import { getQueuedPrompts } from '@/store/composer-queue'
import { prioritizeFirstPrompt } from '@/store/first-prompt'
import { noteDraftTabFolder } from '@/store/fresh-draft-cwd'
import { retainGatewayForAgent } from '@/store/gateway'
import { notify, notifyError } from '@/store/notifications'
import {
  $activeGatewayProfile,
  $newChatProfile,
  $profiles,
  type AgentProfileRoute,
  ensureGatewayProfile,
  isLegacyNewChatProfile,
  normalizeProfileKey,
  resolveActiveSourceOwnerRoute,
  resolveNewChatOwnerRoute
} from '@/store/profile'
import { projectProfile, resolveNewSessionCwd } from '@/store/projects'
import {
  $connection,
  setCurrentCwdExplicit,
  setCurrentCwdTransient,
  setSessionOwnerHint,
  setWorkspaceCwdOwner
} from '@/store/session'
import { requestForSessionProfile, type SessionOwnerRoute } from '@/store/session-request-router'
import {
  $sessionTiles,
  holdSessionOwnerUntilForeground,
  type SessionTileWorkspaceScope,
  type TileDock
} from '@/store/session-states'
import { broadcastSessionsChanged } from '@/store/session-sync'
import { sameSessionOwner } from '@/store/session-tile-identity'
import type { SessionCreateResponse } from '@/types/hermes'

import { markSessionCreatedThisRun } from './created-this-run'
import type { SessionActionsOptions } from './options'
import {
  buildNewSessionTileCreate,
  claimPendingProjectForTile,
  createNewSessionTile,
  restoredProjectCreate,
  settlePendingProjectAfterCreate
} from './pending-project-create'
import { backgroundRuntimeOptions, runtimeOwner, runtimeOwnerProfile } from './runtime-owner'
import { captureCreateGateway } from './session-create-request'
import { tileWorkspaceScope } from './tile-workspace-scope'
import { applyRuntimeInfo, upsertOptimisticSession, upsertUnlistedSessionOwner } from './utils'

interface TileOptions {
  anchor?: string
  before?: null | string
  cwd?: null | string
  /** Bind the create to the armed project New chat (`$pendingPortalProjectForNewChat`). */
  claimPendingProject?: boolean
  listed?: boolean
  profile?: string
  route?: AgentProfileRoute | null
  workspaceScope?: SessionTileWorkspaceScope
}

type TileActions = Pick<
  SessionActionsOptions,
  'activeSessionIdRef' | 'requestGateway' | 'selectedStoredSessionIdRef' | 'updateSessionState'
>
type TileCopy = ReturnType<typeof useI18n>['t']['desktop']

/** A stored id can already belong to another machine's closed chat. Keep
 *  both drafts and the recovery record until this destination is clear. */
function occupiedDraftDestination(id: string, owner: string | SessionOwnerRoute): boolean {
  const scoped = draftStorageKey(id, owner)
  const keys = scoped === id ? [id] : [id, scoped]
  if (getQueuedPrompts(id).length) {
    return true
  }

  return (
    keys.some(key => {
      const draft = takeSessionDraft(key)

      return Boolean(draft.text.trim() || draft.attachments.length || readDraftRetry(key))
    }) || hasOutgoingSend(...keys)
  )
}

function resolveTileTarget(options?: TileOptions) {
  // A tile anchored at a project path belongs to the profile the project
  // tree is rendered under — the same owner the fresh-draft "+" pins
  // (#79005). The occupied-chat "+" and project-row drags reach this
  // path instead, where a stale $newChatProfile pin would otherwise win
  // and land the session in the wrong profile (#124265). All-profiles
  // view has no owner and keeps the ordinary fallback.
  const projectOwnerProfile =
    options?.profile === undefined && typeof options?.cwd === 'string' ? (projectProfile() ?? undefined) : undefined

  const optionProfile = options?.profile ?? projectOwnerProfile

  // Fresh tile → the caller's workspace when one was named (the sidebar
  // "+" on a project/worktree lane), explicit null means Home/detached,
  // else the resolved new-session cwd (project scope → configured default).
  // `options?.cwd || resolve…` is wrong for Home: null is falsy and used
  // to fall through into the last project folder while main chat was
  // occupied (openTab path for "New session in Home").
  const explicitTarget =
    optionProfile !== undefined || options?.cwd !== undefined || options?.workspaceScope?.ownerRoute !== undefined

  const defaultTarget = options?.route === undefined && !explicitTarget ? defaultNewSessionTarget() : null

  // The project tree is rendered by the ACTIVE source: its profile pairs
  // with that source, never with the source a stale new-chat pin captured
  // on another connection (right profile, wrong host).
  const capturedRoute =
    options?.route !== undefined
      ? options.route
      : (options?.workspaceScope?.ownerRoute ??
        (defaultTarget
          ? defaultTarget.route
          : projectOwnerProfile
            ? resolveActiveSourceOwnerRoute(projectOwnerProfile)
            : resolveNewChatOwnerRoute(optionProfile)))

  // A named local profile uses the legacy profile-only transport (no
  // connectionId). Tab-strip "+" omits `options.profile`; the draft or
  // active profile is still the owner. Unique non-default local roster
  // names stay authoritative; default/remote/duplicate stay unresolved.
  const requestedProfile = normalizeProfileKey(
    optionProfile || defaultTarget?.profile || $newChatProfile.get() || $activeGatewayProfile.get()
  )
  return { capturedRoute, defaultTarget, explicitTarget, optionProfile, requestedProfile }
}

function resolveTileWorkspace(options: TileOptions | undefined, restored: PendingTabRecovery | undefined) {
  const { capturedRoute, defaultTarget, explicitTarget, optionProfile, requestedProfile } = resolveTileTarget(options)
  const legacyOwnerProfile =
    options?.route == null &&
    !capturedRoute &&
    requestedProfile !== null &&
    requestedProfile !== 'default' &&
    $connection.get()?.mode !== 'remote' &&
    $profiles.get().filter(profile => normalizeProfileKey(profile.name) === requestedProfile).length === 1
      ? requestedProfile
      : undefined

  const workspaceScope =
    restored?.scope ?? tileWorkspaceScope(options?.workspaceScope, capturedRoute, legacyOwnerProfile)
  const legacyProfileIntent =
    options?.route === null ||
    defaultTarget?.route === null ||
    (!capturedRoute && isLegacyNewChatProfile(requestedProfile))

  // The default folder belongs to the profile the session is created in.
  // A dialled route names it: the Bot Mode "+" aims at the bot's profile
  // while requestedProfile still holds the window's.
  const cwd =
    options?.cwd === null
      ? ''
      : typeof options?.cwd === 'string'
        ? options.cwd.trim()
        : resolveNewSessionCwd(runtimeOwnerProfile(capturedRoute, requestedProfile))

  // A recovered tab carries a resolved path even when that folder
  // was inherited. Only the frozen request still records that choice.
  const explicitCwd = restored ? restored.params.cwd_explicit === true : typeof options?.cwd === 'string'

  return {
    capturedRoute,
    cwd,
    explicitCwd,
    explicitTarget,
    legacyOwnerProfile,
    legacyProfileIntent,
    optionProfile,
    requestedProfile,
    workspaceScope
  }
}

export function useNewSessionTile(
  { activeSessionIdRef, requestGateway, selectedStoredSessionIdRef, updateSessionState }: TileActions,
  copy: TileCopy
) {
  /** Create a fresh session and open it as a tile — leaves the primary chat alone.
   *  Used by the New session row's "Open in split" menu and the tab-strip "+".
   *
   *  `listed` (default true) controls sidebar visibility. A brand-new backend
   *  session is IN-MEMORY only until its first turn persists a row, so
   *  `listSessions(min_messages=1)` already hides an unused one — the sidebar
   *  pollution comes solely from the optimistic upsert here. The tab-strip "+"
   *  passes `listed: false` so an unused new tab never clutters the session
   *  list (Cursor-style draft tab); it surfaces on the next refresh once the
   *  first message persists a turn. "Open in split" keeps the listed behavior. */
  const openNewSessionTile = useCallback(
    async (dir: TileDock = 'right', options?: TileOptions, restored?: PendingTabRecovery) => {
      const listed = options?.listed ?? true

      try {
        const {
          capturedRoute,
          cwd,
          explicitCwd,
          explicitTarget,
          legacyOwnerProfile,
          legacyProfileIntent,
          optionProfile,
          requestedProfile,
          workspaceScope
        } = resolveTileWorkspace(options, restored)
        const gateway = captureCreateGateway(capturedRoute, requestedProfile, requestGateway, restored?.connectionId)

        if (workspaceScope.ownerRoute && !sameSessionOwner(workspaceScope.ownerRoute, capturedRoute)) {
          throw new Error(copy.sessionUnavailable)
        }

        // Bot tabs inherit the agent's model and tool profile. A user-created
        // side chat is never born hidden. Plumbing chats are minted separately.
        const pendingProject = restored
          ? restoredProjectCreate(restored)
          : options?.claimPendingProject
            ? claimPendingProjectForTile(
                capturedRoute,
                requestedProfile,
                legacyProfileIntent && optionProfile ? null : gateway.connectionId
              )
            : null
        let params = restored?.params
        let activating: PendingTabRecovery['activating'] = restored
          ? restored.activating
          : capturedRoute
            ? undefined
            : legacyProfileIntent
              ? 'legacy'
              : 'selected'
        const placement = {
          canReuse: () => gateway.canReuse(Boolean(activating)),
          anchor: options?.anchor,
          before: options?.before,
          cwd,
          dir,
          generic:
            restored?.generic ??
            (dir === 'center' &&
              !listed &&
              !explicitTarget &&
              options?.route === undefined &&
              !options?.claimPendingProject),
          profile: requestedProfile,
          scope: workspaceScope
        }

        const draft = openPendingSessionTile(placement, () => void create(), restored?.key)
        const remember = (request: Record<string, unknown>) =>
          rememberPendingTab(draft.key, {
            ...placement,
            activating,
            anchor: draft.anchor,
            connectionId: gateway.connectionId,
            key: draft.key,
            listed,
            params: request,
            projectId: pendingProject?.pending?.projectId,
            projectOwnerIsLocal: pendingProject?.sendOwner.connectionId === null ? true : undefined
          })

        const assertFreshDestination = (stored: string | undefined, created: SessionCreateResponse) => {
          // A create is never a resume. A duplicate result must not hijack
          // a live conversation, change its ownership or close its runtime.
          if (
            !created.session_id ||
            selectedStoredSessionIdRef.current === stored ||
            activeSessionIdRef.current === created.session_id ||
            (stored &&
              occupiedDraftDestination(stored, capturedRoute ?? workspaceScope.ownerProfile ?? requestedProfile)) ||
            $sessionTiles.get().some(tile => tile.storedSessionId === stored || tile.runtimeId === created.session_id)
          ) {
            throw new Error(copy.createSessionFailed)
          }
        }

        const publish = (stored: string, created: SessionCreateResponse) => {
          if (draft.waiting) {
            prioritizeFirstPrompt(created.session_id)
          }

          markSessionCreatedThisRun(stored)
          noteDraftTabFolder(created.session_id, cwd)

          // Seed the per-runtime cache so the tile renders immediately without a
          // redundant resume. Only add the row to the SIDEBAR when `listed` — an
          // unlisted (draft) tab stays out of the session list until its first
          // turn persists and a refresh surfaces it. An unlisted draft still
          // records an ownership stub (same stamps, off-list atom): without it a
          // draft minted on the legacy ambient route (null route) owns NOTHING
          // the ladder reads — no tile route, no hint, no row — and its
          // immediate session.resume fails closed on multi-profile installs
          // (#102792).
          if (listed) {
            upsertOptimisticSession(created, stored, null, null, null, undefined, capturedRoute)
          } else {
            upsertUnlistedSessionOwner(created, stored, capturedRoute)
          }

          settlePendingProjectAfterCreate(pendingProject, stored)

          // A tile lives in its OWN worktree, so it must not run the full
          // foreground composer publish. A CENTER tile is the focused surface,
          // though, and the Files pane still keys off the global `$currentCwd` —
          // so the right rail kept showing the previous session's tree when a
          // Project "+" created a session while the main chat was occupied
          // (#76696). Split/side tiles deliberately stay isolated.
          const tileOwner = runtimeOwner(capturedRoute, requestedProfile)
          const runtimeInfo = applyRuntimeInfo(created.info, backgroundRuntimeOptions(capturedRoute, requestedProfile))
          updateSessionState(
            created.session_id,
            state => ({ ...state, ...(runtimeInfo ?? {}), owner: tileOwner ?? state.owner }),
            stored
          )

          const focused = bindPendingSessionTile(draft, {
            runtimeId: created.session_id,
            storedSessionId: stored
          })

          if (focused && dir === 'center' && runtimeInfo?.cwd) {
            setCurrentCwdTransient(runtimeInfo.cwd)
            setCurrentCwdExplicit(explicitCwd)
            setWorkspaceCwdOwner(stored)
          }

          if (listed) {
            broadcastSessionsChanged()
          }
        }

        const create = async () => {
          try {
            // Retry a failed create with the same owner, options and idempotency key.
            if (!params) {
              params = await buildNewSessionTileCreate(cwd, capturedRoute, requestedProfile, {
                explicitCwd,
                legacyProfileIntent,
                pendingProject,
                workspaceMode: workspaceScope.workspaceMode
              })
            }
            if (!pendingTileOpen(draft)) {
              return
            }

            if (activating) {
              // The editor can already contain work while the legacy profile
              // connects. A reload must keep its key and never dial on its own.
              remember(params)
              gateway.verifySource()
              if (activating === 'legacy') {
                await ensureGatewayProfile(requestedProfile, { forceLegacyRoute: true })
              } else {
                await ensureGatewayProfile(requestedProfile)
              }
              gateway.activated()
              activating = undefined
            } else if (!capturedRoute) {
              // An ambient retry cannot follow the window to a different host.
              gateway.verify()
              await ensureGatewayProfile(requestedProfile, { forceLegacyRoute: true })
              gateway.verify()
            }

            if (!pendingTileOpen(draft)) {
              return
            }

            remember(params)

            // Same lease chain as createBackendSessionForSend: owner socket held
            // across the create, then the foreground hold carries it until the
            // tile is mounted ($sessionTiles names the owner from then on). Same
            // 'foreground' spawn priority too: "New session" / tab-strip "+" is a
            // direct user click, not background hydration.
            const releaseCreateLease = capturedRoute
              ? await retainGatewayForAgent(capturedRoute.connectionId, capturedRoute.profile, {
                  spawnPriority: 'foreground'
                })
              : () => undefined

            let created: SessionCreateResponse
            let stored: string | undefined

            try {
              if (!pendingTileOpen(draft)) {
                return
              }

              // A legacy backend may require a second dispatch with fewer fields.
              // Check the active owner for every attempt, including that resend.
              const send: typeof requestGateway = (method, payload) => {
                if (!pendingTileOpen(draft)) {
                  throw new Error(copy.sessionUnavailable)
                }

                return gateway.request(method, payload)
              }
              created = await createNewSessionTile(capturedRoute, params, send, pendingProject)

              // Even the close of an abandoned draft must never hit a different gateway.
              gateway.verify()

              stored = created.stored_session_id
              assertFreshDestination(stored, created)

              if (!stored || !pendingTileOpen(draft)) {
                // A discarded draft must never reopen or send a held message.
                const close = requestForSessionProfile(capturedRoute, requestGateway, 'session.close', {
                  session_id: created.session_id
                })

                await close.catch(() => undefined)

                if (pendingTileOpen(draft)) {
                  failPendingSessionTile(draft)
                  notify({ kind: 'error', title: copy.sessionUnavailable, message: copy.createSessionFailed })
                }

                return
              }

              if (capturedRoute) {
                // Same ownership transition as createBackendSessionForSend: the
                // route that minted the session is its exact owner from this
                // moment on, and its socket stays pinned until the tile mounts.
                setSessionOwnerHint(stored, capturedRoute)
                holdSessionOwnerUntilForeground(stored, capturedRoute)
              } else if (legacyOwnerProfile) {
                // The tile below persists this bare owner as the stored-id hint;
                // bridge the create-to-mount gap with the same profile pool.
                holdSessionOwnerUntilForeground(stored, legacyOwnerProfile)
              }
            } finally {
              releaseCreateLease()
            }

            publish(stored, created)
          } catch (error) {
            if (pendingTileOpen(draft)) {
              failPendingSessionTile(draft)
              notifyError(error, copy.createSessionFailed)
            }
          }
        }

        if (!restored) {
          await create()
        }
      } catch (error) {
        notifyError(error, copy.createSessionFailed)
      }
    },
    [activeSessionIdRef, copy, requestGateway, selectedStoredSessionIdRef, updateSessionState]
  )

  // A reload restores the editor only. An explicit Retry or Enter can resume
  // its original create. Never replay a prompt merely because a window opened.
  const recoverTab = useEffectEvent((tab: PendingTabRecovery) => {
    void openNewSessionTile(
      tab.dir,
      {
        anchor: tab.anchor,
        before: tab.before,
        cwd: tab.cwd,
        listed: tab.listed,
        profile: tab.profile,
        route: tab.scope.ownerRoute ?? null,
        workspaceScope: tab.scope
      },
      tab
    )
  })

  useEffect(() => {
    for (const tab of interruptedSessionTabs()) {
      if (!$pendingSessionTiles.get().some(draft => draft.key === tab.key)) {
        recoverTab(tab)
      }
    }
  }, [])

  return openNewSessionTile
}
