/** The primary and remote sources can serve the same profile/session pair.
 *  Use the most specific identity available at each merge boundary. */
export function sessionId(row: unknown): string | null {
  if (!row || typeof row !== 'object' || !('id' in row)) {
    return null
  }

  return typeof row.id === 'string' ? row.id : null
}

export function profileSessionId(row: unknown): string | null {
  const id = sessionId(row)

  if (!id) {
    return null
  }

  const profile =
    row && typeof row === 'object' && 'profile' in row && typeof row.profile === 'string' ? row.profile : ''

  return `${profile}\0${id}`
}

export function sessionConnection(row: unknown): string {
  return row && typeof row === 'object' && 'connection_id' in row && typeof row.connection_id === 'string'
    ? row.connection_id.trim()
    : ''
}

export function connectionProfileSessionId(row: unknown): string | null {
  const base = profileSessionId(row)

  return base ? `${sessionConnection(row)}\0${base}` : null
}
