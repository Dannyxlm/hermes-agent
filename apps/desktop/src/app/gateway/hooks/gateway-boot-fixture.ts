import { act } from '@testing-library/react'
import { vi } from 'vitest'

import { useGatewayBoot } from './use-gateway-boot'

export let connectionApplied: null | (() => void) = null
export let powerResume: null | (() => void) = null
export let backendExit: null | ((payload?: unknown) => void) = null

export function resetDesktopListeners() {
  connectionApplied = null
  powerResume = null
  backendExit = null
}

// Drain pending awaits and the fake socket's queued open or error.
export async function flushAsync() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(0)
  })
}

// Cover the full jitter cap so a scheduled reconnect gets a turn.
export async function advanceBackoff() {
  await act(async () => {
    await vi.advanceTimersByTimeAsync(15_000)
  })
}

export const primaryConn = {
  authMode: 'token' as 'oauth' | 'token',
  baseUrl: 'https://vps.example.com',
  connectionId: 'primary-vps',
  profile: 'default',
  token: 't',
  wsUrl: 'wss://vps.example.com/api/ws?token=t'
}

export const remotePrimaryConn = { ...primaryConn, mode: 'remote' as const }

// A local multiplex host without a registry id. Event ownership comes from the profile stamp.
export const sharedPrimaryConn = {
  ...primaryConn,
  baseUrl: 'http://127.0.0.1:8899',
  connectionId: '',
  profile: 'beta',
  sharedPrimary: true,
  wsUrl: 'ws://127.0.0.1:8899/api/ws?token=t'
}

export const coderConn = {
  authMode: 'token' as const,
  baseUrl: 'https://coder.example.com',
  connectionId: 'coder-remote',
  profile: 'coder',
  token: 'c',
  wsUrl: 'wss://coder.example.com/api/ws?token=c'
}

export function fakeDesktop() {
  let bootProgressHandler: ((payload: Record<string, unknown>) => void) | null = null

  return {
    api: vi.fn(async ({ path }: { path: string }): Promise<unknown> => {
      if (path === '/api/profiles/active') {
        return { active: 'default', current: 'default' }
      }
      if (path === '/api/profiles') {
        return { profiles: [{ is_default: true, name: 'default' }] }
      }

      throw new Error(`Unexpected gateway boot request: ${path}`)
    }),
    getConnection: vi.fn(async (profile?: null | string) => {
      const key = (profile ?? '').trim()

      return !key || key === 'default' ? primaryConn : coderConn
    }),
    getGatewayWsUrl: vi.fn(async (conn?: { wsUrl?: string }) => conn?.wsUrl ?? primaryConn.wsUrl),
    getBootProgress: vi.fn(async () => ({
      error: null as null | string,
      fakeMode: false,
      message: '',
      phase: 'init',
      progress: 0,
      retryable: false as boolean,
      running: true as boolean,
      timestamp: Date.now()
    })),
    onBootProgress: vi.fn(callback => {
      bootProgressHandler = callback

      return () => {
        bootProgressHandler = null
      }
    }),
    // Test helper: fire a post-boot progress event through the real subscription.
    emitBootProgress(payload: Record<string, unknown>) {
      bootProgressHandler?.(payload)
    },
    onBackendExit: vi.fn(callback => {
      backendExit = callback

      return () => {
        backendExit = null
      }
    }),
    onConnectionApplied: vi.fn(callback => {
      connectionApplied = callback

      return () => {
        connectionApplied = null
      }
    }),
    onPowerResume: vi.fn(callback => {
      powerResume = callback

      return () => {
        powerResume = null
      }
    }),
    revalidateConnection: vi.fn(async () => ({ ok: true, rebuilt: false })),
    onWindowStateChanged: vi.fn(() => () => undefined),
    profile: { get: vi.fn(async () => ({ profile: 'default' })) }
  }
}

export function Harness({
  beforeConnectionSwitch = () => undefined,
  refreshHermesConfig = async () => undefined,
  refreshSessions
}: {
  beforeConnectionSwitch?: () => void
  refreshHermesConfig?: (force?: boolean, shouldPublish?: () => boolean) => Promise<void>
  refreshSessions?: (shouldPublish?: () => boolean) => Promise<void>
} = {}) {
  useGatewayBoot({
    beforeConnectionSwitch,
    handleGatewayEvent: () => undefined,
    handleServerRequest: () => false,
    onConnectionReady: () => undefined,
    onGatewayReady: () => undefined,
    refreshHermesConfig,
    refreshSessions: refreshSessions ?? (async () => undefined)
  })

  return null
}
