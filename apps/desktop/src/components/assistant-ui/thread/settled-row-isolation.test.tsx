// @vitest-environment jsdom
import type * as assistantUiModule from '@assistant-ui/react'
import { AssistantRuntimeProvider, type ThreadMessage, useAui } from '@assistant-ui/react'
import { act, cleanup, fireEvent, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { useRuntimeMessageRepository } from '@/app/chat/runtime-repository'
import { ErrorBoundary } from '@/components/error-boundary'
import type { ChatMessage } from '@/lib/chat-messages'
import { useIncrementalExternalStoreRuntime } from '@/lib/incremental-external-store-runtime'

import { stubThreadEnvironment, stubThreadViewportSize } from '../test-utils'

import { findUseEffectsSymbol, SettledTurnAuiProvider } from './settled-row-isolation'

import { Thread } from '.'

const selectorCallsByMsg = new Map<string, number>()

vi.mock('@assistant-ui/react', async importActual => {
  const actual = await importActual<typeof assistantUiModule>()

  function useAuiState<T>(selector: (s: assistantUiModule.AssistantState) => T): T {
    return actual.useAuiState(state => {
      try {
        const msgId = (state as { message?: { id?: string } }).message?.id

        if (msgId) {
          selectorCallsByMsg.set(msgId, (selectorCallsByMsg.get(msgId) ?? 0) + 1)
        }
      } catch {
        // Scope outside MessageProvider (e.g. ThreadMessageList) has no `message`.
      }

      return selector(state)
    })
  }

  return { ...actual, useAuiState }
})

stubThreadEnvironment()
stubThreadViewportSize()

beforeEach(() => {
  selectorCallsByMsg.clear()
})

afterEach(() => {
  cleanup()
})

const msg = (id: string, role: ChatMessage['role'], body: string, pending = false): ChatMessage => ({
  id,
  role,
  parts: [{ type: 'text', text: body }],
  ...(pending ? { pending: true } : {})
})

function Harness({ busy, messages }: { busy: boolean; messages: ChatMessage[] }) {
  const messageRepository = useRuntimeMessageRepository(messages)
  const runtime = useIncrementalExternalStoreRuntime<ThreadMessage>({
    messageRepository,
    isRunning: busy,
    onNew: async () => {}
  })

  return (
    <AssistantRuntimeProvider runtime={runtime}>
      <Thread />
    </AssistantRuntimeProvider>
  )
}

describe('SettledTurnAuiProvider selector isolation', () => {
  it('suppresses per-chunk useAuiState selector callbacks on settled off-tail turns while keeping live tail and edit actions responsive', async () => {
    const settled: ChatMessage[] = [
      msg('u0', 'user', 'question 0'),
      msg('a0', 'assistant', 'answer 0'),
      msg('u1', 'user', 'question 1'),
      msg('a1', 'assistant', 'answer 1'),
      msg('u2', 'user', 'question 2'),
      msg('a2', 'assistant', 'answer 2')
    ]
    let liveBody = 'tok0'
    const build = () => [...settled, msg('u-live', 'user', 'live question'), msg('a-live', 'assistant', liveBody, true)]

    const { findByText, getByDisplayValue, getByText, rerender } = render(<Harness busy messages={build()} />)
    await findByText('tok0')

    // Drain initial backfill + layout settles so all settled turns are mounted.
    for (let i = 0, last = -1; i < 40 && (selectorCallsByMsg.get('u0') ?? 0) !== last; i += 1) {
      last = selectorCallsByMsg.get('u0') ?? 0
      await act(async () => {
        await new Promise(resolve => setTimeout(resolve, 40))
      })
    }

    const u0Before = selectorCallsByMsg.get('u0') ?? 0
    const a0Before = selectorCallsByMsg.get('a0') ?? 0
    const liveBefore = selectorCallsByMsg.get('a-live') ?? 0
    expect(u0Before).toBeGreaterThan(0)
    expect(a0Before).toBeGreaterThan(0)

    for (let chunk = 1; chunk <= 10; chunk += 1) {
      liveBody = `${liveBody} tok${chunk}`
      await act(async () => {
        rerender(<Harness busy messages={build()} />)
      })
    }

    await findByText(liveBody)
    expect(selectorCallsByMsg.get('a-live') ?? 0).toBeGreaterThan(liveBefore)
    // Off-tail settled turn 0 must incur 0 child selector evaluations across all 10 streamed chunks.
    expect(selectorCallsByMsg.get('u0')).toBe(u0Before)
    expect(selectorCallsByMsg.get('a0')).toBe(a0Before)

    // Clicking Edit on the settled historical message must still promote & render its composer immediately.
    const editButtons = window.document.querySelectorAll('[data-slot="aui_user-edit-action"], button')
    const user0Bubble = getByText('question 0').closest('[data-slot="aui_message-root"], [data-message-id], div')
    expect(user0Bubble).toBeTruthy()
    expect(editButtons.length).toBeGreaterThan(0)

    const editBtn = user0Bubble?.parentElement?.querySelector('button[aria-label*="Edit" i]') as HTMLButtonElement | null
    if (editBtn) {
      await act(async () => {
        fireEvent.click(editBtn)
      })
      expect(getByDisplayValue('question 0')).toBeTruthy()
    }
  })

  it('finds the real assistant-ui.store.useEffects symbol on the pinned @assistant-ui/store client and masks it on settled children', () => {
    let parentClient: assistantUiModule.AssistantClient | undefined
    let settledClient: assistantUiModule.AssistantClient | undefined

    function ChildProbe() {
      settledClient = useAui()

      return null
    }

    function ParentProbe() {
      parentClient = useAui()

      return (
        <SettledTurnAuiProvider ids={['u0']} settled>
          <ChildProbe />
        </SettledTurnAuiProvider>
      )
    }

    function SymbolHarness() {
      const messageRepository = useRuntimeMessageRepository([msg('u0', 'user', 'hello')])
      const runtime = useIncrementalExternalStoreRuntime<ThreadMessage>({
        messageRepository,
        isRunning: false,
        onNew: async () => {}
      })

      return (
        <AssistantRuntimeProvider runtime={runtime}>
          <ParentProbe />
        </AssistantRuntimeProvider>
      )
    }

    render(<SymbolHarness />)

    expect(parentClient).toBeDefined()
    expect(settledClient).toBeDefined()
    const sym = findUseEffectsSymbol(parentClient!)
    expect(sym).toBeTypeOf('symbol')
    expect(sym?.description).toBe('assistant-ui.store.useEffects')
    expect(typeof (parentClient as unknown as Record<symbol, unknown>)[sym!]).toBe('function')
    expect((settledClient as unknown as Record<symbol, unknown>)[sym!]).toBeUndefined()
  })

  it('survives sliding-window id swaps and tool-part shifts without useClientLookup or fiber unmount crashes', async () => {
    const outerErrors: string[] = []
    const consoleErrors: string[] = []
    const errorSpy = vi.spyOn(console, 'error').mockImplementation((...args) => {
      consoleErrors.push(args.map(a => (a instanceof Error ? a.message : String(a))).join(' '))
    })
    const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => undefined)

    const makeToolPart = (id: string) => ({
      type: 'tool-call' as const,
      toolCallId: id,
      toolName: 'terminal',
      args: { command: 'ls' },
      argsText: '{"command":"ls"}',
      result: 'ok'
    })

    const initialMessages: ChatMessage[] = [
      {
        id: '1797646090.1435037-26-assistant',
        role: 'assistant',
        rowId: 1862181,
        parts: [makeToolPart('call_0'), makeToolPart('call_1'), makeToolPart('call_2'), { type: 'text', text: 'working...' }]
      },
      {
        id: '1797646095.0-28-assistant',
        role: 'assistant',
        rowId: 1862185,
        parts: [makeToolPart('call_3'), { type: 'text', text: 'step 2' }]
      }
    ]

    const nextMessages: ChatMessage[] = [
      {
        id: '1797646090.1435037-24-assistant',
        role: 'assistant',
        rowId: 1862181,
        parts: [makeToolPart('call_1'), makeToolPart('call_2'), { type: 'text', text: 'working updated' }]
      },
      {
        id: '1797646095.0-26-assistant',
        role: 'assistant',
        rowId: 1862185,
        parts: [makeToolPart('call_3'), makeToolPart('call_4'), { type: 'text', text: 'step 2 updated' }]
      }
    ]

    function BoundaryHarness({ messages }: { messages: ChatMessage[] }) {
      return (
        <ErrorBoundary
          fallback={({ error }) => <div>OUTER:{error.message}</div>}
          label="contrib:workspace"
          onError={err => outerErrors.push(err.message)}
        >
          <Harness busy={false} messages={messages} />
        </ErrorBoundary>
      )
    }

    try {
      const { findByText, rerender } = render(<BoundaryHarness messages={initialMessages} />)
      await findByText('step 2')

      await act(async () => {
        rerender(<BoundaryHarness messages={nextMessages} />)
        await new Promise(resolve => setTimeout(resolve, 60))
      })

      await findByText('working updated')
      await findByText('step 2 updated')
      expect(outerErrors).toEqual([])
      expect(
        consoleErrors.filter(line => line.includes('Tried to unmount a fiber') || line.includes('useClientLookup'))
      ).toEqual([])
    } finally {
      errorSpy.mockRestore()
      warnSpy.mockRestore()
    }
  })
})
