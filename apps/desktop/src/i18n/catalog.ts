import { en } from './en'
import type { BundledLocale, Translations } from './types'

const PRELOAD_LOCALES_SYMBOL = Symbol.for('vitest.hermesI18nCatalog')

export const BUNDLED_LOCALES: readonly BundledLocale[] = [
  'en',
  'zh',
  'zh-hant',
  'ja',
  'ar',
  'ru',
  'fr',
  'de',
  'es'
] as const

const preloadedLocales =
  ((globalThis as Record<symbol, Partial<Record<BundledLocale, Translations>> | undefined>)[PRELOAD_LOCALES_SYMBOL]) ??
  {}

/** The catalogs available synchronously. English always ships in the initial bundle;
 *  non-English bundled locales load dynamically on demand (preloaded in tests). */
export const TRANSLATIONS = {
  en,
  ...preloadedLocales
} as Record<BundledLocale, Translations>

const LOCALE_LOADERS: Record<Exclude<BundledLocale, 'en'>, () => Promise<Translations>> = {
  zh: () => import('./zh').then(mod => mod.zh),
  'zh-hant': () => import('./zh-hant').then(mod => mod.zhHant),
  ja: () => import('./ja').then(mod => mod.ja),
  ar: () => import('./ar').then(mod => mod.ar),
  ru: () => import('./ru').then(mod => mod.ru),
  fr: () => import('./fr').then(mod => mod.fr),
  de: () => import('./de').then(mod => mod.de),
  es: () => import('./es').then(mod => mod.es)
}

const inFlight = new Map<BundledLocale, Promise<Translations>>()

export function isBundledLocale(value: unknown): value is BundledLocale {
  return typeof value === 'string' && (BUNDLED_LOCALES as readonly string[]).includes(value)
}

export function isBundledLocaleLoaded(locale: BundledLocale): boolean {
  return Object.hasOwn(TRANSLATIONS, locale)
}

export function getBundledTranslations(locale: BundledLocale): Translations | undefined {
  return isBundledLocaleLoaded(locale) ? TRANSLATIONS[locale] : undefined
}

export async function loadBundledTranslations(locale: BundledLocale): Promise<Translations> {
  if (isBundledLocaleLoaded(locale)) {
    return TRANSLATIONS[locale]
  }

  const existing = inFlight.get(locale)

  if (existing) {
    return existing
  }

  const loader = LOCALE_LOADERS[locale as Exclude<BundledLocale, 'en'>]

  if (!loader) {
    return en
  }

  const pending = loader()
    .then(loaded => {
      TRANSLATIONS[locale] = loaded

      return loaded
    })
    .finally(() => {
      inFlight.delete(locale)
    })

  inFlight.set(locale, pending)

  return pending
}
