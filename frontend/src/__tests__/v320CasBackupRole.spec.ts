import fs from 'node:fs'
import path from 'node:path'
import { describe, expect, it, vi } from 'vitest'

vi.mock('@/hooks/queries/extensions', () => ({
  useDriveAccountsQuery: () => ({ data: { value: [] }, isLoading: { value: false } }),
}))

import { computeDriveTopology } from '@/composables/useDriveTopologyMode'
import {
  computeEffectiveDriveOrderPills,
  extractShareUrlFromPastedText,
} from '@/components/business/drama/createTask/createTaskHelpers'
import type { DriveAccountItem } from '@/types/extensions'

function makeAcc(overrides: Partial<DriveAccountItem>): DriveAccountItem {
  return {
    id: 1,
    name: '测试账号',
    drive_type: 'cloud189',
    config: {},
    profile: {},
    enabled: true,
    is_default: false,
    priority: 100,
    capacity_warning_threshold: 85,
    account_role: 'standalone',
    created_at: '2026-12-13T00:00:00Z',
    updated_at: '2026-12-13T00:00:00Z',
    ...overrides,
  }
}

describe('v3.2.0 cas_backup role frontend invariants', () => {
  it('excludes cas_backup accounts from enabledStorageAccounts topology', () => {
    const topo = computeDriveTopology([
      makeAcc({ id: 1, name: '夸克主力', drive_type: 'quark', account_role: 'standalone' }),
      makeAcc({ id: 2, name: '天翼灾备', drive_type: 'cloud189', account_role: 'cas_backup' }),
    ])
    expect(topo.enabledAccounts.map((a) => a.name)).toEqual(['夸克主力', '天翼灾备'])
    expect(topo.enabledStorageAccounts.map((a) => a.name)).toEqual(['夸克主力'])
    expect(topo.singleStorageAccount?.name).toBe('夸克主力')
    expect(topo.hasNonStandaloneRole).toBe(true)
  })

  it('excludes cas_backup accounts from drama automatic drive priority pills', () => {
    const pills = computeEffectiveDriveOrderPills(
      [
        { id: 1, name: '天翼灾备', drive_type: 'cloud189', enabled: true, priority: 1, account_role: 'cas_backup' },
        { id: 2, name: '115子号', drive_type: '115', enabled: true, priority: 2, account_role: 'sub_player' },
        { id: 3, name: '夸克主力', drive_type: 'quark', enabled: true, priority: 50, account_role: 'standalone' },
      ],
      false,
    )
    expect(pills.map((p) => p.driveType)).toEqual(['quark'])
  })

  it('enforces DriveAccountSheet auto-clear, missing-dirs reminder modal, and CAS panel label', () => {
    const sheetSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/settings/DriveAccountSheet.vue'),
      'utf8',
    )
    expect(sheetSrc).toContain('clearBusinessAndScanPathsForCasBackup')
    expect(sheetSrc).toContain('cas-backup-dirs-omitted-hint')
    expect(sheetSrc).toContain('cas-to-primary-dirs-reminder')
    expect(sheetSrc).toContain('尚未填写默认业务目录')
    expect(sheetSrc).toContain("choice.kind === 'cross_cas_backup'")
    expect(sheetSrc).toContain('business-dir-overlap-warning')
    expect(sheetSrc).toContain('applyRecommendedFlatBusinessDirs')
    expect(sheetSrc).toContain('dir-picker-mkdir-toggle')
    expect(sheetSrc).toContain('advancedPathPlaceholder')

    const casSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/settings/dl302/Dl302CasPanel.vue'),
      'utf8',
    )
    expect(casSrc).toContain('纯秒传灾备目标盘')

    const discoverSrc = fs.readFileSync(
      path.resolve(__dirname, '../components/business/drama/MediaDiscover.vue'),
      'utf8',
    )
    expect(discoverSrc).toContain('aria-label="关闭"')
    expect(discoverSrc).toContain('absolute right-3 top-3 z-20')

    expect(
      extractShareUrlFromPastedText(
        'https://cloud.189.cn/web/share?code=qymAviF36jie%EF%BC%88%E8%AE%BF%E9%97%AE%E7%A0%81%EF%BC%9Avdl7%EF%BC%89',
      ),
    ).toBe('https://cloud.189.cn/web/share?code=qymAviF36jie&pwd=vdl7')
    expect(
      extractShareUrlFromPastedText('https://cloud.189.cn/t/qymAviF36jie【访问码：vdl7】'),
    ).toBe('https://cloud.189.cn/t/qymAviF36jie?pwd=vdl7')
    expect(
      extractShareUrlFromPastedText('https://123684.com/s/dU7jjv-VDUHA%20%E6%8F%90%E5%8F%96%E7%A0%81%EF%BC%9Aab12'),
    ).toBe('https://123684.com/s/dU7jjv-VDUHA?pwd=ab12')

    const docsSrc = fs.readFileSync(
      path.resolve(__dirname, '../pages/DocsPage.vue'),
      'utf8',
    )
    expect(docsSrc).toContain('new Set(tocGroups.map((g) => g.id))')
    expect(docsSrc).toContain('docs-toc-toggle-all')
    expect(docsSrc).toContain('text-left text-sm font-medium')
  })
})
