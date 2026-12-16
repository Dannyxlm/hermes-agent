// @vitest-environment jsdom
import { render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@/app/capabilities', () => {
  const CapabilitiesView = (props: { embedded?: boolean; fixedConnection?: string; fixedProfile?: string }) => (
    <div
      data-embedded={String(Boolean(props.embedded))}
      data-fixed-connection={props.fixedConnection ?? ''}
      data-fixed-profile={props.fixedProfile ?? ''}
      data-testid="mock-capabilities-view"
    >
      Capabilities Ready
    </div>
  )
  CapabilitiesView.supportsFixedConnection = true as const

  return { CapabilitiesView }
})

vi.mock('@/app/capabilities/connectors/connectors-tab', () => ({
  ConnectorsTab: (props: { profile?: unknown }) => (
    <div data-has-profile={String(Boolean(props.profile))} data-testid="mock-connectors-tab">
      Connectors Ready
    </div>
  )
}))

describe('plugin SDK lazy CapabilitiesView & ConnectorsTab contract', () => {
  it('preserves static CapabilitiesView.supportsFixedConnection === true synchronously', async () => {
    const sdk = await import('./index')
    expect(sdk.CapabilitiesView.supportsFixedConnection).toBe(true)
  })

  it('renders lazy CapabilitiesView inside its own Suspense boundary without an outer Suspense', async () => {
    const sdk = await import('./index')
    render(<sdk.CapabilitiesView embedded fixedConnection="homelab" fixedProfile="inbox-bot" />)

    await waitFor(() => {
      expect(screen.getByTestId('mock-capabilities-view')).toBeTruthy()
    })

    const node = screen.getByTestId('mock-capabilities-view')
    expect(node.getAttribute('data-embedded')).toBe('true')
    expect(node.getAttribute('data-fixed-profile')).toBe('inbox-bot')
    expect(node.getAttribute('data-fixed-connection')).toBe('homelab')
  })

  it('renders lazy ConnectorsTab inside its own Suspense boundary without an outer Suspense', async () => {
    const sdk = await import('./index')
    render(<sdk.ConnectorsTab gateway={{} as never} profile={{ profile: 'inbox-bot' } as never} />)

    await waitFor(() => {
      expect(screen.getByTestId('mock-connectors-tab')).toBeTruthy()
    })
  })
})
