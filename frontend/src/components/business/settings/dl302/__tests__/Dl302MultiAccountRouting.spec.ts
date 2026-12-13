import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h } from 'vue'
import { renderToString } from 'vue/server-renderer'

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue'),
    inlineTemplate: true,
    templateOptions: { compilerOptions: { isCustomElement: () => false } },
  })
  const { outputText } = ts.transpileModule(compiled.content, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      esModuleInterop: true,
      allowSyntheticDefaultImports: true,
    },
  })

  const vueMock = {
    ...realVue,
    Teleport: defineComponent({
      name: 'Teleport',
      setup(_props, { slots }) {
        return () => (slots.default ? slots.default() : null)
      },
    }),
  }

  const iconProxy = new Proxy(
    {},
    {
      get: (_target, prop) => {
        if (prop === '__esModule') return true
        return defineComponent({
          name: String(prop),
          render() {
            return h('svg', { 'data-icon': String(prop) })
          },
        })
      },
    },
  )

  const customRequire = (id: string): unknown => {
    if (id === 'vue') return vueMock
    if (id === 'lucide-vue-next') return iconProxy
    if (id in mocks) return mocks[id]
    throw new Error(`Unmocked import in SFC test: ${id}`)
  }

  const mod: { exports: any } = { exports: {} }
  const fn = new Function('require', 'exports', 'module', outputText)
  fn(customRequire, mod.exports, mod)
  return mod.exports.default
}

const StubBox = defineComponent({
  name: 'StubBox',
  setup(_p, { slots }) {
    return () => h('div', {}, [slots.default?.(), slots.footer?.()])
  },
})

