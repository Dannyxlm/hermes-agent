import type { SessionInfo, SessionMessagesResponse } from '@/hermes'
import { type ChatMessage, toChatMessages } from '@/lib/chat-messages'
import { $messages, sessionMatchesStoredId, setMessages } from '@/store/session'
import type { SessionProfileRoute } from '@/store/session-request-router'
import { loadTranscriptTail, sameTranscriptScope, type TranscriptTailScope } from '@/store/transcript-tail-cache'

import { type captureDisplayHydration, visibleTranscriptRow } from './display-hydration'
import {
  type HoistedPrefetchGate,
  type HoistedTranscriptPrefetch,
  startHoistedTranscriptPrefetch
} from './resume-prefetch'

export function transcriptRestScope(
  owner: SessionProfileRoute | undefined,
  stored: SessionInfo | undefined,
  ambientConnectionId: string
): TranscriptTailScope | undefined {
  const connectionId = owner ? owner.connectionId : stored?.connection_id || ambientConnectionId
  const profile = owner?.targetProfile || owner?.profile || stored?.profile

  return connectionId ? { connectionId, profile: profile || 'default' } : profile || undefined
}

function previewTarget(id: string, stored: SessionInfo | undefined, scope: TranscriptTailScope | undefined) {
  if (
    !stored ||
    !sessionMatchesStoredId(stored, id) ||
    !visibleTranscriptRow(stored) ||
    !scope ||
    typeof scope === 'string' ||
    !scope.connectionId ||
    !scope.profile ||
    stored.connection_id !== scope.connectionId
  ) {
    return null
  }

  return { stored, profile: scope.profile }
}

/** Display-only cache paint: never becomes runtime or persisted-display authority. */
export function provisionalTranscriptPaint(storedSessionId: string, isCurrent: () => boolean) {
  let messages: ChatMessage[] | null = null
  let scopeKey: string | undefined
  let preview: { page: SessionMessagesResponse; rows: ChatMessage[] } | undefined
  let currentScope: TranscriptTailScope | undefined

  return {
    get messages() {
      return messages
    },
    rowsFor(page: SessionMessagesResponse) {
      return preview?.page === page ? preview.rows : toChatMessages(page.messages)
    },
    // Observe the cold read only for the duration of the dial. The RPC, durable write
    // and replay/lineage reconciliation still belong to the post-dial path.
    async whileDialing(
      gateway: Promise<void>,
      {
        capture,
        gate,
        hoisted,
        scope,
        stored
      }: {
        capture: (row: SessionInfo) => ReturnType<typeof captureDisplayHydration>
        gate: HoistedPrefetchGate
        hoisted: HoistedTranscriptPrefetch | null
        scope: TranscriptTailScope | undefined
        stored: SessionInfo | undefined
      }
    ) {
      const target = previewTarget(storedSessionId, stored, scope)
      if (!target || !isCurrent()) {
        await gateway

        return hoisted
      }

      // A pasted id may acquire its first exact scope from the by-id response.
      const read =
        hoisted && sameTranscriptScope(hoisted.scope, scope)
          ? hoisted
          : startHoistedTranscriptPrefetch(storedSessionId, scope, gate)

      if (!read) {
        await gateway

        return null
      }

      const display = capture(target.stored)
      const initial = $messages.get()
      const canPaint = () =>
        isCurrent() && $messages.get() === initial && (!initial.length || initial === messages) && display.owns()
      let retained = false

      try {
        const page = await Promise.race([gateway.then(() => null), read.promise])

        if (
          page?.messages?.length &&
          page.session_id === target.stored.id &&
          page.profile === target.profile &&
          canPaint()
        ) {
          let rows: ChatMessage[]

          try {
            rows = toChatMessages(page.messages)
          } catch {
            // A malformed early reply must not strand the dial or bypass the ordinary retry.
            await gateway

            return null
          }

          if (rows.length) {
            preview = { page, rows }
            messages = rows
            setMessages(rows)
          }
        }

        await gateway
        retained = display.owns()

        return retained ? read : null
      } finally {
        display.release()
        if (!retained && preview && $messages.get() === preview.rows && isCurrent()) {
          messages = null
          preview = undefined
          setMessages([])
        }
      }
    },
    paint(scope: TranscriptTailScope | undefined) {
      if (!isCurrent()) {
        return
      }

      const nextKey = JSON.stringify(scope)

      if (messages !== null && nextKey !== scopeKey) {
        if ($messages.get() === messages) {
          setMessages([])
        }

        messages = null
      }

      scopeKey = nextKey
      currentScope = scope

      // An unknown owner is not permission to read a legacy unscoped entry.
      if (!scope || messages !== null || $messages.get().length > 0) {
        return
      }

      messages = loadTranscriptTail(storedSessionId, scope)

      if (messages) {
        setMessages(messages)
      }
    },
    /** The click-time REST read, painted the same display-only way when nothing is on screen yet.
     *  A read from an owner the resume has since moved off (a later `paint` with another scope) is dropped. */
    paintRead(scope: TranscriptTailScope | undefined, read: ChatMessage[]) {
      if (!isCurrent() || !scope || !read.length || messages !== null || $messages.get().length > 0) {
        return
      }

      if (scopeKey !== undefined && !sameTranscriptScope(currentScope, scope)) {
        return
      }

      scopeKey = JSON.stringify(scope)
      currentScope = scope
      messages = read
      setMessages(read)
    }
  }
}

/**
 * Cache-paint `scope`, then paint the click-time read the moment it lands until
 * the returned close runs. A first open of an agent's chat holds that read while
 * the gateway swaps to the agent (route probe + descriptor IPC); after the swap
 * the cold path takes the read over. No scope (an unknown owner) paints nothing.
 */
export function paintEarlyRead(
  provisional: ReturnType<typeof provisionalTranscriptPaint>,
  scope: TranscriptTailScope | undefined,
  hoisted: HoistedTranscriptPrefetch | null,
  listedSessionId: string | undefined
): () => void {
  if (!scope) {
    return () => {}
  }

  let open = true
  provisional.paint(scope)
  void hoisted?.promise.then(page => {
    if (page && open && (!page.session_id || page.session_id === listedSessionId)) {
      // Paint under the scope the read came from, so the painter can reject a superseded owner.
      provisional.paintRead(hoisted.scope, toChatMessages(page.messages))
    }
  })

  return () => {
    open = false
  }
}
