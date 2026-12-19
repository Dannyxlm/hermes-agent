import { type AssistantClient, AuiProvider, useAui } from '@assistant-ui/react'
import { type ReactNode, useEffect, useLayoutEffect, useMemo, useState } from 'react'

import { threadMessageIndex } from './thread-message-index'

type ThreadMessageLike = {
  readonly id: string
  readonly role: string
  readonly metadata?: { readonly custom?: Record<string, unknown> }
}

type ThreadMessagesLike = readonly ThreadMessageLike[]

const messageMapCache = new WeakMap<ThreadMessagesLike, Map<string, ThreadMessageLike>>()
const latestUserIdCache = new WeakMap<ThreadMessagesLike, string | null>()

/** Shared O(1)-amortized lookup of message object identity by id for one messages array. */
export function threadMessageById<M extends ThreadMessageLike>(messages: readonly M[], id: string): M | undefined {
  let map = messageMapCache.get(messages)

  if (!map) {
    map = new Map()

    for (const message of messages) {
      map.set(message.id, message)
    }

    messageMapCache.set(messages, map)
  }

  return map.get(id) as M | undefined
}

function latestUserMessageId(messages: ThreadMessagesLike): string | null {
  if (latestUserIdCache.has(messages)) {
    return latestUserIdCache.get(messages) ?? null
  }

  let latest: string | null = null

  for (let i = messages.length - 1; i >= 0; i -= 1) {
    if (messages[i]!.role === 'user') {
      latest = messages[i]!.id

      break
    }
  }

  latestUserIdCache.set(messages, latest)

  return latest
}

interface SettledSnapshot {
  firstIndex: number
  hasLastMessage: boolean
  isDisabled: boolean
  isEditing: boolean
  isRunning: boolean
  isTailInGroup: boolean
  latestUser: string | null
  msgRefs: (ThreadMessageLike | undefined)[]
  precedingId: string | undefined
  tailReceiptA: unknown
  tailReceiptB: unknown
}

function sameSnapshotFlags(a: SettledSnapshot, b: SettledSnapshot): boolean {
  return !a.isEditing && !b.isEditing && !a.hasLastMessage && !b.hasLastMessage && !a.isTailInGroup && !b.isTailInGroup
}

function sameSnapshotMeta(a: SettledSnapshot, b: SettledSnapshot, ids: readonly string[]): boolean {
  if (
    a.isRunning !== b.isRunning ||
    a.isDisabled !== b.isDisabled ||
    a.firstIndex !== b.firstIndex ||
    a.precedingId !== b.precedingId ||
    a.tailReceiptA !== b.tailReceiptA ||
    a.tailReceiptB !== b.tailReceiptB
  ) {
    return false
  }

  return (
    a.latestUser === b.latestUser || (!ids.includes(a.latestUser ?? '') && !ids.includes(b.latestUser ?? ''))
  )
}

function sameSnapshotRefs(a: SettledSnapshot, b: SettledSnapshot): boolean {
  if (a.msgRefs.length !== b.msgRefs.length) {
    return false
  }

  for (let i = 0; i < a.msgRefs.length; i += 1) {
    if (a.msgRefs[i] !== b.msgRefs[i]) {
      return false
    }
  }

  return true
}

function sameSnapshot(a: SettledSnapshot, b: SettledSnapshot, ids: readonly string[]): boolean {
  return sameSnapshotFlags(a, b) && sameSnapshotMeta(a, b, ids) && sameSnapshotRefs(a, b)
}

function allIdsPresent(messages: ThreadMessagesLike, currentIds: readonly string[]): boolean {
  for (let i = 0; i < currentIds.length; i += 1) {
    if (threadMessageById(messages, currentIds[i]!) === undefined) {
      return false
    }
  }

  return true
}

export function findUseEffectsSymbol(client: AssistantClient): symbol | undefined {
  return Object.getOwnPropertySymbols(client).find(sym => sym.description === 'assistant-ui.store.useEffects')
}

interface SettledController {
  client: AssistantClient
  handleParentNotify: () => void
  sync: (ids: readonly string[], settled: boolean) => void
}

