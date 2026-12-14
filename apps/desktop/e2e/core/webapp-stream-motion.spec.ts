import { readFileSync } from 'node:fs'
import { join, resolve } from 'node:path'

import { expect, test } from '@playwright/test'

test.use({ launchOptions: { executablePath: process.env.HERMES_E2E_CHROMIUM || undefined } })

test('a quiet reply keeps its code ring steady and limits the two live indicators', async ({ page }) => {
  const root = resolve(import.meta.dirname, '../../dist-webapp')
  const manifest: Record<string, { css?: string[]; imports?: string[] }> = JSON.parse(
    readFileSync(join(root, 'renderer-manifest.json'), 'utf8')
  )

  await page.emulateMedia({ reducedMotion: 'no-preference' })
  await page.setContent(`
    <html data-shell="portal" style="--dt-ring: blue">
      <body>
        <svg class="portal-indicator-glyph portal-indicator-spin"></svg>
        <svg class="portal-indicator-glyph portal-indicator-orbit"></svg>
        <div data-slot="aui_assistant-message-content">
          <div class="aui-md"><div data-slot="code-card" data-streaming="true">sample</div></div>
        </div>
      </body>
    </html>
  `)
  // Shared indicators may live in a statically imported chunk with its own stylesheet.
  const chunks = new Set(['src/main.tsx'])
  const styles = new Set<string>()

  for (const chunk of chunks) {
    const entry = manifest[chunk]!

    for (const dependency of entry.imports ?? []) {
      chunks.add(dependency)
    }

    for (const asset of entry.css ?? []) {
      styles.add(asset)
    }
  }

  for (const asset of styles) {
    await page.addStyleTag({ path: join(root, asset) })
  }

  const card = page.locator('[data-slot="code-card"]')

  await expect(card).not.toHaveCSS('box-shadow', 'none')
  const loops = await card.evaluate(el => el.getAnimations().some(a => a.effect?.getTiming().iterations === Infinity))
  expect.soft(loops).toBe(false)

  // Sample the rendered transforms at deterministic animation times, independent of display refresh.
  const steps = await page.locator('.portal-indicator-glyph').evaluateAll(glyphs =>
    glyphs.map(glyph => {
      const animation = glyph.getAnimations()[0]!
      animation.pause()
      const positions = new Set<string>()

      for (let ms = 0; ms < 1000; ms += 10) {
        animation.currentTime = ms
        positions.add(getComputedStyle(glyph).transform)
      }

      return positions.size
    })
  )

  expect(steps).toEqual([20, 20])
  await page.emulateMedia({ reducedMotion: 'reduce' })
  await expect(page.locator('.portal-indicator-spin')).toHaveCSS('animation-name', 'none')
  await expect(page.locator('.portal-indicator-orbit')).toHaveCSS('animation-name', 'none')
  await expect(card).toHaveCSS('animation-name', 'none')
})