describe('v3.1.0 Multi-account offloading UI contracts', () => {
  it('renders DriveBatchRoutingModal as centered modal-surface with batch role assignment controls', async () => {
    const prevWindow = (globalThis as any).window
    ;(globalThis as any).window = { addEventListener: vi.fn(), removeEventListener: vi.fn() }
    try {
      const sfcPath = path.resolve(__dirname, '../../DriveBatchRoutingModal.vue')
      const Comp = loadSfc(sfcPath, {
        'vue-router': { useRouter: () => ({ push: vi.fn() }) },
        '@/components/ui/button': { Button: StubBox },
        '@/components/ui/input': { Input: StubBox },
        '@/components/ui/BaseModal.vue': defineComponent({
          props: { open: Boolean },
          setup(props, { slots }) {
            return () => (props.open ? h('div', { class: 'modal-surface', role: 'dialog' }, [slots.default?.(), slots.footer?.()]) : null)
          },
        }),
        '@/api/extensions': { batchDriveAccountAction: vi.fn() },
        '@/composables/useToast': { toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() }, useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
        '@/lib/driveAuth': { extractErrorMessage: (e: unknown, fallback: string) => String(e || fallback) },
      })

      const app = createSSRApp(Comp, {
        open: true,
        accountIds: [2],
        accounts: [
          { id: 1, name: '主号', drive_type: 'quark', account_role: 'master' },
          { id: 2, name: '旧独立号', drive_type: 'quark', account_role: 'standalone' },
        ],
      })
      const html = await renderToString(app)
      expect(html).toContain('modal-surface')
      expect(html).toContain('批量设置主 / 子号分流角色')
      expect(html).not.toContain('<Sheet')
    } finally {
      if (prevWindow === undefined) delete (globalThis as any).window
      else (globalThis as any).window = prevWindow
    }
  })

  it('renders Dl302RoutingPanel with sticky_scope switcher and multi-account topology card', async () => {
    const sfcPath = path.resolve(__dirname, '../Dl302RoutingPanel.vue')
    const form = realVue.reactive({
      dl2_strm_drives: ['quark'],
      dl2_route_strategy: 'sticky_ip',
      dl2_prefer_cached_account: true,
      dl2_default_master_policy: 'master_fallback_only',
      dl2_sticky_scope: 'client_ip',
      dl2_jit_timeout_sec: 10,
      pan123_transport: 'wan_proxy',
      auto_balance: true,
      dl2_url_token: '',
    })
    const Comp = loadSfc(sfcPath, {
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/components/business/playback/Dl2PlaybackProbeCard.vue': StubBox,
      '@/composables/useDriveTopologyMode': {
        useDriveTopologyMode: () => ({
          isReady: realVue.ref(true),
          mode: realVue.ref('multi_same_drive'),
          enabledAccounts: realVue.ref([]),
          enabledStorageAccounts: realVue.ref([]),
          singleStorageAccount: realVue.ref(null),
          enabledDriveTypes: realVue.ref(['quark', '123pan']),
          has123Account: realVue.ref(true),
          hasNonStandaloneRole: realVue.ref(true),
        }),
      },
      '@/composables/useUiPreferences': {
        useUiPreferences: () => ({
          prefs: realVue.reactive({ dl302_scene_guide_collapsed: false }),
          patchPrefs: vi.fn(),
        }),
      },
      '@/utils/driveType': {
        getDriveTypeLabel: (k: string) => ({ quark: '夸克', cloud189: '天翼云盘', '115': '115' }[k] || k),
      },
      './useDl302State': {
        useDl302Context: () => ({
          props: { mode: 'full' },
          router: { push: vi.fn() },
          canWrite: realVue.ref(true),
          configLoaded: realVue.ref(true),
          policySubTab: realVue.ref('routes'),
          accelStats: realVue.ref(null),
          accelLoaded: realVue.ref(true),
          accelForm: realVue.reactive({ enabled: true, max_cache_mb: 128, prefetch_mb: 2, concurrent_streams: 4 }),
          savingAccel: realVue.ref(false),
          loadAccelStats: vi.fn(),
          handleSaveAccel: vi.fn(),
          handleClearHeadCache: vi.fn(),
          firstPlayLoaded: realVue.ref(true),
          firstPlayServerSnapshot: realVue.ref({}),
          firstPlayForm: realVue.reactive({
            enabled: false,
            max_changed_strm_trigger: 50,
            max_batch_items: 10,
            delay_seconds: 5,
            interval_115_seconds: 5,
            interval_other_seconds: 3,
          }),
          savingFirstPlay: realVue.ref(false),
          handleSaveFirstPlay: vi.fn(),
          reverseProxyStatus: realVue.ref(null),
          form,
          showDl2UrlToken: realVue.ref(false),
          generateDl2UrlToken: vi.fn(),
          copyDl2UrlToken: vi.fn(),
          DL2_ROUTE_STRATEGY_OPTIONS: [],
          DL2_DRIVE_OPTIONS: [],
          dl2Stats: realVue.ref({
            enabled: true,
            cache_size: 10,
            hits: 5,
            misses: 1,
            p95_ms: 12,
            supported_drives: ['quark'],
            multi_account: {
              available: true,
              state: 'ok',
              master_count: 1,
              sub_player_count: 1,
              total_active_replicas: 3,
              total_replica_bytes: 1024 * 1024 * 500,
              pools: [
                {
                  account_id: 1,
                  name: '夸克主库',
                  drive_type: 'quark',
                  master_playback_policy: 'master_storage_only',
                  sub_players: [
                    {
                      account_id: 2,
                      name: '夸克播放子号1',
                      enabled: true,
                      offload_mode: 'jit',
                      replica_quota_gb: 200,
                      active_replicas: 3,
                      used_bytes: 1024 * 1024 * 500,
                    },
                  ],
                },
              ],
              jit: { replica_hits: 5, jit_rapid_hits: 2, jit_share_hits: 3, jit_family_hits: 1 },
              share_pool: { active_temp_shares: 2 },
            },
          }),
          dl2Warming: realVue.ref(false),
          loadDl2Stats: vi.fn(),
          handleWarmupDl2: vi.fn(),
          toggleDl2StrmDrive: vi.fn(),
          savingDl302: realVue.ref(false),
          saveDl302: vi.fn(),
          pendingStrmRewriteHint: realVue.ref(null),
          dismissStrmRewriteHint: vi.fn(),
          handleQuickRewriteExistingStrm: vi.fn(),
          strmSyncing: realVue.ref(false),
          strmSyncJob: realVue.ref(null),
          strmPausing: realVue.ref(false),
          handlePauseStrmSync: vi.fn(),
          formatBytes: (n: number) => `${Math.round(n / 1024 / 1024)} MB`,
        }),
      },
    })

    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('主 / 子号分流策略与会话粘性粒度')
    expect(html).toContain('按访问 IP 固定子号')
    expect(html).toContain('按播放器设备固定子号')
    expect(html).toContain('临时转存等待超时 (3–30 秒)')
    expect(html).not.toContain('123 云盘播放传输策略')
    expect(html).not.toContain('自动均衡（历史兼容开关）')
    expect(html).toContain('夸克主库')
    expect(html).toContain('夸克播放子号1')
    expect(html).toContain('仅存片禁播')
    expect(html).toContain('JIT 命中 11')
    expect(html).toContain('分享池 2')
  })

  it('allows replica_quota_gb=0 (unlimited) and exposes one-click STRM orphan reconcile CTA in both modals', () => {
    const batchSrc = fs.readFileSync(path.resolve(__dirname, '../../DriveBatchRoutingModal.vue'), 'utf8')
    const sheetSrc = fs.readFileSync(path.resolve(__dirname, '../../DriveAccountSheet.vue'), 'utf8')
    expect(batchSrc).toContain('Math.max(0, Math.min(1000000')
    expect(batchSrc).toContain('前往孤儿 STRM 对账清理')
    expect(sheetSrc).toContain('min="0"')
    expect(sheetSrc).toContain('max="1000000"')
    expect(sheetSrc).toContain('前往孤儿 STRM 对账清理')
    expect(sheetSrc).not.toContain('Number(state.replica_quota_gb) || 200')
  })
})
