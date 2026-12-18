import { JsonRpcGatewayError } from '@hermes/shared'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  isUnsupportedSettledParamError,
  requestWithSettledCompatibility,
  resetProjectSettledCompatForTests
} from './project-settled-compat'

describe('project-settled-compat', () => {
  beforeEach(() => {
    resetProjectSettledCompatForTests()
  })

  it('detects legacy Pydantic 4000 and 4001 invalid_params rejections for settled', () => {
    expect(
      isUnsupportedSettledParamError(
        new JsonRpcGatewayError(
          'invalid params for projects.tree: settled: Extra inputs are not permitted — the client and the Hermes backend are out of sync',
          { code: 4000 }
        )
      )
    ).toBe(true)

    expect(
      isUnsupportedSettledParamError(
        new JsonRpcGatewayError('invalid params', {
          code: 4001,
          data: { fields: ['settled'], reason: 'invalid_params' }
        })
      )
    ).toBe(true)

    // Unrelated 4000 / other errors must never trigger silent param stripping.
    expect(
      isUnsupportedSettledParamError(
        new JsonRpcGatewayError('invalid params for projects.tree: profile: Extra inputs are not permitted', {
          code: 4000
        })
      )
    ).toBe(false)
    expect(isUnsupportedSettledParamError(new Error('network timeout'))).toBe(false)
  })

  it('retries once without settled and latches the gateway so subsequent calls omit settled immediately', async () => {
    const legacyGateway = { id: 'gw-old' }
    const send = vi
      .fn()
      .mockRejectedValueOnce(
        new JsonRpcGatewayError('invalid params for projects.tree: settled: Extra inputs are not permitted', {
          code: 4000
        })
      )
      .mockResolvedValueOnce({ projects: [{ id: 'p1' }] })
      .mockResolvedValueOnce({ project: { id: 'p1' } })

    const tree = await requestWithSettledCompatibility(
      { per_project_limit: 25, profile: 'default', settled: 'exclude' },
      send,
      { gateway: legacyGateway }
    )

    expect(tree).toEqual({ projects: [{ id: 'p1' }] })
    expect(send).toHaveBeenNthCalledWith(1, { per_project_limit: 25, profile: 'default', settled: 'exclude' })
    expect(send).toHaveBeenNthCalledWith(2, { per_project_limit: 25, profile: 'default' })

    // Second call on the same latched gateway omits `settled` on the very first attempt.
    const page = await requestWithSettledCompatibility(
      { limit: 25, profile: 'default', project_id: 'p1', settled: 'exclude' },
      send,
      { gateway: legacyGateway }
    )

    expect(page).toEqual({ project: { id: 'p1' } })
    expect(send).toHaveBeenNthCalledWith(3, { limit: 25, profile: 'default', project_id: 'p1' })
  })

  it('re-probes settled when portal sync epoch advances (reconnect / backend upgrade)', async () => {
    const send = vi
      .fn()
      .mockRejectedValueOnce(
        new JsonRpcGatewayError('invalid params for projects.tree: settled: Extra inputs are not permitted', {
          code: 4000
        })
      )
      .mockResolvedValueOnce({ projects: [] })
      .mockResolvedValueOnce({ projects: [] })
      .mockResolvedValueOnce({ projects: [] })

    await requestWithSettledCompatibility(
      { profile: 'default', settled: 'exclude' },
      send,
      { epochToken: '1:0', ownerKey: 'remote-a::default' }
    )
    // Same epoch skips settled.
    await requestWithSettledCompatibility(
      { profile: 'default', settled: 'exclude' },
      send,
      { epochToken: '1:0', ownerKey: 'remote-a::default' }
    )
    expect(send).toHaveBeenNthCalledWith(3, { profile: 'default' })

    // New epoch re-includes settled so an upgraded remote server is picked up automatically.
    await requestWithSettledCompatibility(
      { profile: 'default', settled: 'exclude' },
      send,
      { epochToken: '2:0', ownerKey: 'remote-a::default' }
    )
    expect(send).toHaveBeenNthCalledWith(4, { profile: 'default', settled: 'exclude' })
  })
})
