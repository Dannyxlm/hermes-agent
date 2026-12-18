import { useCallback, useEffect, useState } from 'react'

import { getHermesConfigRecord, peekConfigReadOrigin, retainConfigReadOrigin, saveHermesConfig } from '@/hermes'
import { notifyError } from '@/store/notifications'
import type { HermesConfigRecord } from '@/types/hermes'

const DEFAULT_AUTO_ARCHIVE_DAYS = 3

/** The periods the redesign's select offers; a configured value outside them is offered as well. */
export const AUTO_ARCHIVE_PERIODS = [1, 3, 7, 14, 30, 90] as const

export const AUTO_SETTLE_PERIODS = [1, 3, 7, 14, 30, 90] as const
export const AUTO_ARCHIVE_SETTLED_PERIODS = [7, 14, 30, 60, 90] as const
export const DEFAULT_AUTO_SETTLE_DAYS = 14
export const DEFAULT_AUTO_ARCHIVE_SETTLED_DAYS = 30

export function parsePositiveDays(value: unknown): number | null {
  if (typeof value === 'boolean' || value === null || value === undefined || value === '') {
    return null
  }

  const parsed = Number(value)

  return Number.isFinite(parsed) && parsed > 0 ? Math.round(parsed) : null
}

export interface AutoArchiveConfig {
  enabled: boolean
  days: number
  setDays: (days: number) => void
  /** Optimistically applies and saves both keys; a failed save surfaces `failedMessage`. */
  save: (enabled: boolean, days: number) => void
}

export interface AutoSettleConfig {
  settleAfterDays: number | null
  archiveSettledAfterDays: number | null
  setSettleAfterDays: (days: number | null) => void
  setArchiveSettledAfterDays: (days: number | null) => void
  saveSettleAfterDays: (days: number | null) => void
  saveArchiveSettledAfterDays: (days: number | null) => void
}

// Opt-in retention: soft-hide chats untouched for N days. The policy itself
// (last-activity sweep, pin exemption) lives in the backend
// (sessions.auto_archive in config.yaml + session_retention.run_auto_archive); this
// only edits the config keys, so CLI / gateway / Desktop all honour one
// setting. Pins are exempt on the backend, so pinned chats survive regardless.
// Null until the config is read: the control stays unmounted if it cannot be.
export function useAutoArchiveConfig(failedMessage: string): AutoArchiveConfig | null {
  const [config, setConfig] = useState<HermesConfigRecord | null>(null)
  const [enabled, setEnabled] = useState(false)
  const [days, setDays] = useState(DEFAULT_AUTO_ARCHIVE_DAYS)

  useEffect(() => {
    // Config REST is only reachable through the Electron bridge; skip in
    // non-Electron contexts (tests/storybook) rather than throwing.
    if (!window.hermesDesktop) {
      return
    }

    let alive = true

    void getHermesConfigRecord()
      .then(record => {
        if (!alive) {
          return
        }

        const sessions = (record.sessions ?? {}) as Record<string, unknown>
        const parsedDays = Number(sessions.auto_archive_days)
        setConfig(record)
        setEnabled(Boolean(sessions.auto_archive))
        setDays(Number.isFinite(parsedDays) && parsedDays > 0 ? Math.round(parsedDays) : DEFAULT_AUTO_ARCHIVE_DAYS)
      })
      .catch(() => {
        // Leave the control unmounted if config can't be read.
      })

    return () => {
      alive = false
    }
  }, [])

  const save = useCallback(
    (autoArchive: boolean, archiveDays: number) => {
      if (!config) {
        return
      }

      setEnabled(autoArchive)
      setDays(archiveDays)

      const sessions = {
        ...((config.sessions ?? {}) as Record<string, unknown>),
        auto_archive: autoArchive,
        auto_archive_days: archiveDays
      }

      // Read the route at save time from the record itself, and carry it onto
      // the replacement snapshot so the next save still targets the gateway
      // that served the original GET.
      const writeScope = peekConfigReadOrigin(config)

      setConfig(retainConfigReadOrigin({ ...config, sessions }, config))

      // Sparse patch: PUT /api/config deep-merges, and echoing the cached
      // snapshot would overwrite keys other surfaces changed since it loaded.
      saveHermesConfig({ sessions: { auto_archive: autoArchive, auto_archive_days: archiveDays } }, writeScope).catch(
        err => notifyError(err, failedMessage)
      )
    },
    [config, failedMessage]
  )

  return config ? { enabled, days, setDays, save } : null
}

/** Opt-in auto-settle & settled-to-archived aging config (both off/null by default). */
export function useAutoSettleConfig(failedMessage: string): AutoSettleConfig | null {
  const [config, setConfig] = useState<HermesConfigRecord | null>(null)
  const [settleAfterDays, setSettleAfterDays] = useState<number | null>(null)
  const [archiveSettledAfterDays, setArchiveSettledAfterDays] = useState<number | null>(null)

  useEffect(() => {
    if (!window.hermesDesktop) {
      return
    }

    let alive = true

    void getHermesConfigRecord()
      .then(record => {
        if (!alive) {
          return
        }

        const sessions = (record.sessions ?? {}) as Record<string, unknown>
        setConfig(record)
        setSettleAfterDays(parsePositiveDays(sessions.auto_settle_after_days))
        setArchiveSettledAfterDays(parsePositiveDays(sessions.auto_archive_settled_after_days))
      })
      .catch(() => {
        // Leave the controls unmounted if config can't be read.
      })

    return () => {
      alive = false
    }
  }, [])

  const saveField = useCallback(
    (key: 'auto_settle_after_days' | 'auto_archive_settled_after_days', value: number | null) => {
      if (!config) {
        return
      }

      const normalized = parsePositiveDays(value)

      if (key === 'auto_settle_after_days') {
        setSettleAfterDays(normalized)
      } else {
        setArchiveSettledAfterDays(normalized)
      }

      const sessions = {
        ...((config.sessions ?? {}) as Record<string, unknown>),
        [key]: normalized
      }
      const writeScope = peekConfigReadOrigin(config)

      setConfig(retainConfigReadOrigin({ ...config, sessions }, config))

      saveHermesConfig({ sessions: { [key]: normalized } }, writeScope).catch(err => notifyError(err, failedMessage))
    },
    [config, failedMessage]
  )

  const saveSettleAfterDays = useCallback(
    (days: number | null) => saveField('auto_settle_after_days', days),
    [saveField]
  )
  const saveArchiveSettledAfterDays = useCallback(
    (days: number | null) => saveField('auto_archive_settled_after_days', days),
    [saveField]
  )

  return config
    ? {
        settleAfterDays,
        archiveSettledAfterDays,
        setSettleAfterDays,
        setArchiveSettledAfterDays,
        saveSettleAfterDays,
        saveArchiveSettledAfterDays
      }
    : null
}
