import fs from 'node:fs'
import path from 'node:path'
import ts from 'typescript'
import { compileScript, parse } from 'vue/compiler-sfc'
import { describe, expect, it, vi } from 'vitest'
import * as realVue from 'vue'
import { createSSRApp, defineComponent, h, ref } from 'vue'
import { renderToString } from 'vue/server-renderer'

const SRC_ROOT = path.resolve(__dirname, '..')

function loadSfc(sfcPath: string, mocks: Record<string, unknown>) {
  const source = fs.readFileSync(sfcPath, 'utf8')
  const { descriptor } = parse(source, { filename: sfcPath })
  const compiled = compileScript(descriptor, {
    id: path.basename(sfcPath, '.vue') + '_v310_b2',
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
    if (id === 'vue') return realVue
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
  props: ['open', 'title', 'zClass', 'width'],
  setup(props, { slots }) {
    return () =>
      h(
        'div',
        { 'data-open': String(props.open ?? ''), 'data-title': String(props.title ?? '') },
        [slots.default?.(), slots.actions?.(), slots.footer?.()],
      )
  },
})

describe('UX31-INV-5: PluginsSection RBAC isolation, legacy redirects & standalone Edge panel', () => {
  it('guards usePluginsQuery, useSyncPluginsQuery & uploadPolicy with canReadPlugin=false for TASK_READ-only user', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/PluginsSection.vue')
    const pluginsEnabledResults: boolean[] = []
    const syncPluginsEnabledResults: boolean[] = []
    const uploadPolicyEnabledResults: boolean[] = []

    const Comp = loadSfc(sfcPath, {
      'vue-router': {
        useRoute: () => ({ path: '/settings', query: { section: 'plugins', builtin: 'edge_gateway' } }),
        useRouter: () => ({ replace: vi.fn(), push: vi.fn() }),
      },
      '@tanstack/vue-query': {
        useQueryClient: () => ({ invalidateQueries: vi.fn() }),
        useMutation: () => ({ mutate: vi.fn(), isPending: ref(false) }),
        useQuery: (opts: any) => {
          if (Array.isArray(opts?.queryKey) && opts.queryKey[0] === 'plugin-upload-policy') {
            uploadPolicyEnabledResults.push(Boolean(typeof opts.enabled === 'function' ? opts.enabled() : opts.enabled))
          }
          return { data: ref(null), isLoading: ref(false) }
        },
      },
      '@/components/ui/BaseModal.vue': StubBox,
      '@/components/ui/card': { Card: StubBox, CardHeader: StubBox, CardTitle: StubBox, CardDescription: StubBox, CardContent: StubBox },
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/skeleton': { Skeleton: StubBox },
      '@/components/ui/badge': { Badge: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/components/business/settings/PluginHubMarketAndAI.vue': StubBox,
      '@/hooks/queries/extensions': {
        usePluginsQuery: (enabledFn?: () => boolean) => {
          pluginsEnabledResults.push(Boolean(enabledFn ? enabledFn() : true))
          return { data: ref([]), isLoading: ref(false) }
        },
        useSyncPluginsQuery: (enabledFn?: () => boolean) => {
          syncPluginsEnabledResults.push(Boolean(enabledFn ? enabledFn() : true))
          return { data: ref([]), isLoading: ref(false) }
        },
        useBuiltinExtensionModulesQuery: () => ({
          data: ref([
            {
              module_key: 'edge_gateway',
              name: '外部 302 边缘网关',
              description: '测试描述',
              category: '播放与加速',
              enabled: true,
              explicit: false,
              inferred_enabled: true,
              can_write: false,
              action_label: '管理节点',
              modal_width: 'max-w-4xl',
            },
          ]),
        }),
      },
      '@/api/extensions': {
        deleteCustomPlugin: vi.fn(),
        downloadPluginTemplate: vi.fn(),
        fetchCustomPluginLogs: vi.fn(),
        fetchPluginUploadPolicy: vi.fn(),
        refreshPlugins: vi.fn(),
        refreshSyncPlugins: vi.fn(),
        runScheduledPlugin: vi.fn(),
        testCustomPlugin: vi.fn(),
        toggleBuiltinExtensionModule: vi.fn(),
        updatePlugin: vi.fn(),
        updateSyncPlugin: vi.fn(),
        uploadCustomPlugin: vi.fn(),
      },
      '@/lib/monitorOrganize': { formatTime: () => '' },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/composables/useConfirmDialog': { useConfirmDialog: () => ({ confirm: vi.fn() }) },
      '@/constants/permissions': {
        PLUGIN_READ: 'plugin:read',
        PLUGIN_WRITE: 'plugin:write',
        SYNC_READ: 'sync:read',
        TASK_READ: 'task:read',
      },
      '@/stores/auth': {
        useAuthStore: () => ({ permissions: ['task:read'] }),
      },
      '@/types/extensions': { PLUGIN_CATEGORIES: ['联动与工具'] },
    })

    const html = await renderToString(createSSRApp(Comp))
    expect(pluginsEnabledResults).toEqual([false])
    expect(syncPluginsEnabledResults).toEqual([false])
    expect(uploadPolicyEnabledResults).toEqual([false])
    expect(html).toContain('官方内建扩展模块')
    expect(html).toContain('外部 302 边缘网关')
    expect(html).not.toContain('自定义插件与扩展市场')
    // ?builtin=edge_gateway auto-opens the modal
    expect(html).toContain('data-open="true"')
    expect(html).toContain('data-title="外部 302 边缘网关"')
  })

  it('mounts Dl302EdgeGatewayPanel standalone without DL302_CTX_KEY provide (zero throw)', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/dl302/Dl302EdgeGatewayPanel.vue')
    const Comp = loadSfc(sfcPath, {
      '@/lib/clipboard': { copyToClipboard: vi.fn() },
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/components/ui/skeleton': { Skeleton: StubBox },
      '@/components/ui/toggle-switch': { ToggleSwitch: StubBox },
      '@/api/edgeGateway': {
        batchToggleEdgeNodes: vi.fn(),
        fetchEdgeNodes: vi.fn().mockResolvedValue([]),
        invalidateAllEdgeNodes: vi.fn(),
        testEdgeNodeWebhook: vi.fn(),
        updateEdgeNode: vi.fn(),
      },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/lib/datetime': { parseServerDate: () => null },
      '@/lib/driveAuth': { extractErrorMessage: () => 'err' },
      '@/constants/permissions': { TASK_WRITE: 'task:write' },
      '@/stores/auth': { useAuthStore: () => ({ permissions: ['task:write'] }) },
      './EdgeNodeDialog.vue': StubBox,
      './useDl302State': { DL302_CTX_KEY: Symbol('dl302') },
    })

    const html = await renderToString(createSSRApp(Comp))
    expect(html).toBeTruthy()
  })

  it('gates OpenListSection test-escape-hatch button strictly by TASK_WRITE while allowing SYNC_WRITE to save', async () => {
    const sfcPath = path.resolve(SRC_ROOT, 'components/business/settings/system/OpenListSection.vue')
    const Comp = loadSfc(sfcPath, {
      '@/components/ui/button': { Button: StubBox },
      '@/components/ui/input': { Input: StubBox },
      '@/components/ui/badge': { Badge: StubBox },
      '@/components/ui/setting-card': { SettingCard: StubBox },
      '@/composables/useToast': { useToast: () => ({ toast: { success: vi.fn(), error: vi.fn(), info: vi.fn() } }) },
      '@/constants/permissions': { SYNC_WRITE: 'sync:write', TASK_WRITE: 'task:write' },
      '@/stores/auth': { useAuthStore: () => ({ permissions: ['sync:write'] }) },
      '@/hooks/queries/settings': {
        useOpenListConfigQuery: () => ({ data: ref({ url: '', has_token: false, fallback_mappings: {} }), isLoading: ref(false), isFetching: ref(false), refetch: vi.fn() }),
      },
      '@/hooks/mutations/settings': {
        usePatchOpenListConfigMutation: () => ({ mutate: vi.fn(), isPending: ref(false) }),
      },
      '@/api/openlist': { testOpenListEscapeHatch: vi.fn() },
      '@/utils/driveType': { getDriveTypeLabel: (k: string) => k },
    })

    const html = await renderToString(createSSRApp(Comp))
    expect(html).toContain('保存 OpenList 配置')
    expect(html).not.toContain('测试连通与全部映射')
  })

  it('verifies SettingsPage redirects legacy dl302&sub=edge and openlist to plugins builtin modals and LibraryHealthSection defaults to /', () => {
    const settingsSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'pages/SettingsPage.vue'), 'utf8')
    const pluginsSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'components/business/settings/PluginsSection.vue'), 'utf8')
    const dl302Src = fs.readFileSync(path.resolve(SRC_ROOT, 'components/business/settings/Dl302Section.vue'), 'utf8')
    const healthSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'components/business/mediaTargets/LibraryHealthSection.vue'), 'utf8')
    const syncSrc = fs.readFileSync(path.resolve(SRC_ROOT, 'pages/SyncPage.vue'), 'utf8')

    expect(settingsSrc).toContain('permission: [PLUGIN_READ, TASK_READ, SYNC_READ]')
    expect(settingsSrc).toContain("builtin: 'edge_gateway'")
    expect(settingsSrc).toContain("openlist: '/settings?section=plugins&builtin=openlist_bridge'")

    expect(pluginsSrc).toContain('z-class="z-[85]"')
    expect(pluginsSrc).not.toContain('<Sheet')

    expect(dl302Src).not.toContain('Dl302EdgeGatewayPanel')
    expect(healthSrc).not.toContain('scanRoot.value = latestRoot')
    expect(syncSrc).toContain("builtin: 'openlist_bridge'")
  })
})
