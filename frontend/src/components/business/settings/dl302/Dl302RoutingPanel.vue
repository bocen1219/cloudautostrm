<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { SettingCard } from '@/components/ui/setting-card'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import {
  Activity,
  ArrowRight,
  ChevronDown,
  ChevronRight,
  Copy,
  Eye,
  EyeOff,
  KeyRound,
  Pause,
  Plus,
  RefreshCw,
  Save,
  Sparkles,
  Trash2,
  X,
  Zap,
} from 'lucide-vue-next'
import Dl2PlaybackProbeCard from '@/components/business/playback/Dl2PlaybackProbeCard.vue'
import { useDriveTopologyMode } from '@/composables/useDriveTopologyMode'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { getDriveTypeLabel } from '@/utils/driveType'
import { useDl302Context } from './useDl302State'

const {
  props,
  router,
  canWrite,
  configLoaded,
  policySubTab,
  accelStats,
  accelLoaded,
  accelForm,
  loadAccelStats,
  handleClearHeadCache,
  firstPlayLoaded,
  firstPlayServerSnapshot,
  firstPlayForm,
  savingAccelAndFirstPlay,
  handleSaveAccelAndFirstPlay,
  reverseProxyStatus,
  form,
  showDl2UrlToken,
  generateDl2UrlToken,
  copyDl2UrlToken,
  DL2_ROUTE_STRATEGY_OPTIONS,
  DL2_DRIVE_OPTIONS,
  dl2Stats,
  dl2Warming,
  loadDl2Stats,
  handleWarmupDl2,
  savingDl302,
  saveDl302,
  pendingStrmRewriteHint,
  dismissStrmRewriteHint,
  handleQuickRewriteExistingStrm,
  strmSyncing,
  strmSyncJob,
  strmPausing,
  handlePauseStrmSync,
  formatBytes,
} = useDl302Context()

const topology = useDriveTopologyMode()
const { prefs: uiPrefs, patchPrefs: patchUiPrefs } = useUiPreferences()

const sceneGuideCollapsed = computed({
  get: () => Boolean(uiPrefs.dl302_scene_guide_collapsed),
  set: (v: boolean) => {
    void patchUiPrefs({ dl302_scene_guide_collapsed: v })
  },
})

const fullMatrixExpanded = ref(false)
const routingAdvancedExpanded = ref(false)

function normalizeDriveLabel(raw: string | null | undefined): string {
  const s = String(raw || '').trim().toLowerCase()
  if (s === '189') return getDriveTypeLabel('cloud189')
  if (s === '139') return getDriveTypeLabel('cloud139')
  if (s === '123') return getDriveTypeLabel('123pan')
  return getDriveTypeLabel(s)
}

