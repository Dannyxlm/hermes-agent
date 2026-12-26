// @vitest-environment jsdom
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import type { ReactNode } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { I18nProvider } from '@/i18n'
import { syncSttLease } from '@/lib/stt-lease'
import { notifyError } from '@/store/notifications'

import type { MicRecorderOptions, MicRecording } from './use-mic-recorder'
import { useVoiceRecorder } from './use-voice-recorder'

const mic = vi.hoisted(() => ({
  handle: {
    cancel: vi.fn(),
    start: vi.fn<(options?: MicRecorderOptions) => Promise<void>>(),
    stop: vi.fn<() => Promise<MicRecording | null>>()
  },
  recording: { value: false }
}))

vi.mock('./use-mic-recorder', () => ({
  useMicRecorder: () => ({
    handle: mic.handle,
    levelStore: { get: () => 0, listen: () => () => {}, subscribe: () => () => {} },
    recording: mic.recording.value
  })
}))

vi.mock('../scope', () => ({
  useComposerScope: () => ({ connectionId: null, profile: null, target: 'main' })
}))

vi.mock('@/hermes', () => ({
  resolveOwnerNow: () => ({ connectionId: null, profile: 'default' })
}))

vi.mock('@/lib/stt-lease', () => ({
  VOICE_INPUT_LEASE: 'voice',
  syncSttLease: vi.fn().mockResolvedValue(true)
}))

vi.mock('@/lib/voice-client-direct', () => ({ fetchVoiceClientConfigFor: vi.fn().mockResolvedValue(null) }))

vi.mock('@/store/notifications', () => ({
  notify: vi.fn(),
  notifyError: vi.fn()
}))

function wrapper({ children }: { children: ReactNode }) {
  return (
    <I18nProvider configClient={null} initialLocale="en">
      {children}
    </I18nProvider>
  )
}

function mount(handlers: {
  onTranscribeAudio?: (audio: Blob) => Promise<string>
  onTranscript?: (text: string) => void
  onTranscriptAndSend?: (text: string) => void
} = {}) {
  return renderHook(
    () =>
      useVoiceRecorder({
        focusInput: vi.fn(),
        onTranscribeAudio: handlers.onTranscribeAudio ?? vi.fn().mockResolvedValue(''),
        onTranscript: handlers.onTranscript ?? vi.fn(),
        onTranscriptAndSend: handlers.onTranscriptAndSend
      }),
    { wrapper }
  )
}

beforeEach(() => {
  mic.recording.value = false
  mic.handle.cancel.mockReset()
  mic.handle.start.mockReset().mockImplementation(async () => {
    mic.recording.value = true
  })
  mic.handle.stop.mockReset().mockImplementation(async () => {
    mic.recording.value = false

    return null
  })
  vi.mocked(syncSttLease).mockClear()
  vi.mocked(notifyError).mockClear()
})

afterEach(cleanup)

