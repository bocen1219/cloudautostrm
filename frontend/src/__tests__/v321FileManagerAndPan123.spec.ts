import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const ROOT = path.resolve(__dirname, '..')

describe('v3.2.1 FileManager source switch & 123pan ephemeral play guardrails', () => {
  it('clears stale entries, breadcrumbs, cache flags, and timers in handleSwitchSource', () => {
    const filePath = path.join(ROOT, 'pages', 'FileManagerPage.vue')
    const src = fs.readFileSync(filePath, 'utf-8')
    const fnMatch = src.match(/function handleSwitchSource\([\s\S]*?\n\}/)
    expect(fnMatch, 'handleSwitchSource should exist').toBeTruthy()
    const body = fnMatch![0]
    expect(body).toContain('stopWriteWatch()')
    expect(body).toContain('entries.value = []')
    expect(body).toContain('breadcrumbs.value = [')
    expect(body).toContain('fromCache.value = false')
    expect(body).toContain('cachedAt.value = null')
    expect(body).toContain('cacheAgeSeconds.value = null')
    expect(body).toContain('cacheStale.value = false')
    expect(body).toContain('activeWrites.value = []')
  })

  it('exposes pan123_ephemeral_play_mode selector cleanly in Dl302QuarkPanel', () => {
    const panelSrc = fs.readFileSync(
      path.join(ROOT, 'components', 'business', 'settings', 'dl302', 'Dl302QuarkPanel.vue'),
      'utf-8',
    )
    expect(panelSrc).toContain('pan123_ephemeral_play_mode')
    expect(panelSrc).toContain('auto_on_50006')
    expect(panelSrc).toContain('always')
  })
})
