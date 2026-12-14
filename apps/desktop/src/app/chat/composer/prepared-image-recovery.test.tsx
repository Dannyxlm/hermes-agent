import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, expect, test, vi } from 'vitest'

import { preparedSubmissionKey, writePreparedSubmission } from '@/app/session/hooks/use-prompt-actions/prepared-submissions'
import { captureSubmissionDestination } from '@/app/session/hooks/use-prompt-actions/submission-destination'
import * as sessionStates from '@/store/session-states'

import { PreparedImageRecovery } from './prepared-image-recovery'

afterEach(() => { vi.restoreAllMocks(); localStorage.clear() })

test('two profiles behind one dial alias recover only their own images, including a switch just before click', async () => {
  const request = vi.fn()
  const restore = vi.fn()
  const a = { connectionId: 'host', profile: 'front', targetProfile: 'writer' }
  const b = { ...a, targetProfile: 'artist' }
  const owner = vi.spyOn(sessionStates, 'knownOwnerForSession').mockReturnValue(a)
  const renderRecovery = () => <PreparedImageRecovery occupied={false} onRestore={restore} request={request} sessionKey="same" />

  for (const route of [a, b]) {
    const label = route.targetProfile
    const attachments = [{ id: label, label, kind: 'image' as const }]
    const key = preparedSubmissionKey('same', captureSubmissionDestination('same', request, { owner: route }), label, attachments)
    await writePreparedSubmission(key, { id: label, attachments, owner: route, text: label, params: {} })
  }

  const view = render(renderRecovery())
  expect(await screen.findByText('writer')).toBeTruthy()
  expect(screen.queryByText('artist')).toBeNull()
  owner.mockReturnValue(b)
  fireEvent.click(screen.getByRole('button'))
  expect(restore).not.toHaveBeenCalled()
  view.rerender(renderRecovery())
  expect(screen.queryByText('writer')).toBeNull()
  expect(await screen.findByText('artist')).toBeTruthy()
  fireEvent.click(screen.getByRole('button'))
  expect(restore).toHaveBeenCalledExactlyOnceWith('artist', [expect.objectContaining({ id: 'artist' })], 'artist')
})

test('reopened composer offers exact image occurrence only for its original destination', async () => {
  const request = vi.fn()
  const destination = captureSubmissionDestination('original', request)
  const attachments = [{ id: 'image', occurrenceId: 'occurrence', kind: 'image' as const, label: 'image.png', path: '/cache/images/exact.png', mime: 'image/png' }]
  const key = preparedSubmissionKey('original', destination, '  retained image  ', attachments)
  await writePreparedSubmission(key, { id: 'submission', owner: destination.owner, text: 'expanded wire', attachments, params: { session_id: 'original' } })
  const restore = vi.fn()
  const view = render(<PreparedImageRecovery occupied={false} onRestore={restore} request={request} sessionKey="elsewhere" />)
  await waitFor(() => expect(request).not.toHaveBeenCalled())
  expect(screen.queryByRole('button')).toBeNull()
  view.rerender(<PreparedImageRecovery occupied={false} onRestore={restore} request={request} sessionKey="original" />)
  fireEvent.click(await screen.findByRole('button', { name: 'Restore image draft' }))
  expect(restore).toHaveBeenCalledWith('  retained image  ', attachments, 'submission')
  expect(request).not.toHaveBeenCalled()
})

test('recovery never overwrites a newer draft or offers an ambiguous legacy send', async () => {
  const request = vi.fn()
  const destination = captureSubmissionDestination('original', request)
  const attachments = [{ id: 'image', kind: 'image' as const, label: 'image.png' }]

  for (const legacyAttempted of [false, true]) {
    await writePreparedSubmission(preparedSubmissionKey('original', destination, String(legacyAttempted), attachments), {
      id: String(legacyAttempted), owner: destination.owner, text: String(legacyAttempted), attachments, params: {}, legacyAttempted
    })
  }

  const restore = vi.fn()
  render(<PreparedImageRecovery occupied onRestore={restore} request={request} sessionKey="original" />)
  const button = await screen.findByRole('button', { name: 'Restore image draft' })
  expect(screen.getAllByRole('button')).toHaveLength(1)
  expect((button as HTMLButtonElement).disabled).toBe(true)
  fireEvent.click(button)
  expect(restore).not.toHaveBeenCalled()
})
