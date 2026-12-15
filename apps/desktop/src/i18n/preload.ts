/**
 * Test-only synchronous preloader imported by `vitest.setup.ts` and
 * `vitest.node-setup.ts` (never in production renderer bundles). Populates
 * non-English catalogs + redesign overlays onto `globalThis` under `vitest.*`
 * symbols so `Object.entries(TRANSLATIONS)` and `resolveTranslations(locale)`
 * work synchronously across test suites while production ships `en` synchronously
 * and lazy-loads the other 8 locales on demand.
 */

import { ar } from './ar'
import { de } from './de'
import { es } from './es'
import { fr } from './fr'
import { ja } from './ja'
import { arRedesign } from './redesign/ar'
import { deRedesign } from './redesign/de'
import { esRedesign } from './redesign/es'
import { frRedesign } from './redesign/fr'
import { jaRedesign } from './redesign/ja'
import { ruRedesign } from './redesign/ru'
import type { RedesignOverlay } from './redesign/types'
import { zhRedesign } from './redesign/zh'
import { zhHantRedesign } from './redesign/zh-hant'
import { ru } from './ru'
import type { BundledLocale, Translations } from './types'
import { zh } from './zh'
import { zhHant } from './zh-hant'

const PRELOAD_LOCALES_SYMBOL = Symbol.for('vitest.hermesI18nCatalog')
const PRELOAD_REDESIGN_SYMBOL = Symbol.for('vitest.hermesI18nRedesign')

const g = globalThis as Record<symbol, unknown>

g[PRELOAD_LOCALES_SYMBOL] = {
  zh,
  'zh-hant': zhHant,
  ja,
  ar,
  ru,
  fr,
  de,
  es
} satisfies Partial<Record<BundledLocale, Translations>>

g[PRELOAD_REDESIGN_SYMBOL] = {
  zh: zhRedesign,
  'zh-hant': zhHantRedesign,
  ja: jaRedesign,
  ar: arRedesign,
  ru: ruRedesign,
  fr: frRedesign,
  de: deRedesign,
  es: esRedesign
} satisfies Partial<Record<BundledLocale, RedesignOverlay>>