function createSettledController(
  parentAui: AssistantClient,
  initialIds: readonly string[],
  initialSettled: boolean
): SettledController {
  const localListeners = new Set<() => void>()
  let ids = initialIds
  let settled = initialSettled
  let dirty = false

  const readSnapshot = (currentIds: readonly string[]): SettledSnapshot => {
    const thread = parentAui.thread().getState()
    const messages = thread.messages as ThreadMessagesLike
    const tail = messages.at(-1)
    const tailId = thread.isRunning ? tail?.id : undefined
    const msgRefs = currentIds.map(id => threadMessageById(messages, id))
    const firstIndex = currentIds.length > 0 ? threadMessageIndex(messages, currentIds[0]!) : -1

    let isEditing = false

    for (let i = 0; i < currentIds.length; i += 1) {
      if (msgRefs[i] && parentAui.thread().message({ id: currentIds[i]! }).composer().getState().isEditing) {
        isEditing = true

        break
      }
    }

    return {
      firstIndex,
      hasLastMessage: tail !== undefined && currentIds.includes(tail.id),
      isDisabled: thread.isDisabled,
      isEditing,
      isRunning: thread.isRunning,
      isTailInGroup: tailId !== undefined && currentIds.includes(tailId),
      latestUser: latestUserMessageId(messages),
      msgRefs,
      precedingId: firstIndex > 0 ? messages[firstIndex - 1]?.id : undefined,
      tailReceiptA: tail?.metadata?.custom?.turnRowIds,
      tailReceiptB: tail?.metadata?.custom?.turnUserRowIds
    }
  }

  let snapshot: SettledSnapshot | null = initialSettled ? readSnapshot(initialIds) : null

  const notifyLocal = () => {
    for (const listener of localListeners) {
      listener()
    }
  }

  const client = Object.create(parentAui) as AssistantClient
  const useEffectsSym = findUseEffectsSymbol(parentAui)

  if (useEffectsSym !== undefined) {
    // Do not let AuiProvider's internal <UseTapEffects /> re-run the root client's tap effects per row.
    Object.defineProperty(client, useEffectsSym, {
      configurable: true,
      enumerable: false,
      value: undefined,
      writable: true
    })
  }

  Object.defineProperty(client, 'subscribe', {
    configurable: true,
    enumerable: true,
    value: (listener: () => void) => {
      localListeners.add(listener)

      return () => {
        localListeners.delete(listener)
      }
    },
    writable: true
  })

  return {
    client,
    handleParentNotify: () => {
      if (localListeners.size === 0) {
        return
      }

      const messages = parentAui.thread().getState().messages as ThreadMessagesLike

      // A sliding-window refresh or stream-to-stored swap can replace this row's
      // message ids before TurnRow re-renders with the new `ids`. Notifying
      // descendants now forces mounted MessageByIdProvider / MessagePart children
      // to look up a vanished id (`useClientLookup: Key "..." not found`), tearing
      // down the row mid-render. Hold the notification until `sync()` delivers
      // the updated ids (or React unmounts the row).
      if (!allIdsPresent(messages, ids)) {
        dirty = true
        snapshot = null

        return
      }

      if (!settled) {
        dirty = false
        snapshot = null
        notifyLocal()

        return
      }

      const next = readSnapshot(ids)

      if (snapshot !== null && sameSnapshot(snapshot, next, ids)) {
        dirty = true

        return
      }

      dirty = false
      snapshot = next
      notifyLocal()
    },
    sync: (nextIds: readonly string[], nextSettled: boolean) => {
      const wasSettled = settled
      const idsChanged =
        nextIds.length !== ids.length || nextIds.some((id, index) => id !== ids[index])

      ids = nextIds
      settled = nextSettled

      const messages = parentAui.thread().getState().messages as ThreadMessagesLike

      if (!nextSettled) {
        snapshot = null

        if ((wasSettled || idsChanged) && dirty && allIdsPresent(messages, nextIds)) {
          dirty = false
          notifyLocal()
        }

        return
      }

      if (!wasSettled || idsChanged) {
        if (!allIdsPresent(messages, nextIds)) {
          snapshot = null
          dirty = true

          return
        }

        const next = readSnapshot(nextIds)

        if (dirty && (!snapshot || !sameSnapshot(snapshot, next, nextIds))) {
          dirty = false
          snapshot = next
          notifyLocal()

          return
        }

        dirty = false
        snapshot = next
      }
    }
  }
}

/**
 * Isolates settled off-tail transcript groups from per-chunk `useAuiState`
 * fan-out during tail streaming and main-composer typing, while preserving one
 * canonical runtime and waking immediately for edits, branches, receipts, or
 * turns entering the live tail.
 */
export function SettledTurnAuiProvider({
  children,
  ids,
  settled
}: {
  children: ReactNode
  ids: readonly string[]
  settled: boolean
}) {
  const parentAui = useAui()
  const [state, setState] = useState(() => ({
    controller: createSettledController(parentAui, ids, settled),
    parentAui
  }))

  if (state.parentAui !== parentAui) {
    setState({
      controller: createSettledController(parentAui, ids, settled),
      parentAui
    })
  }

  const controller = useMemo(() => state.controller, [state])

  useLayoutEffect(() => {
    controller.sync(ids, settled)
  }, [controller, ids, settled])

  useEffect(() => parentAui.subscribe(controller.handleParentNotify), [controller, parentAui])

  return <AuiProvider value={controller.client}>{children}</AuiProvider>
}
