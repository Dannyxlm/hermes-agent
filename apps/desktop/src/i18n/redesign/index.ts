/**
 * The redesigned shell's wording layer. Classic renders the base catalog exactly as `main` ships
 * it; the redesign renders the base catalog with this overlay merged on top (Sessions → Chats,
 * Artifacts → Library, Profiles → Agents, Cron → Routines, Gateways → Machines). New redesign
 * wording goes in `./<locale>.ts`, never in the base catalog.
 *
 * A locale inherits the English overlay wherever its base still shows the English string (a sparse
 * locale like `ar`, or a pack-only language falling back to English), so an untranslated key reads
 * the redesign's English rather than classic's. Keys the locale translates take only its own
 * overlay.
 */

import { isRecord, mergeTranslations } from '@hermes/shared/i18n'

import { isBundledLocale, isBundledLocaleLoaded, TRANSLATIONS } from '../catalog'
import type { BundledLocale, Locale, Translations } from '../types'

import { enRedesign } from './en'
import type { RedesignOverlay } from './types'

export type { RedesignOverlay } from './types'

const PRELOAD_REDESIGN_SYMBOL = Symbol.for('vitest.hermesI18nRedesign')

const preloadedOverlays =
  ((globalThis as Record<symbol, Partial<Record<BundledLocale, RedesignOverlay>> | undefined>)[
    PRELOAD_REDESIGN_SYMBOL
  ]) ?? {}

export const REDESIGN_OVERLAYS: Partial<Record<BundledLocale, RedesignOverlay>> & { en: RedesignOverlay } = {
  en: enRedesign,
  ...preloadedOverlays
}

const REDESIGN_LOADERS: Record<Exclude<BundledLocale, 'en'>, () => Promise<RedesignOverlay>> = {
  zh: () => import('./zh').then(mod => mod.zhRedesign),
  'zh-hant': () => import('./zh-hant').then(mod => mod.zhHantRedesign),
  ja: () => import('./ja').then(mod => mod.jaRedesign),
  ar: () => import('./ar').then(mod => mod.arRedesign),
  ru: () => import('./ru').then(mod => mod.ruRedesign),
  fr: () => import('./fr').then(mod => mod.frRedesign),
  de: () => import('./de').then(mod => mod.deRedesign),
  es: () => import('./es').then(mod => mod.esRedesign)
}

const inFlightOverlays = new Map<BundledLocale, Promise<RedesignOverlay>>()

export function isRedesignOverlayLoaded(locale: BundledLocale): boolean {
  return Object.hasOwn(REDESIGN_OVERLAYS, locale)
}

export async function loadRedesignOverlay(locale: BundledLocale): Promise<RedesignOverlay | undefined> {
  if (isRedesignOverlayLoaded(locale)) {
    return REDESIGN_OVERLAYS[locale]
  }

  const existing = inFlightOverlays.get(locale)

  if (existing) {
    return existing
  }

  const loader = REDESIGN_LOADERS[locale as Exclude<BundledLocale, 'en'>]

  if (!loader) {
    return enRedesign
  }

  const pending = loader()
    .then(loaded => {
      REDESIGN_OVERLAYS[locale] = loaded

      return loaded
    })
    .finally(() => {
      inFlightOverlays.delete(locale)
    })

  inFlightOverlays.set(locale, pending)

  return pending
}

/** The slice of `overlay` whose keys `base` still shows exactly as `english` does. */
function untranslatedSlice(overlay: unknown, english: unknown, base: unknown): unknown {
  if (!isRecord(overlay)) {
    return base === english ? overlay : undefined
  }

  const slice: Record<string, unknown> = {}

  for (const [key, value] of Object.entries(overlay)) {
    const picked = untranslatedSlice(
      value,
      isRecord(english) ? english[key] : undefined,
      isRecord(base) ? base[key] : undefined
    )

    if (picked !== undefined) {
      slice[key] = picked
    }
  }

  return Object.keys(slice).length ? slice : undefined
}

const resolved = new Map<Locale, Translations>()

export function clearRedesignCatalogCache(): void {
  resolved.clear()
}

/** `base` (the bundled catalog for `locale`, or English) in the redesign's wording. Memoized per
 *  locale once its dynamic catalog + overlay have landed. */
export function redesignCatalog(locale: Locale, base: Translations): Translations {
  const ready =
    locale === 'en' ||
    !isBundledLocale(locale) ||
    (isBundledLocaleLoaded(locale) && isRedesignOverlayLoaded(locale))

  if (ready) {
    const cached = resolved.get(locale)

    if (cached) {
      return cached
    }
  }

  const english = locale === 'en' ? enRedesign : untranslatedSlice(enRedesign, TRANSLATIONS.en, base)
  const own = locale !== 'en' && isBundledLocale(locale) ? REDESIGN_OVERLAYS[locale] : undefined

  const value = mergeTranslations<Translations>(
    mergeTranslations<Translations>(base, english as RedesignOverlay | undefined),
    own
  )

  if (ready) {
    resolved.set(locale, value)
  }

  return value
}
