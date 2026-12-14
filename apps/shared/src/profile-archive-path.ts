/** The CLI-derived /export route trims the path, removes .tar.gz then .tgz,
 *  and appends .tar.gz. Never let it replace a file the dialog did not confirm. */
export function isExactProfileExportPath(path: string): boolean {
  return path.trim() === path && path.endsWith('.tar.gz') && !path.endsWith('.tgz.tar.gz')
}

export function isProfileArchiveResponse(status: number, type: string | null): boolean {
  return status === 200 && /^application\/(?:x-)?gzip(?:\s*;|$)/i.test(type?.trim() ?? '')
}

// Older gateways may stream without a length. A declared length must be one exact byte count.
export function completeProfileArchive(bytes: number, length: string | null): boolean {
  return bytes > 0 && (length === null || (/^\d+$/.test(length) && Number(length) === bytes))
}