describe('useVoiceRecorder', () => {
  it('a second stop while the recorder settles leaves the take to the first one', async () => {
    const onTranscript = vi.fn()
    const view = mount({ onTranscribeAudio: vi.fn().mockResolvedValue('Finished dictation'), onTranscript })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))

    // The first stop's recording is still pending; a second stop in the same render (or the
    // recording limit next to a manual stop) meets an inactive recorder, which answers null.
    let settle!: (value: { audio: Blob; durationMs: number; heardSpeech: boolean }) => void
    mic.handle.stop
      .mockImplementationOnce(() => new Promise(resolve => (settle = resolve)))
      .mockImplementationOnce(async () => null)

    const { dictate } = view.result.current
    act(() => {
      dictate()
      dictate()
    })
    await act(async () => settle({ audio: new Blob(['x']), durationMs: 500, heardSpeech: true }))

    await waitFor(() => expect(onTranscript).toHaveBeenCalledExactlyOnceWith('Finished dictation'))
    expect(mic.handle.stop).toHaveBeenCalledTimes(1)
  })

  it('never inserts an empty transcript into an existing draft', async () => {
    const onTranscript = vi.fn()
    const view = mount({ onTranscript })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(mic.handle.start).toHaveBeenCalled())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))

    act(() => view.result.current.dictate())
    await waitFor(() => expect(mic.handle.stop).toHaveBeenCalled())

    expect(onTranscript).not.toHaveBeenCalled()
  })

  it('cancel closes the recorder synchronously', async () => {
    const onTranscript = vi.fn()
    const view = mount({ onTranscript })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(mic.handle.start).toHaveBeenCalled())

    act(() => view.result.current.cancel())

    expect(mic.handle.cancel).toHaveBeenCalledTimes(1)
    expect(mic.handle.stop).not.toHaveBeenCalled()
    expect(onTranscript).not.toHaveBeenCalled()
    expect(view.result.current.voiceStatus).toBe('idle')
  })

  it('stop-and-send with no speech sends the existing draft exactly once', async () => {
    const onTranscriptAndSend = vi.fn()
    const onTranscript = vi.fn()
    const view = mount({ onTranscript, onTranscriptAndSend })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(mic.handle.start).toHaveBeenCalled())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))
    onTranscript.mockClear()

    act(() => view.result.current.stopAndSend())
    await waitFor(() => expect(onTranscriptAndSend).toHaveBeenCalledWith(''))
    // Plain stop is the path that must never insert an empty transcript (asserted above); the
    // stop-and-send path sends the draft itself, so no transcript is inserted here either.
    expect(onTranscript).not.toHaveBeenCalledWith(expect.stringMatching(/\S/))
  })

  it('releases failed dictation without leaving a delayed stop', async () => {
    vi.useFakeTimers()
    const onTranscript = vi.fn()
    const onTranscriptAndSend = vi.fn()
    const opening = Promise.withResolvers<void>()
    mic.handle.start.mockImplementationOnce(async () => {
      await opening.promise
      mic.recording.value = true
    })

    try {
      const view = mount({ onTranscript, onTranscriptAndSend })
      act(() => view.result.current.dictate())
      await act(async () => {
        opening.resolve()
        await Promise.resolve()
      })
      expect(view.result.current.voiceStatus).toBe('recording')

      act(() => mic.handle.start.mock.calls[0]?.[0]?.onError?.(new Error('Microphone disconnected')))
      expect(view.result.current.voiceStatus).toBe('idle')

      await act(async () => {
        await vi.advanceTimersByTimeAsync(121_000)
      })

      expect(mic.handle.stop).not.toHaveBeenCalled()
      expect(vi.mocked(syncSttLease).mock.calls.map(call => call[1])).toEqual([true, false])
      expect(vi.mocked(notifyError)).toHaveBeenCalledTimes(1)
      expect(onTranscript).not.toHaveBeenCalled()
      expect(onTranscriptAndSend).not.toHaveBeenCalled()
    } finally {
      vi.useRealTimers()
    }
  })

  it('waits for the take on a repeated Stop and send', async () => {
    const stopping = Promise.withResolvers<MicRecording | null>()
    // A second stop sees an already inactive MediaRecorder and resolves immediately with null.
    mic.handle.stop.mockReturnValueOnce(stopping.promise).mockResolvedValueOnce(null)
    const onTranscriptAndSend = vi.fn()
    const view = mount({
      onTranscribeAudio: vi.fn().mockResolvedValue('My own dictated words.'),
      onTranscriptAndSend
    })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))

    act(() => {
      view.result.current.stopAndSend()
      view.result.current.stopAndSend()
    })
    await act(async () => {
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(onTranscriptAndSend).not.toHaveBeenCalled()
    expect(mic.handle.stop).toHaveBeenCalledTimes(1)

    await act(async () => {
      stopping.resolve({ audio: new Blob(), durationMs: 1000, heardSpeech: true })
      await stopping.promise
    })

    await waitFor(() => expect(onTranscriptAndSend).toHaveBeenCalledTimes(1))
    expect(onTranscriptAndSend).toHaveBeenCalledWith('My own dictated words.')
  })

  it('does not submit the draft when the recorder rejects stop', async () => {
    mic.handle.stop.mockRejectedValueOnce(new Error('Audio unavailable'))
    const onTranscriptAndSend = vi.fn()
    const view = mount({ onTranscriptAndSend })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))

    act(() => view.result.current.stopAndSend())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('idle'))

    expect(mic.handle.cancel).toHaveBeenCalledTimes(1)
    expect(vi.mocked(syncSttLease).mock.calls.map(call => call[1])).toEqual([true, false])
    expect(vi.mocked(notifyError)).toHaveBeenCalledTimes(1)
    expect(onTranscriptAndSend).not.toHaveBeenCalled()
  })

  it('does not submit the draft if the recorder fails during Stop and send and ignores stale errors', async () => {
    const stopping = Promise.withResolvers<MicRecording | null>()
    mic.handle.stop
      .mockReturnValueOnce(stopping.promise)
      .mockResolvedValueOnce({ audio: new Blob(), durationMs: 1000, heardSpeech: true })
    const onTranscriptAndSend = vi.fn()
    const view = mount({
      onTranscribeAudio: vi.fn().mockResolvedValue('My own dictated words.'),
      onTranscriptAndSend
    })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))

    act(() => view.result.current.stopAndSend())
    expect(mic.handle.stop).toHaveBeenCalledTimes(1)

    const fail = mic.handle.start.mock.calls[0]?.[0]?.onError
    expect(fail).toBeTypeOf('function')

    await act(async () => {
      // The recorder reports failure (marking itself inactive), then completes the pending stop with null.
      mic.recording.value = false
      fail!(new Error('Input disconnected'))
      stopping.resolve(null)
      await stopping.promise
    })

    expect(view.result.current.voiceStatus).toBe('idle')
    expect(onTranscriptAndSend).not.toHaveBeenCalled()

    // A stale error from the previous recorder must not abort a fresh take.
    act(() => view.result.current.dictate())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))

    act(() => fail!(new Error('Old recorder')))
    expect(view.result.current.voiceStatus).toBe('recording')

    act(() => view.result.current.stopAndSend())
    await waitFor(() => expect(onTranscriptAndSend).toHaveBeenCalledTimes(1))
    expect(onTranscriptAndSend).toHaveBeenCalledWith('My own dictated words.')
  })

  it('transcribes without auto-sending if MediaRecorder stops unexpectedly before Stop and send', async () => {
    const onTranscript = vi.fn()
    const onTranscriptAndSend = vi.fn()
    const onTranscribeAudio = vi.fn().mockResolvedValue('Captured before disconnect.')
    const view = mount({ onTranscribeAudio, onTranscript, onTranscriptAndSend })

    act(() => view.result.current.dictate())
    await waitFor(() => expect(view.result.current.voiceStatus).toBe('recording'))

    const unexpectedStop = mic.handle.start.mock.calls[0]?.[0]?.onUnexpectedStop
    expect(unexpectedStop).toBeTypeOf('function')

    await act(async () => {
      unexpectedStop!({ audio: new Blob(['speech']), durationMs: 900, heardSpeech: true })
    })

    await waitFor(() => expect(view.result.current.voiceStatus).toBe('idle'))
    expect(onTranscribeAudio).toHaveBeenCalledTimes(1)
    expect(onTranscript).toHaveBeenCalledWith('Captured before disconnect.')
    expect(onTranscriptAndSend).not.toHaveBeenCalled()
  })
})
