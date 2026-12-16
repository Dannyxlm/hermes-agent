import { act, cleanup, render } from '@testing-library/react'
import { MemoryRouter } from 'react-router'
import { afterEach, expect, it, vi } from 'vitest'

import { $changeEventsAvailable, notifyPetChanged } from '@/store/live-sync'
import { $gatewayState } from '@/store/session'

import { FloatingPet } from './floating-pet'

const requestGateway = vi.hoisted(() => vi.fn(async () => ({ enabled: false })))
vi.mock('@/app/gateway/hooks/use-gateway-request', () => ({ useGatewayRequest: () => ({ requestGateway }) }))
vi.mock('@/themes/context', () => ({ useTheme: () => ({ resolvedMode: 'light' }) }))

afterEach(() => {
  cleanup()
  $gatewayState.set('idle')
  $changeEventsAvailable.set(false)
  vi.useRealTimers()
})

it('recovers from silent startup, stops retrying and wakes on a pet event', async () => {
  vi.useFakeTimers()
  $gatewayState.set('open')
  $changeEventsAvailable.set(true)
  render(<MemoryRouter><FloatingPet /></MemoryRouter>)
  await act(async () => { await vi.advanceTimersByTimeAsync(31_000) })
  const startup = requestGateway.mock.calls.length
  expect(startup).toBeGreaterThan(1)
  await act(async () => { await vi.advanceTimersByTimeAsync(300_000) })
  expect(requestGateway).toHaveBeenCalledTimes(startup)
  await act(async () => { notifyPetChanged() })
  expect(requestGateway).toHaveBeenCalledTimes(startup + 1)
})
