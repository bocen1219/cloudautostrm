import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it } from 'vitest'

const SRC_ROOT = path.resolve(__dirname, '..')

function walkSourceFiles(dir: string, out: string[] = []): string[] {
  for (const entry of fs.readdirSync(dir, { withFileTypes: true })) {
    const full = path.join(dir, entry.name)
    if (entry.isDirectory()) {
      if (entry.name === '__tests__' || entry.name === 'node_modules') continue
      walkSourceFiles(full, out)
    } else if (
      entry.isFile() &&
      /\.(vue|ts)$/.test(entry.name) &&
      !/\.(spec|test)\.ts$/.test(entry.name) &&
      entry.name !== 'openapi.gen.ts'
    ) {
      out.push(full)
    }
  }
  return out
}

function stripPreservingNewlines(input: string, re: RegExp): string {
  return input.replace(re, (match) => match.replace(/[^\n]/g, ' '))
}

function extractVisibleTemplateLines(vueSource: string): Array<{ line: number; text: string }> {
  const m = vueSource.match(/<template[^>]*>([\s\S]*)<\/template>/)
  if (!m || m.index == null) return []
  const startLine = vueSource.slice(0, m.index).split('\n').length
  const body = m[1]
  // Collect visible attribute values (placeholder, title, label, description, aria-label) per line
  const attrTextRe = /(?:placeholder|title|label|description|aria-label)="([^"]*)"/g
  const rawLines = body.split('\n')
  const attrPerLine = rawLines.map((line) => {
    const found: string[] = []
    for (const am of line.matchAll(attrTextRe)) found.push(am[1])
    return found.join(' ')
  })
  // Strip HTML comments, multi-line tags, and multi-line {{ ... }} expressions while preserving line numbers
  let stripped = stripPreservingNewlines(body, /<!--[\s\S]*?-->/g)
  stripped = stripPreservingNewlines(stripped, /<[^>]+>/g)
  stripped = stripPreservingNewlines(stripped, /\{\{[\s\S]*?\}\}/g)
  const textLines = stripped.split('\n')
  const rows: Array<{ line: number; text: string }> = []
  for (let i = 0; i < textLines.length; i++) {
    const visible = `${textLines[i]} ${attrPerLine[i] || ''}`.trim()
    if (visible) rows.push({ line: startLine + i, text: visible })
  }
  return rows
}

describe('v3.2.1 UI Jargon, Links, Clipboard & Copy Hygiene Guard', () => {
  const sourceEntries = walkSourceFiles(SRC_ROOT).map((file) => ({
    file,
    rel: path.relative(SRC_ROOT, file).replace(/\\/g, '/'),
    content: fs.readFileSync(file, 'utf8'),
  }))

  it('blocks http(s)://tool.lu external crontab links across frontend/src', { timeout: 15000 }, () => {
    const hits: string[] = []
    for (const { rel, content } of sourceEntries) {
      if (/tool\.lu/i.test(content)) {
        hits.push(rel)
      }
    }
    expect(hits).toEqual([])
  })

  it('blocks raw navigator.clipboard.writeText outside lib/clipboard.ts', { timeout: 15000 }, () => {
    const hits: string[] = []
    for (const { rel, content } of sourceEntries) {
      if (rel === 'lib/clipboard.ts') continue
      if (/navigator\.clipboard\.writeText/.test(content)) {
        hits.push(rel)
      }
    }
    expect(hits).toEqual([])
  })

  it('blocks forbidden commercial copy words and colloquial fallback term across all .vue and .ts sources', { timeout: 15000 }, () => {
    const bannedRe = new RegExp('(\\u6c38\\u4e45|\\u514d\\u8d39|\\u5907\\u80ce)')
    const hits: string[] = []
    for (const { rel, content } of sourceEntries) {
      const lines = content.split('\n')
      lines.forEach((line, idx) => {
        if (bannedRe.test(line)) {
          hits.push(`${rel}:${idx + 1}`)
        }
      })
    }
    expect(hits).toEqual([])
  })

  it('blocks raw drive_key / drive_type template interpolation in Dl302RoutingPanel.vue (UX-INV-5)', () => {
    const routingPath = path.resolve(SRC_ROOT, 'components/business/settings/dl302/Dl302RoutingPanel.vue')
    const content = fs.readFileSync(routingPath, 'utf8')
    expect(content).not.toMatch(/\{\{\s*(?:acc\.drive_key|m\.drive_type)\s*\}\}/)
  })

  it('blocks raw code variable names & legacy dataplane jargon in visible Vue template text', { timeout: 15000 }, () => {
    const jargonPatterns: Array<[string, RegExp]> = [
      ['fast_compute_only', /\bfast_compute_only\b/],
      ['supported_rapid_drives', /\bsupported_rapid_drives\b/],
      ['startfid', /\bstartfid\b/i],
      ['offload_mode', /\boffload_mode\b/],
      ['sort_index', /\bsort_index\b/],
      ['update_subdir', /\bupdate_subdir\b/],
      ['cas_root_dir', /\bcas_root_dir\b/],
      ['rematerialize', /\brematerialize\b/],
      ['dry_run', /\bdry_run\b/],
      ['include_remote_replicas', /\binclude_remote_replicas\b/],
      ['delete_remote_replicas', /\bdelete_remote_replicas\b/],
      ['防抖聚合', /防抖聚合/],
      ['Go数据面', /Go\s*(?:原生|播放)?数据面/],
      ['garbled_placeholder', /厚毁\/油期-/],
      ['frontend_extract_typo', /自动从前端提取/],
    ]
    const hits: string[] = []
    for (const { file, rel, content } of sourceEntries) {
      if (!file.endsWith('.vue')) continue
      for (const row of extractVisibleTemplateLines(content)) {
        for (const [name, rx] of jargonPatterns) {
          if (rx.test(row.text)) {
            hits.push(`${rel}:${row.line} [${name}] -> ${row.text.slice(0, 80)}`)
          }
        }
      }
    }
    expect(hits).toEqual([])
  })
})