function driveModeBadge(opt: { driveType: string; mode: string }): { label: string; toneClass: string } {
  if (opt.driveType === '123pan') {
    if (form.pan123_transport === 'redirect') {
      return { label: '302 直连', toneClass: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    }
    if (form.pan123_transport === 'proxy') {
      return { label: '服务端中转', toneClass: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    }
    return { label: '内网直连 / 外网中转', toneClass: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
  }
  if (opt.driveType === 'guangya') {
    if (form.guangya_transport === 'redirect') {
      return { label: '302 直连', toneClass: 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300' }
    }
    if (form.guangya_transport === 'proxy') {
      return { label: '服务端中转', toneClass: 'bg-amber-500/15 text-amber-700 dark:text-amber-300' }
    }
    return { label: '302 优先 / 限速中转', toneClass: 'bg-sky-500/15 text-sky-700 dark:text-sky-300' }
  }
  return {
    label: opt.mode,
    toneClass:
      opt.mode === '302 直连'
        ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
        : 'bg-amber-500/15 text-amber-700 dark:text-amber-300',
  }
}

const connectedDriveOptions = computed(() => {
  const enabledTypes = new Set(topology.enabledDriveTypes.value)
  return DL2_DRIVE_OPTIONS.filter((opt) => enabledTypes.has(opt.driveType))
})

const hasLegacyPartialDl2Drives = computed(
  () => configLoaded.value && Array.isArray(form.dl2_strm_drives) && form.dl2_strm_drives.length < DL2_DRIVE_OPTIONS.length,
)

async function restoreAllDl2StrmDrives() {
  if (!canWrite.value || savingDl302.value) return
  form.dl2_strm_drives = DL2_DRIVE_OPTIONS.map((o) => o.driveType)
  await saveDl302()
}

const singleAccountRoutingItem = computed(() => {
  const list = dl2Stats.value?.routing?.accounts || []
  if (list.length === 1) return list[0]
  const single = topology.singleStorageAccount.value
  if (single) {
    return list.find((a) => Number(a.account_id) === Number(single.id)) || list[0] || null
  }
  return list[0] || null
})

// UNI-INV-2 防藏死：任一 6 类非默认配置或主子号拓扑存在时自动展开完整多账号选路卡
const hasNonDefaultRoutingConfig = computed(() => {
  if (form.dl2_route_strategy !== 'priority') return true
  if (form.dl2_default_master_policy !== 'master_fallback_only') return true
  if (form.dl2_sticky_scope && form.dl2_sticky_scope !== 'auto') return true
  const jit = Number(form.dl2_jit_timeout_sec ?? 10)
  if (Number.isFinite(jit) && jit !== 10 && jit !== 25) return true
  if ((dl2Stats.value?.multi_account?.pools?.length || 0) > 0) return true
  const singleAcc = topology.singleStorageAccount.value
  if (singleAcc) {
    const w = Number(singleAcc.dl2_weight ?? singleAcc.config?.dl2_weight ?? 100)
    const qps = Number(singleAcc.dl2_max_qps ?? singleAcc.config?.dl2_max_qps ?? 0)
    const lim = Number(singleAcc.dl2_daily_redirect_limit ?? singleAcc.config?.dl2_daily_redirect_limit ?? 0)
    if (w !== 100 || qps > 0 || lim > 0) return true
  }
  return false
})

const showCompactSingleRoutingCard = computed(
  () =>
    topology.isReady.value
    && topology.mode.value === 'single'
    && !hasNonDefaultRoutingConfig.value
    && !routingAdvancedExpanded.value,
)
</script>

<template>
  <!-- 子区 1：302 路由与加速（顶部全宽三卡速查条 + 左右 7/5 平衡双栏） -->
  <div v-show="props.mode !== 'policy' || policySubTab === 'routes'" class="space-y-5">
    <!-- 顶部全宽：可一键折叠「我是哪种播放场景？」三卡速查条 -->
    <div
      data-testid="dl302-scene-guide"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 px-4 py-2.5 text-left text-xs transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="sceneGuideCollapsed = !sceneGuideCollapsed"
      >
        <div class="flex items-center gap-2 font-semibold text-[hsl(var(--foreground))]">
          <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--cinema-gold))]" />
          <span>我是哪种播放场景？30 秒选对方案</span>
        </div>
        <span class="inline-flex items-center gap-1 text-[11px] text-[hsl(var(--muted-foreground))]">
          {{ sceneGuideCollapsed ? '展开速查' : '收起' }}
          <ChevronRight v-if="sceneGuideCollapsed" class="h-3.5 w-3.5" />
          <ChevronDown v-else class="h-3.5 w-3.5" />
        </span>
      </button>
      <div
        v-if="!sceneGuideCollapsed"
        class="grid gap-3 border-t border-[hsl(var(--border)/0.7)] p-3.5 md:grid-cols-3 text-xs"
      >
        <div class="rounded-xl border border-emerald-500/30 bg-emerald-500/[0.06] p-3 space-y-1">
          <div class="font-semibold text-[hsl(var(--foreground))]">① 家里局域网 / Tailscale 看 Emby · 飞牛</div>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
            保持当前默认原生 <code>/dl2/</code> 配置即可，挂载 <code>/strm</code> 开箱 302 秒播，无需折腾额外端口。
          </p>
        </div>
        <div class="flex flex-col justify-between rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2">
          <div class="space-y-1">
            <div class="font-semibold text-[hsl(var(--foreground))]">② 出门在外公网看 Emby</div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              手机/异地直连网盘 CDN，不经过家庭宽带上行流量。
            </p>
          </div>
          <button
            type="button"
            class="inline-flex items-center gap-1 self-start text-[11px] font-semibold text-[hsl(var(--primary))] hover:underline cursor-pointer"
            @click="router.push('/settings?section=dl302&sub=proxy')"
          >
            前往开启 8097 透明反代
            <ArrowRight class="h-3 w-3" />
          </button>
        </div>
        <div class="flex flex-col justify-between rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] p-3 space-y-2">
          <div class="space-y-1">
            <div class="font-semibold text-[hsl(var(--foreground))]">③ Apple TV Infuse / VidHub 直连</div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
              免搭 Emby，直接挂载内置只读 WebDAV <code>/dav/</code> 享受 302 秒开。
            </p>
          </div>
          <button
            type="button"
            class="inline-flex items-center gap-1 self-start text-[11px] font-semibold text-[hsl(var(--primary))] hover:underline cursor-pointer"
            @click="router.push('/settings?section=dl302&sub=webdav')"
          >
            前往配置 WebDAV (/dav/)
            <ArrowRight class="h-3 w-3" />
          </button>
        </div>
      </div>
    </div>

    <!-- 主体左右平衡双栏 -->
    <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
      <!-- 左栏（7 列）：卡 A（原生 /dl2/ 引擎徽章 + /dl2/ 安全 Token）+ 卡 B（播放加速与首播秒开） -->
      <div class="space-y-5 xl:col-span-7">
        <!-- 卡 A：自研 /dl2/ 全网盘 302 与流式反代引擎 -->
        <SettingCard
          title="自研 /dl2/ 全网盘 302 与流式反代引擎"
          description="全部 8 大网盘开箱原生支持（5 盘真 302 直连 + 夸克/UC/光鸭 Range 流式反代与片头快缓），无需手工勾选"
          :icon="Zap"
        >
          <div class="space-y-3.5">
            <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-sky-500/30 bg-sky-500/10 px-3 py-2 text-xs text-sky-700 dark:text-sky-300">
              <span>
                通道状态：{{ dl2Stats?.enabled !== false ? '已启用' : '已关闭' }} · 全 8 盘原生支持
              </span>
              <span v-if="dl2Stats" class="tabular-nums">
                直链缓存 {{ dl2Stats.cache_size }} 条 · 命中 {{ dl2Stats.hits }} / 未中 {{ dl2Stats.misses }}
                <template v-if="dl2Stats.proxy_cache">
                  · 片头片尾快缓 {{ dl2Stats.proxy_cache.hits }} 命中 / {{ formatBytes(dl2Stats.proxy_cache.used_bytes) }}
                </template>
                <template v-if="dl2Stats.p95_ms !== null"> · p95 {{ dl2Stats.p95_ms }} ms</template>
              </span>
            </div>

            <!-- UNI-INV-2 老版本历史配置 < 8 盘防藏死恢复条 -->
            <div
              v-if="hasLegacyPartialDl2Drives"
              data-testid="legacy-partial-dl2-drives-banner"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
            >
              <span>
                检测到历史旧配置仅勾选了 {{ form.dl2_strm_drives.length }}/{{ DL2_DRIVE_OPTIONS.length }} 个原生 <code>/dl2/</code> 网盘，建议恢复全 8 盘原生支持。
              </span>
              <Button
                size="sm"
                class="h-7 shrink-0 px-2.5 text-[11px]"
                :disabled="!canWrite || savingDl302"
                @click="restoreAllDl2StrmDrives"
              >
                一键恢复全 8 盘原生 /dl2/
              </Button>
            </div>

            <!-- 只读「已接入网盘播放引擎」徽章条 + 折叠查看全部 8 盘支持矩阵 -->
            <div class="space-y-2 rounded-xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.2)] p-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-medium text-[hsl(var(--foreground))]">
                  已接入网盘播放引擎（{{ connectedDriveOptions.length }} 个已启用网盘）
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                  @click="fullMatrixExpanded = !fullMatrixExpanded"
                >
                  {{ fullMatrixExpanded ? '收起全部 8 盘支持矩阵' : '查看全部 8 盘原生支持矩阵' }}
                  <ChevronDown v-if="fullMatrixExpanded" class="h-3.5 w-3.5" />
                  <ChevronRight v-else class="h-3.5 w-3.5" />
                </button>
              </div>
              <div v-if="connectedDriveOptions.length" class="flex flex-wrap gap-1.5">
                <span
                  v-for="opt in connectedDriveOptions"
                  :key="opt.driveType"
                  class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--card))] px-2.5 py-1 text-[11px]"
                >
                  <span class="font-medium text-[hsl(var(--foreground))]">{{ getDriveTypeLabel(opt.driveType) }}</span>
                  <span class="rounded px-1.5 py-0.5 text-[10px] font-medium" :class="driveModeBadge(opt).toneClass">
                    {{ driveModeBadge(opt).label }}
                  </span>
                </span>
              </div>
              <p v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
                暂未启用支持 <code>/dl2/</code> 的网盘账号；接入 115 / 天翼 / 移动 / 123 / 阿里 / 夸克 / UC / 光鸭后自动生效。
              </p>

              <div v-if="fullMatrixExpanded" class="grid gap-2 pt-2 border-t border-[hsl(var(--border)/0.65)] sm:grid-cols-2">
                <div
                  v-for="opt in DL2_DRIVE_OPTIONS"
                  :key="opt.driveType"
                  class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--card)/0.75)] p-2 text-xs"
                >
                  <div class="flex items-center justify-between gap-1 font-medium text-[hsl(var(--foreground))]">
                    <span>{{ opt.label }}</span>
                    <span class="rounded px-1.5 py-0.5 text-[10px] font-medium" :class="driveModeBadge(opt).toneClass">
                      {{ driveModeBadge(opt).label }}
                    </span>
                  </div>
                  <p class="mt-0.5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">{{ opt.note }}</p>
                </div>
              </div>
            </div>

            <!-- 播放直链访问 Token（挪入左栏卡 A 底部，平衡双栏高度且单盘模式永不丢失） -->
            <div
              data-testid="dl2-url-token-card"
              class="space-y-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 px-3 py-3"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <div class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
                  <KeyRound class="h-3.5 w-3.5 text-amber-500" />
                  <span>播放直链访问 Token（可选防盗链安全锁）</span>
                </div>
                <span
                  class="rounded-full px-2 py-0.5 text-[10px] font-medium"
                  :class="
                    form.dl2_url_token.trim()
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                      : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                  "
                >
                  {{ form.dl2_url_token.trim() ? '已配置（保存后对 /dl2/ 与 /dl/ 生效）' : '未启用（留空不鉴权）' }}
                </span>
              </div>

              <div class="flex flex-wrap items-center gap-2">
                <div class="relative min-w-[200px] flex-1">
                  <Input
                    v-model="form.dl2_url_token"
                    :type="showDl2UrlToken ? 'text' : 'password'"
                    autocomplete="off"
                    placeholder="留空 = 关闭鉴权；填写 4–128 位字母/数字/-/_/. 即可开启"
                    :disabled="!canWrite"
                    class="pr-9 font-mono text-xs"
                  />
                  <button
                    type="button"
                    class="absolute right-2 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                    :title="showDl2UrlToken ? '隐藏 Token' : '显示 Token'"
                    @click="showDl2UrlToken = !showDl2UrlToken"
                  >
                    <EyeOff v-if="showDl2UrlToken" class="h-3.5 w-3.5" />
                    <Eye v-else class="h-3.5 w-3.5" />
                  </button>
                </div>
                <Button type="button" variant="outline" size="sm" :disabled="!canWrite" @click="generateDl2UrlToken">
                  <RefreshCw class="mr-1 h-3.5 w-3.5" />
                  一键生成
                </Button>
                <Button v-if="form.dl2_url_token.trim()" type="button" variant="outline" size="sm" @click="copyDl2UrlToken">
                  <Copy class="mr-1 h-3.5 w-3.5" />
                  复制
                </Button>
                <Button
                  v-if="form.dl2_url_token.trim()"
                  type="button"
                  variant="outline"
                  size="sm"
                  :disabled="!canWrite"
                  @click="form.dl2_url_token = ''"
                >
                  <Trash2 class="mr-1 h-3.5 w-3.5" />
                  清空关闭
                </Button>
              </div>
              <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                公网 / DDNS 场景推荐开启（自动写入 <code>.strm</code> 零感知）；局域网或 Tailscale 可留空关闭。修改保存后支持一键后台 0 风控更新存量 <code>.strm</code>。
              </p>
            </div>
          </div>

          <template #footer>
            <div class="space-y-3 w-full">
              <div class="flex flex-wrap items-center gap-2">
                <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
                  <Save class="mr-1 h-4 w-4" />
                  {{ savingDl302 ? '保存中...' : '保存 302 路由设置' }}
                </Button>
                <Button variant="outline" size="sm" :disabled="dl2Warming" @click="handleWarmupDl2">
                  <RefreshCw class="mr-1 h-4 w-4" :class="{ 'animate-spin': dl2Warming }" />
                  {{ dl2Warming ? '预热中...' : '预热 /dl2 适配器' }}
                </Button>
              </div>

              <div
                v-if="pendingStrmRewriteHint"
                class="flex flex-wrap items-center justify-between gap-2.5 rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-xs text-amber-800 dark:text-amber-200"
              >
                <div class="min-w-0 flex-1 leading-relaxed">
                  <Sparkles class="mr-1 inline h-3.5 w-3.5 text-amber-500" />
                  {{ pendingStrmRewriteHint.reason }}
                </div>
                <div class="flex shrink-0 items-center gap-1.5">
                  <Button
                    size="sm"
                    class="h-7.5 text-xs"
                    :disabled="!canWrite || strmSyncing"
                    @click="handleQuickRewriteExistingStrm"
                  >
                    <RefreshCw class="mr-1 h-3.5 w-3.5" :class="{ 'animate-spin': strmSyncing }" />
                    立即更新存量 .strm
                  </Button>
                  <Button size="sm" variant="ghost" class="h-7.5 px-2 text-xs" @click="dismissStrmRewriteHint">
                    <X class="h-3.5 w-3.5" />
                  </Button>
                </div>
              </div>

              <div
                v-if="strmSyncJob && (!strmSyncJob.finished || strmSyncJob.result)"
                class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-3.5 py-2.5 text-xs space-y-1.5"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <span class="font-medium text-[hsl(var(--foreground))]">
                    {{
                      !strmSyncJob.finished
                        ? `后台更新存量 .strm 进行中（${strmSyncJob.stage || '同步中'}）`
                        : strmSyncJob.status === 'success'
                          ? '存量 .strm 更新已完成'
                          : `存量 .strm 任务状态：${strmSyncJob.status}`
                    }}
                  </span>
                  <div class="flex items-center gap-2">
                    <span v-if="!strmSyncJob.finished" class="tabular-nums text-[hsl(var(--muted-foreground))]">
                      <template v-if="strmSyncJob.write_total > 0">
                        {{ strmSyncJob.write_done }} / {{ strmSyncJob.write_total }} ·
                      </template>
                      {{ Math.max(0, Math.min(100, Math.round(strmSyncJob.percent || 0))) }}%
                    </span>
                    <Button
                      v-if="!strmSyncJob.finished && canWrite"
                      size="sm"
                      variant="outline"
                      class="h-6.5 px-2 text-[11px]"
                      :disabled="strmPausing"
                      @click="handlePauseStrmSync"
                    >
                      <Pause class="mr-1 h-3 w-3" />
                      {{ strmPausing ? '暂停中...' : '安全暂停' }}
                    </Button>
                  </div>
                </div>
                <div v-if="!strmSyncJob.finished" class="h-1.5 w-full overflow-hidden rounded-full bg-[hsl(var(--muted))]">
                  <div
                    class="h-full rounded-full bg-[hsl(var(--primary))] transition-all duration-300"
                    :style="{ width: `${Math.max(4, Math.min(100, Math.round(strmSyncJob.percent || 0)))}%` }"
                  />
                </div>
                <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                  <template v-if="strmSyncJob.finished && strmSyncJob.result">
                    新增 {{ strmSyncJob.result.added ?? 0 }} · 更新 {{ strmSyncJob.result.updated ?? 0 }} · 未变 {{ strmSyncJob.result.unchanged ?? 0 }}（未删除 NFO/海报与播放记录）
                  </template>
                  <template v-else>
                    {{ strmSyncJob.message || '正在后台原地覆写 .strm 链接，可随时切页或关闭浏览器，返回自动续接进度。' }}
                  </template>
                </p>
              </div>
            </div>
          </template>
        </SettingCard>

        <!-- 卡 B：播放加速与首播秒开 -->
        <SettingCard
          title="播放加速与首播秒开（片头缓存 / MediaInfo 预探测）"
          description="预缓每部影片前几 MB 并自动增量预探测新入库 STRM 的 MediaInfo，让 Emby / Jellyfin / Infuse 首次点击即秒开"
          :icon="Zap"
        >
          <div
            v-if="accelStats?.stats_source === 'unreachable'"
            class="space-y-1.5 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-xs text-amber-800 dark:text-amber-200"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span class="inline-flex items-center gap-1.5 font-medium">
                <span class="rounded-full bg-amber-500/20 px-2 py-0.5 text-[11px] font-semibold">高速播放引擎暂不可达（降级）</span>
                <span>暂无法采集实时片头缓存与 :8097 指标</span>
              </span>
            </div>
            <p v-if="accelStats.stats_error" class="break-all font-mono text-[11px] opacity-90">
              原因：{{ accelStats.stats_error }}
            </p>
          </div>
          <div
            v-else
            class="space-y-2 rounded-lg bg-emerald-500/10 border border-emerald-500/30 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300"
          >
            <div class="flex flex-wrap items-center justify-between gap-2">
              <span>高速播放引擎 /dl2/ 零缓冲直通 + 8 MiB 窗口流代 + 连接池已激活</span>
              <span v-if="accelStats" class="tabular-nums">
                片头缓存：{{ accelStats.files ?? 0 }} 个文件 / {{ formatBytes(accelStats.total_bytes ?? 0) }} · 命中 {{ accelStats.hits ?? 0 }} / 未中 {{ accelStats.misses ?? 0 }}（命中率 {{ ((accelStats.hit_rate ?? 0) * 100).toFixed(1) }}%）
              </span>
            </div>
            <div
              v-if="accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics"
              class="flex flex-wrap items-center justify-between gap-2 border-t border-emerald-500/20 pt-1.5 text-[11px] tabular-nums"
            >
              <span class="font-medium">:8097 反代运行指标</span>
              <span>
                302 命中 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.hijack_302_hits ?? 0 }}
                · PlaybackInfo 改写 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.playbackinfo_rewrites ?? 0 }}
                · 内网旁路 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.intranet_bypasses ?? 0 }}
                <template v-if="((accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.hijack_fallbacks ?? 0) > 0">
                  · 回退 {{ (accelStats?.reverse_proxy_metrics || reverseProxyStatus?.metrics)?.hijack_fallbacks }}
                </template>
              </span>
            </div>
          </div>

          <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
            <div class="min-w-0">
              <div class="text-sm font-medium">启用片头首段缓存</div>
              <p class="mt-1 text-xs text-[hsl(var(--muted-foreground))]">按 (网盘, fid, 文件大小) 绑定缓存每部影片开头片段，配合夸克/UC/光鸭窗口流代与下集预取加速首帧，容量按 LRU 自动淘汰。</p>
            </div>
            <ToggleSwitch v-model="accelForm.head_cache_enabled" :disabled="!canWrite" />
          </div>

          <div class="grid grid-cols-1 gap-4 sm:grid-cols-3">
            <div>
              <label class="mb-1.5 block text-xs font-medium">单文件片头大小 (MB, 2-64)</label>
              <Input v-model.number="accelForm.head_cache_mb_per_file" type="number" min="2" max="64" :disabled="!canWrite" />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium">总缓存上限 (MB, 64-8192)</label>
              <Input v-model.number="accelForm.head_cache_max_total_mb" type="number" min="64" max="8192" :disabled="!canWrite" />
            </div>
            <div>
              <label class="mb-1.5 block text-xs font-medium">预读并发分片数 (1-4)</label>
              <Input v-model.number="accelForm.prefetch_chunks" type="number" min="1" max="4" :disabled="!canWrite" />
            </div>
          </div>

          <div class="flex flex-wrap items-center gap-2 pt-1">
            <Button size="sm" variant="outline" @click="loadAccelStats()">刷新统计</Button>
            <Button v-if="canWrite" size="sm" variant="outline" @click="handleClearHeadCache">清空片头缓存</Button>
          </div>

          <div class="mt-4 space-y-3 border-t border-[hsl(var(--border))] pt-4">
            <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/40 p-3">
              <div class="min-w-0">
                <div class="text-sm font-medium text-[hsl(var(--foreground))]">新入库自动 MediaInfo 预探测（Emby / Jellyfin）</div>
                <p class="mt-1 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  新增小批量 <code class="rounded bg-[hsl(var(--muted))] px-1">.strm</code> 刷新入库后，后台低优先级串行预热音视频轨与时长信息，消除全平台客户端首次点击“转圈 3–15 秒”或全库扫描风暴。
                </p>
              </div>
              <ToggleSwitch v-model="firstPlayForm.mediainfo_preprobe_enabled" :disabled="!canWrite || !firstPlayLoaded" />
            </div>

            <div class="flex items-start justify-between gap-4 rounded-lg bg-[hsl(var(--muted))]/25 px-3 py-2.5">
              <div class="min-w-0">
                <div class="text-xs font-medium text-[hsl(var(--foreground))]">顺手落盘 <code class="rounded bg-[hsl(var(--muted))] px-1">*-mediainfo.json</code> 侧车</div>
                <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                  预探测成功后零额外网盘流量直接回写同目录侧车 JSON，重建 Emby/Jellyfin 媒体库或跨端迁移时可秒级恢复编码信息。
                </p>
              </div>
              <ToggleSwitch v-model="firstPlayForm.write_sidecar_json" :disabled="!canWrite || !firstPlayLoaded" />
            </div>

            <details class="rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--muted))]/20 px-3 py-2">
              <summary class="cursor-pointer select-none text-xs font-medium text-[hsl(var(--foreground))]">
                风控护栏高级参数（触发上限 / 单批配额 / 延迟与盘间隔）
              </summary>
              <div class="mt-3 grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单次触发上限（≤N 条变更，1-500）</label>
                  <Input v-model.number="firstPlayForm.max_changed_strm_trigger" type="number" min="1" max="500" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">单批最多预探测条数（1-30）</label>
                  <Input v-model.number="firstPlayForm.max_batch_items" type="number" min="1" max="30" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">入库后延迟等待秒数（0-120）</label>
                  <Input v-model.number="firstPlayForm.delay_seconds" type="number" min="0" max="120" step="1" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">115 盘串行间隔秒数（3-30）</label>
                  <Input v-model.number="firstPlayForm.interval_115_seconds" type="number" min="3" max="30" step="0.5" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
                <div>
                  <label class="mb-1 block text-[11px] font-medium text-[hsl(var(--muted-foreground))]">其他网盘串行间隔秒数（2-30）</label>
                  <Input v-model.number="firstPlayForm.interval_other_seconds" type="number" min="2" max="30" step="0.5" :disabled="!canWrite || !firstPlayLoaded" class="h-8 text-xs" />
                </div>
              </div>
              <p class="mt-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                当单次新增/更新超过触发上限（如首次全量建库）时自动跳过预探测以保护网盘账号；运行期间严格单并发避让前台播放。
              </p>
            </details>
          </div>

          <template #footer>
            <div class="flex flex-wrap items-center gap-2">
              <Button
                size="sm"
                :disabled="!canWrite || (!accelLoaded && !firstPlayServerSnapshot) || savingAccelAndFirstPlay"
                @click="handleSaveAccelAndFirstPlay"
              >
                <Save class="mr-1 h-4 w-4" />
                {{ savingAccelAndFirstPlay ? '保存中...' : '保存加速与首播配置' }}
              </Button>
            </div>
          </template>
        </SettingCard>
      </div>

      <!-- 右栏（5 列）：卡 C（单盘精简摘要 / 多盘完整选路）+ 卡 D（<Dl2PlaybackProbeCard /> 100% 独立常驻不折） -->
      <div class="space-y-5 xl:col-span-5">
        <!-- 卡 C（单盘极简态） -->
        <SettingCard
          v-if="showCompactSingleRoutingCard"
          data-testid="single-drive-routing-summary"
          title="单盘极速直连模式（已就绪）"
          description="当前仅有 1 个在线网盘账号，自动走最优直连解析，无需手工调配多号均衡参数"
          :icon="Activity"
        >
          <div class="space-y-3 text-xs">
            <div
              v-if="topology.singleStorageAccount.value"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-500/30 bg-emerald-500/[0.06] px-3 py-2.5"
            >
              <div class="min-w-0">
                <div class="flex items-center gap-1.5 font-semibold text-[hsl(var(--foreground))]">
                  <span>{{ topology.singleStorageAccount.value.name }}</span>
                  <span class="rounded bg-[hsl(var(--background))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                    {{ getDriveTypeLabel(topology.singleStorageAccount.value.drive_type) }}
                  </span>
                </div>
                <div class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))] tabular-nums">
                  <template v-if="singleAccountRoutingItem">
                    健康分 <b class="text-emerald-600 dark:text-emerald-400">{{ singleAccountRoutingItem.health_score }}</b>
                    · 选中 {{ singleAccountRoutingItem.selected_count }} / 成功 {{ singleAccountRoutingItem.success_count }}
                    <template v-if="singleAccountRoutingItem.avg_resolve_ms !== null">
                      · 均耗时 {{ singleAccountRoutingItem.avg_resolve_ms }} ms
                    </template>
                  </template>
                  <template v-else>
                    当前运行态：{{ topology.singleStorageAccount.value.runtime_status === 'active' ? '在线正常' : '就绪' }}
                  </template>
                </div>
              </div>
              <span class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10.5px] font-semibold text-emerald-700 dark:text-emerald-300">
                极速直连
              </span>
            </div>

            <div class="flex flex-wrap items-center gap-2">
              <Button size="sm" variant="outline" class="h-8 text-xs" @click="router.push('/drives')">
                <Plus class="mr-1 h-3.5 w-3.5" />
                添加同盘子号防限速 / 添加跨盘备源
              </Button>
              <Button
                size="sm"
                variant="ghost"
                class="h-8 text-xs text-[hsl(var(--muted-foreground))]"
                data-testid="expand-advanced-routing-btn"
                @click="routingAdvancedExpanded = true"
              >
                展开高级选路参数
              </Button>
            </div>
          </div>
        </SettingCard>

        <!-- 卡 C（多盘完整态 / 含非默认配置自动展开态） -->
        <SettingCard
          v-else
          data-testid="multi-drive-routing-card"
          title="多账号播放选路与负载均衡"
          description="同一网盘配置多个账号时控制 /dl2/ 播放解析的账号分配、缓存命中优先与自动故障切换（各账号播放权重可在「网盘账号 → 编辑」调整）"
          :icon="Activity"
        >
          <template v-if="topology.isReady.value && topology.mode.value === 'single' && !hasNonDefaultRoutingConfig" #actions>
            <Button size="sm" variant="ghost" class="h-7 px-2 text-xs" @click="routingAdvancedExpanded = false">
              收起为单盘视图
            </Button>
          </template>
          <div class="space-y-4">
            <div
              v-if="topology.isReady.value && topology.mode.value === 'single' && hasNonDefaultRoutingConfig"
              class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-800 dark:text-amber-200"
            >
              检测到当前包含自定义选路或单号限流/权重配置，已自动为您展开高级选路面板防藏死。
            </div>

            <div class="grid gap-2.5 sm:grid-cols-2">
              <button
                v-for="opt in DL2_ROUTE_STRATEGY_OPTIONS"
                :key="opt.value"
                type="button"
                :disabled="!canWrite"
                class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed"
                :class="
                  form.dl2_route_strategy === opt.value
                    ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 ring-1 ring-[hsl(var(--primary))]/40'
                    : 'border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 hover:bg-[hsl(var(--muted))]/55'
                "
                @click="form.dl2_route_strategy = opt.value"
              >
                <div class="flex w-full items-center justify-between gap-1.5">
                  <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.label }}</span>
                  <span
                    class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                    :class="
                      form.dl2_route_strategy === opt.value
                        ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]'
                        : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                    "
                  >
                    {{ opt.badge }}
                  </span>
                </div>
                <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
              </button>
            </div>

            <!-- v3.1.0: 主/子号全局默认策略 + 粘性粒度 + 临时转存等待超时（目录缓存精准命中优先已内置默认开启） -->
            <div class="space-y-3 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/25 p-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="text-xs font-semibold text-[hsl(var(--foreground))]">主 / 子号分流策略与会话粘性粒度</span>
                <span class="text-[10px] text-[hsl(var(--muted-foreground))]">变更保存后 &lt;10ms 同步高速播放引擎</span>
              </div>
              <div class="grid gap-2.5 sm:grid-cols-3">
                <label class="block space-y-1">
                  <span class="text-[11px] text-[hsl(var(--muted-foreground))]">主号默认播放策略</span>
                  <select
                    v-model="form.dl2_default_master_policy"
                    :disabled="!canWrite"
                    class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                  >
                    <option value="master_fallback_only">子号优先、主号兜底</option>
                    <option value="master_storage_only">仅存片、严禁播主号</option>
                    <option value="master_active">主子并行分流</option>
                  </select>
                </label>
                <label class="block space-y-1">
                  <span class="text-[11px] text-[hsl(var(--muted-foreground))]">同客户端粘性粒度</span>
                  <select
                    v-model="form.dl2_sticky_scope"
                    :disabled="!canWrite"
                    class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                  >
                    <option value="auto">自动（按访问 IP 固定子号）</option>
                    <option value="client_ip">按访问 IP 固定子号</option>
                    <option value="client_ip_path">按访问 IP + 路径分片</option>
                    <option value="device_id">按播放器设备固定子号</option>
                  </select>
                </label>
                <label class="block space-y-1">
                  <span class="text-[11px] text-[hsl(var(--muted-foreground))]">临时转存等待超时 (3–30 秒)</span>
                  <Input
                    v-model.number="form.dl2_jit_timeout_sec"
                    type="number"
                    min="3"
                    max="30"
                    :disabled="!canWrite"
                    class="h-8 text-xs"
                  />
                </label>
              </div>
            </div>

            <!-- v3.1.0: 主/子号分流拓扑与 JIT 运行指标 -->
            <div
              v-if="dl2Stats?.multi_account && (dl2Stats.multi_account.pools?.length || (dl2Stats.multi_account.total_active_replicas ?? 0) > 0)"
              class="space-y-2 rounded-lg border border-[hsl(var(--primary)/0.3)] bg-[hsl(var(--primary)/0.05)] p-3 text-xs"
            >
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="font-semibold text-[hsl(var(--foreground))]">
                  主 / 子号分流拓扑（{{ dl2Stats.multi_account.master_count ?? dl2Stats.multi_account.pools.length }} 主号 · {{ dl2Stats.multi_account.sub_player_count ?? 0 }} 子号）
                </span>
                <span class="tabular-nums text-[11px] text-[hsl(var(--muted-foreground))]">
                  副本 {{ dl2Stats.multi_account.total_active_replicas ?? 0 }} · JIT 命中 {{
                    (dl2Stats.multi_account.jit?.replica_hits ?? 0)
                    + (dl2Stats.multi_account.jit?.jit_rapid_hits ?? 0)
                    + (dl2Stats.multi_account.jit?.jit_share_hits ?? 0)
                    + (dl2Stats.multi_account.jit?.jit_family_hits ?? 0)
                  }} · 分享池 {{ dl2Stats.multi_account.share_pool?.active_temp_shares ?? 0 }}
                </span>
              </div>
              <div class="space-y-1.5">
                <div
                  v-for="m in dl2Stats.multi_account.pools"
                  :key="m.account_id"
                  class="rounded-md border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--card))] px-2.5 py-2"
                >
                  <div class="flex flex-wrap items-center justify-between gap-1.5">
                    <div class="flex items-center gap-1.5">
                      <span class="font-semibold text-[hsl(var(--foreground))]">{{ m.name }}</span>
                      <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ normalizeDriveLabel(m.drive_type) }}</span>
                    </div>
                    <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                      {{
                        m.master_playback_policy === 'master_storage_only'
                          ? '仅存片禁播'
                          : m.master_playback_policy === 'master_active'
                            ? '主子并行'
                            : '子号优先兜底'
                      }}
                    </span>
                  </div>
                  <div v-if="m.sub_players.length" class="mt-1.5 flex flex-wrap gap-1.5">
                    <span
                      v-for="sub in m.sub_players"
                      :key="sub.account_id"
                      class="inline-flex items-center gap-1 rounded border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.35)] px-2 py-0.5 text-[10px] tabular-nums"
                    >
                      <span>{{ sub.name }}</span>
                      <span class="text-[hsl(var(--muted-foreground))]">({{ sub.active_replicas }} 副本 / {{ formatBytes(sub.used_bytes) }})</span>
                    </span>
                  </div>
                  <div v-else class="mt-1 text-[10px] text-[hsl(var(--muted-foreground))]">暂未绑定播放子号</div>
                </div>
              </div>
            </div>

            <!-- 实时账号路由健康遥测 -->
            <div v-if="dl2Stats?.routing?.accounts?.length" class="space-y-2">
              <div class="flex items-center justify-between gap-2 text-xs">
                <span class="font-medium text-[hsl(var(--foreground))]">
                  实时账号路由状态（{{ dl2Stats.routing.accounts.length }} 个已启用账号 · 故障切换 {{ dl2Stats.failover_switches ?? 0 }} 次）
                </span>
                <button
                  type="button"
                  class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                  @click="router.push('/drives')"
                >
                  去调整账号权重
                </button>
              </div>
              <div class="max-h-[380px] overflow-auto rounded-lg border border-[hsl(var(--border))]">
                <table class="w-full min-w-[640px] text-left text-xs">
                  <thead class="sticky top-0 z-10 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted))] text-[11px] text-[hsl(var(--muted-foreground))]">
                    <tr>
                      <th class="px-2.5 py-2 font-medium">账号 / 网盘</th>
                      <th class="px-2 py-2 font-medium text-right">权重</th>
                      <th class="px-2 py-2 font-medium text-right">健康分</th>
                      <th class="px-2 py-2 font-medium text-right">选中 / 成功</th>
                      <th class="px-2 py-2 font-medium text-right">均耗时</th>
                      <th class="px-2.5 py-2 font-medium">状态</th>
                    </tr>
                  </thead>
                  <tbody class="divide-y divide-[hsl(var(--border))]">
                    <tr v-for="acc in dl2Stats.routing.accounts" :key="acc.account_id" class="hover:bg-[hsl(var(--muted))]/25">
                      <td class="px-2.5 py-1.5">
                        <div class="flex items-center gap-1.5">
                          <span class="font-medium text-[hsl(var(--foreground))]">{{ acc.account_name || `#${acc.account_id}` }}</span>
                          <span class="rounded bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ normalizeDriveLabel(acc.drive_key) }}</span>
                        </div>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums">
                        <span
                          v-if="acc.weight === 0"
                          class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                        >
                          仅兜底 (0)
                        </span>
                        <span v-else class="font-medium text-[hsl(var(--foreground))]">{{ acc.weight }}</span>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums">
                        <span
                          class="font-semibold"
                          :class="
                            acc.health_score >= 80
                              ? 'text-emerald-600 dark:text-emerald-400'
                              : acc.health_score >= 50
                                ? 'text-amber-600 dark:text-amber-400'
                                : 'text-red-500'
                          "
                        >
                          {{ acc.health_score }}
                        </span>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums text-[hsl(var(--muted-foreground))]">
                        {{ acc.selected_count }} / {{ acc.success_count }}
                        <span v-if="acc.failover_in_count > 0" class="text-[10px] text-sky-600 dark:text-sky-400">(接管 {{ acc.failover_in_count }})</span>
                      </td>
                      <td class="px-2 py-1.5 text-right tabular-nums text-[hsl(var(--muted-foreground))]">
                        {{ acc.avg_resolve_ms !== null ? `${acc.avg_resolve_ms} ms` : '-' }}
                      </td>
                      <td class="px-2.5 py-1.5">
                        <div class="flex flex-wrap items-center gap-1">
                          <span
                            v-if="acc.in_cooldown"
                            class="rounded bg-red-500/15 px-1.5 py-0.5 text-[10px] font-medium text-red-600 dark:text-red-400"
                            :title="acc.last_error || ''"
                          >
                            冷却 {{ acc.cooldown_remaining_s }}s
                          </span>
                          <span
                            v-if="acc.vip_limited"
                            class="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                            :title="acc.last_error || ''"
                          >
                            非会员大文件降权 {{ acc.vip_limited_remaining_s }}s
                          </span>
                          <span
                            v-if="!acc.in_cooldown && !acc.vip_limited"
                            class="rounded bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                          >
                            正常
                          </span>
                          <span
                            v-if="acc.error_rate > 0"
                            class="text-[10px] text-amber-600 dark:text-amber-400"
                            :title="acc.last_error || ''"
                          >
                            错误率 {{ Math.round(acc.error_rate * 100) }}%
                          </span>
                        </div>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
            </div>
          </div>
          <template #footer>
            <div class="flex flex-wrap items-center gap-2">
              <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
                <Save class="mr-1 h-4 w-4" />
                {{ savingDl302 ? '保存中...' : '保存 302 路由设置' }}
              </Button>
              <Button size="sm" variant="outline" @click="loadDl2Stats">
                <RefreshCw class="mr-1 h-3.5 w-3.5" />
                刷新路由指标
              </Button>
            </div>
          </template>
        </SettingCard>

        <!-- 卡 D：100% 独立常驻右栏不折叠，单盘/多盘均保证 ?focus=probe 可达 -->
        <Dl2PlaybackProbeCard />
      </div>
    </div>
  </div>
</template>
