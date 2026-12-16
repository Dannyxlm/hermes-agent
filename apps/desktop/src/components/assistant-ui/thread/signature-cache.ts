import { messagePaintWeight } from '@/lib/render-weight'

import { responseMessageRole } from './response-group'
import { renderedRowIds, transcriptIdentitySignature } from './row-keys'

const paintWeightByContent = new WeakMap<object, number>()

function cachedMessagePaintWeight(content: Parameters<typeof messagePaintWeight>[0]): number {
  if (content && typeof content === 'object') {
    const hit = paintWeightByContent.get(content)

    if (hit !== undefined) {
      return hit
    }

    const weight = messagePaintWeight(content)
    paintWeightByContent.set(content, weight)

    return weight
  }

  return messagePaintWeight(content)
}

export interface ThreadSignatureMessageLike {
  readonly content?: Parameters<typeof messagePaintWeight>[0]
  readonly id: string
  readonly role: string
}

function prefixUnchanged(
  messages: readonly ThreadSignatureMessageLike[],
  prev: readonly ThreadSignatureMessageLike[],
  count: number
): boolean {
  for (let i = 0; i < count; i += 1) {
    if (messages[i] !== prev[i]) {
      return false
    }
  }

  return true
}

/**
 * Memoized O(1) selector cache for thread list structural/weight/identity
 * signatures. Returns immediately on unchanged array references (composer
 * typing), avoids string allocations on tail-only streaming updates, and
 * recomputes cleanly on same-length edits or history replacement.
 */
export function createThreadSignatureCache() {
  let prevStructuralMessages: readonly ThreadSignatureMessageLike[] | null = null
  let prevStructuralValue = ''
  let prevWeightMessages: readonly ThreadSignatureMessageLike[] | null = null
  let prevWeightParts: number[] = []
  let prevWeightValue = ''
  let prevIdentityMessages: readonly ThreadSignatureMessageLike[] | null = null
  let prevIdentityTailRowIds = ''
  let prevIdentityValue = ''

  const structural = (messages: readonly ThreadSignatureMessageLike[]): string => {
    if (messages === prevStructuralMessages) {
      return prevStructuralValue
    }

    const len = messages.length
    const prev = prevStructuralMessages

    if (prev && len === prev.length && len > 0 && prefixUnchanged(messages, prev, len - 1)) {
      if (
        messages[len - 1].id === prev[len - 1].id &&
        responseMessageRole(messages[len - 1] as never) === responseMessageRole(prev[len - 1] as never)
      ) {
        prevStructuralMessages = messages

        return prevStructuralValue
      }
    }

    if (prev && len === prev.length + 1 && prev.length > 0 && prefixUnchanged(messages, prev, prev.length)) {
      const last = messages[len - 1]
      const next = `${prevStructuralValue}\n${len - 1}:${last.id}:${responseMessageRole(last as never)}`
      prevStructuralMessages = messages
      prevStructuralValue = next

      return next
    }

    const next = messages
      .map((message, index) => `${index}:${message.id}:${responseMessageRole(message as never)}`)
      .join('\n')
    prevStructuralMessages = messages
    prevStructuralValue = next

    return next
  }

  const weight = (messages: readonly ThreadSignatureMessageLike[]): string => {
    if (messages === prevWeightMessages) {
      return prevWeightValue
    }

    const len = messages.length
    const prev = prevWeightMessages

    if (prev && len === prev.length && len > 0 && prefixUnchanged(messages, prev, len - 1)) {
      const lastWeight = cachedMessagePaintWeight(messages[len - 1].content as never)

      if (lastWeight === prevWeightParts[len - 1]) {
        prevWeightMessages = messages

        return prevWeightValue
      }

      prevWeightParts[len - 1] = lastWeight
      prevWeightMessages = messages
      prevWeightValue = prevWeightParts.join(',')

      return prevWeightValue
    }

    if (prev && len === prev.length + 1 && prev.length > 0 && prefixUnchanged(messages, prev, prev.length)) {
      const lastWeight = cachedMessagePaintWeight(messages[len - 1].content as never)
      prevWeightParts = [...prevWeightParts, lastWeight]
      prevWeightMessages = messages
      prevWeightValue = `${prevWeightValue},${lastWeight}`

      return prevWeightValue
    }

    const parts = messages.map(message => cachedMessagePaintWeight(message.content as never))
    const next = parts.join(',')
    prevWeightMessages = messages
    prevWeightParts = parts
    prevWeightValue = next

    return next
  }

  const identity = (messages: readonly ThreadSignatureMessageLike[]): string => {
    if (messages === prevIdentityMessages) {
      return prevIdentityValue
    }

    const len = messages.length
    const prev = prevIdentityMessages
    const tailRowIds = len > 0 ? renderedRowIds(messages[len - 1] as never).join(',') : ''

    if (prev && len === prev.length && len > 0 && prefixUnchanged(messages, prev, len - 1)) {
      if (messages[len - 1].id === prev[len - 1].id && tailRowIds === prevIdentityTailRowIds) {
        prevIdentityMessages = messages

        return prevIdentityValue
      }
    }

    const next = transcriptIdentitySignature(messages as never)
    prevIdentityMessages = messages
    prevIdentityTailRowIds = tailRowIds
    prevIdentityValue = next

    return next
  }

  return { identity, structural, weight }
}
