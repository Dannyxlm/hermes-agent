import { isRecord } from './i18n'

type ConfigRecord = Record<string, unknown>

/** PUT /api/config merges over the current file. Send only edited branches so an old form
 * cannot replace a newer setting or an expanded template. Arrays are replaced as a unit.
 * Only an explicit unset removes a field. */
export function diffConfig(base: ConfigRecord, next: ConfigRecord): ConfigRecord {
  const changes: [string, unknown][] = []

  for (const key of Object.keys(next)) {
    const baseValue = base[key]
    const nextValue = next[key]

    if (isRecord(baseValue) && isRecord(nextValue)) {
      const nested = diffConfig(baseValue, nextValue)

      if (Object.keys(nested).length > 0) {
        changes.push([key, nested])
      }
    } else if (JSON.stringify(baseValue) !== JSON.stringify(nextValue)) {
      changes.push([key, nextValue])
    }
  }

  return Object.fromEntries(changes)
}
