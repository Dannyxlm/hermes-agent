/** Pure helpers for Unified Inbox (`All | Chats | Scheduled`): tab filtering,
 *  pending-ask priority sorting, tab counts, and clearability predicates. */
import { isUnsupportedRpcParamError } from '@/lib/gateway-rpc'

export type InboxScopeTab = 'all' | 'chats' | 'scheduled'

export interface InboxAttention {
  kind: 'approval' | 'clarify' | 'input'
  count: number
  revision?: null | string
}

export interface InboxCounts {
  all: number
  chats: number
  scheduled: number
}

export interface InboxItem {
  session_id: string
  job_id: string
  job_name: string
  /** Unix seconds (scheduled delivery time or latest chat activity/reply time). */
  delivered_at: number
  preview: string
  unread: boolean
  running: boolean
  kind?: 'chat' | 'scheduled'
  title?: null | string
  source?: null | string
  project_id?: null | string
  cwd?: null | string
  attention?: InboxAttention | null
}

const ATTENTION_PRIORITY: Record<InboxAttention['kind'], number> = {
  approval: 0,
  clarify: 1,
  input: 2
}

export function isChatInboxItem(item: Pick<InboxItem, 'kind'>): boolean {
  return item.kind === 'chat'
}

export function hasPendingAsk(item: Pick<InboxItem, 'attention'>): boolean {
  return Boolean(item.attention && item.attention.count > 0)
}

export function isInboxItemSettleable(item: Pick<InboxItem, 'attention' | 'running'>): boolean {
  return !item.running && !hasPendingAsk(item)
}

export function isInboxItemClearableRead(item: Pick<InboxItem, 'attention' | 'running' | 'unread'>): boolean {
  return !item.unread && isInboxItemSettleable(item)
}

export function itemMatchesInboxTab(item: Pick<InboxItem, 'kind'>, tab: InboxScopeTab): boolean {
  if (tab === 'all') {
    return true
  }

  return tab === 'chats' ? isChatInboxItem(item) : !isChatInboxItem(item)
}

export function filterInboxItemsByTab(items: readonly InboxItem[], tab: InboxScopeTab): InboxItem[] {
  if (tab === 'all') {
    return [...items]
  }

  return items.filter(item => itemMatchesInboxTab(item, tab))
}

export function deriveInboxCounts(items: readonly InboxItem[]): InboxCounts {
  let chats = 0
  let scheduled = 0

  for (const item of items) {
    if (isChatInboxItem(item)) {
      chats += 1
    } else {
      scheduled += 1
    }
  }

  return { all: chats + scheduled, chats, scheduled }
}

function attentionRank(item: InboxItem): number {
  if (!item.attention) {
    return 99
  }

  return ATTENTION_PRIORITY[item.attention.kind] ?? 99
}

export function sortInboxItems(items: readonly InboxItem[], knownOrder?: ReadonlyMap<string, number>): InboxItem[] {
  return [...items].sort((a, b) => {
    const askA = hasPendingAsk(a) ? 0 : 1
    const askB = hasPendingAsk(b) ? 0 : 1

    if (askA !== askB) {
      return askA - askB
    }

    if (askA === 0) {
      const prioDiff = attentionRank(a) - attentionRank(b)

      if (prioDiff !== 0) {
        return prioDiff
      }
    }

    if (b.delivered_at !== a.delivered_at) {
      return b.delivered_at - a.delivered_at
    }

    const rankA = knownOrder?.get(a.session_id) ?? Number.MAX_SAFE_INTEGER
    const rankB = knownOrder?.get(b.session_id) ?? Number.MAX_SAFE_INTEGER

    if (rankA !== rankB) {
      return rankA - rankB
    }

    return a.session_id.localeCompare(b.session_id)
  })
}

export function mergeInboxItems(
  existing: readonly InboxItem[],
  restored: readonly InboxItem[],
  knownOrder?: ReadonlyMap<string, number>
): InboxItem[] {
  if (restored.length === 0) {
    return [...existing]
  }

  const byId = new Map<string, InboxItem>()

  for (const item of existing) {
    byId.set(item.session_id, item)
  }

  for (const item of restored) {
    byId.set(item.session_id, item)
  }

  return sortInboxItems([...byId.values()], knownOrder)
}

export function isUnsupportedInboxScopeError(error: unknown): boolean {
  return isUnsupportedRpcParamError(error, 'scope')
}
