import { describe, expect, it } from 'vitest'
import fs from 'node:fs'
import path from 'node:path'

const SRC_ROOT = path.resolve(__dirname, '..')

function walkVueFiles(dir: string): string[] {
  const out: string[] = []
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      out.push(...walkVueFiles(full))
    } else if (entry.isFile() && entry.name.endsWith('.vue')) {
      out.push(full)
    }
  }
  return out
}

describe('v3.2.0 live NAS hotfix permanent guards', () => {
  it('P1-3: enforces zero Vue watch() getter TDZ references across all SFCs', () => {
    const violations: string[] = []
    for (const filePath of walkVueFiles(SRC_ROOT)) {
      const txt = fs.readFileSync(filePath, 'utf8')
      const m = txt.match(/<script[^>]*>([\s\S]*?)<\/script>/)
      if (!m) continue
      const code = m[1]
      const lines = code.split(/\r?\n/)
      const decls = new Map<string, number>()
      lines.forEach((ln, idx) => {
        const dm = ln.match(/^(?:const|let)\s+([A-Za-z_]\w*)\s*=/)
        if (dm) decls.set(dm[1], idx + 1)
      })
      const re = /watch\s*\(\s*(?:\(\s*\)\s*=>\s*([^\n]+)|([A-Za-z_]\w*)\s*,)/g
      let wm: RegExpExecArray | null
      while ((wm = re.exec(code)) !== null) {
        const lineNo = code.slice(0, wm.index).split(/\r?\n/).length
        const expr = wm[1] || wm[2] || ''
        for (const [nm, dln] of decls.entries()) {
          if (dln > lineNo && new RegExp(`\\b${nm}\\b`).test(expr)) {
            violations.push(`${path.relative(SRC_ROOT, filePath)}:${lineNo} watches ${nm} declared@${dln}`)
          }
        }
      }
    }
    expect(violations).toEqual([])
  })

  it('P0-2: EdgeNodeDialog z-index stacks cleanly above PluginsSection builtin modal', () => {
    const pluginsSrc = fs.readFileSync(path.join(SRC_ROOT, 'components/business/settings/PluginsSection.vue'), 'utf8')
    const edgeDialogSrc = fs.readFileSync(
      path.join(SRC_ROOT, 'components/business/settings/dl302/EdgeNodeDialog.vue'),
      'utf8',
    )
    const parentZ = Number((pluginsSrc.match(/activeBuiltinKey !== null[\s\S]{0,220}z-class="z-\[(\d+)\]"/) || [])[1] || 0)
    const childZ = Number((edgeDialogSrc.match(/<BaseModal[\s\S]{0,220}z-class="z-\[(\d+)\]"/) || [])[1] || 0)
    expect(parentZ).toBeGreaterThan(0)
    expect(childZ).toBeGreaterThan(parentZ)
  })

  it('P1-1 / P1-5 / P2: verifies empty-share amber warning, min-w-0 node cards, non-clipped drawers & redirects', () => {
    const taskCard = fs.readFileSync(path.join(SRC_ROOT, 'components/business/drama/TaskCard.vue'), 'utf8')
    expect(taskCard).toContain('total_share_files')
    expect(taskCard).toContain('当前源分享未读取到任何文件')

    const edgePanel = fs.readFileSync(
      path.join(SRC_ROOT, 'components/business/settings/dl302/Dl302EdgeGatewayPanel.vue'),
      'utf8',
    )
    expect(edgePanel).toContain('flex min-w-0 flex-col gap-3 overflow-hidden')

    const runDrawer = fs.readFileSync(
      path.join(SRC_ROOT, 'components/business/monitor/OrganizeRunDrawer.vue'),
      'utf8',
    )
    expect(runDrawer).not.toContain('overflow-x-auto overflow-hidden')
    expect(runDrawer).toContain('max-h-56 overflow-auto')

    const hdhive = fs.readFileSync(
      path.join(SRC_ROOT, 'components/business/settings/system/HdhiveAccountSection.vue'),
      'utf8',
    )
    expect(hdhive).not.toContain('overflow-x-auto overflow-hidden')

    const settingsPage = fs.readFileSync(path.join(SRC_ROOT, 'pages/SettingsPage.vue'), 'utf8')
    expect(settingsPage).toContain("edge_gateway: '/settings?section=plugins&builtin=edge_gateway'")

    const routes = fs.readFileSync(path.join(SRC_ROOT, 'router/routes.ts'), 'utf8')
    expect(routes).toContain("path: 'organize'")
  })
})
