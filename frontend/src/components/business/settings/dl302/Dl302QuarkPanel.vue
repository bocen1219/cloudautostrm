<script setup lang="ts">
import { computed, ref } from 'vue'
import { Button } from '@/components/ui/button'
import { SettingCard } from '@/components/ui/setting-card'
import { Save, BookOpen, ChevronDown, ChevronRight, Sparkles, CheckCircle2, AlertTriangle, Info, Route } from 'lucide-vue-next'
import { useDriveTopologyMode } from '@/composables/useDriveTopologyMode'
import { useDl302Context } from './useDl302State'

const PAN123_TRANSPORT_OPTIONS: ReadonlyArray<{
  value: 'redirect' | 'wan_proxy' | 'proxy'
  label: string
  badge: string
  desc: string
}> = [
  {
    value: 'wan_proxy',
    label: '仅外网服务端中转（默认推荐）',
    badge: '异地抗 403',
    desc: '内网保持 302 直连（账号配独立代理时自动穿透），外网走服务端单跳流代（自动补齐来源校验与服务端出口 IP，有效规避异地播放 403 或加载失败）',
  },
  {
    value: 'redirect',
    label: '302 直连',
    badge: '零带宽',
    desc: '客户端直连 123 CDN，零服务器带宽；仅同城 / 纯内网 / 开放平台按需手动切换',
  },
  {
    value: 'proxy',
    label: '全局服务端中转',
    badge: '强兼容',
    desc: '内外网统一走服务端单跳流代并复用片头缓存，彻底规避 123 防盗链与跨 IP 403',
  },
]

const GUANGYA_TRANSPORT_OPTIONS: ReadonlyArray<{
  value: 'auto' | 'redirect' | 'proxy'
  label: string
  badge: string
  desc: string
}> = [
  {
    value: 'auto',
    label: '智能分流（默认推荐）',
    badge: '302 + 防限速',
    desc: '未限速直链直接真 302 跳转（零服务器流量），检测到 ms=1024 限速或配置独立代理时自动切 8 MiB 流代绕限速',
  },
  {
    value: 'redirect',
    label: '始终真 302 直连',
    badge: '小带宽 VPS 省流',
    desc: '无论是否带 ms=1024 标记均直接 302 跳转至光鸭 CDN，不经宿主机流量，适合 30M 小带宽 VPS 与禁止代理的 WebDAV 子账号',
  },
  {
    value: 'proxy',
    label: '全局 8 MiB 流式反代',
    badge: '强制绕限速',
    desc: '统一经服务端 8 MiB 分片窗口 + 片头内存快缓流式透传，适合宽带充裕宿主机突破单连接限速',
  },
]

const {
  props,
  canWrite,
  configLoaded,
  showQuarkCompareTable,
  policySubTab,
  QUARK_PRESETS,
  QUARK_PLAY_MODE_GUIDES,
  QUARK_API_GUIDES,
  QUARK_TRANSPORT_GUIDES,
  applyQuarkPreset,
  quarkComboDiagnostics,
  form,
  savingDl302,
  saveDl302,
} = useDl302Context()

const PAN123_EPHEMERAL_MODE_OPTIONS: ReadonlyArray<{
  value: 'auto_on_50006' | 'always' | 'off'
  label: string
  badge: string
  desc: string
}> = [
  {
    value: 'auto_on_50006',
    label: '遇 50006 自动兜底（推荐）',
    badge: '默认智能',
    desc: '正常播放零额外请求；一旦 123 节点返回 403（50006 风控），自动秒传临时副本至独立隐藏目录并解出边缘直链',
  },
  {
    value: 'always',
    label: '始终使用临时副本',
    badge: '兼容纯 302',
    desc: '每次签链均走同号零流量秒传副本（15 分钟内复用、2 小时后自动回收），适合纯 302 直连频繁遇 50006 的 VPS',
  },
  {
    value: 'off',
    label: '关闭',
    badge: '直签原文件',
    desc: '仅直接签发原文件直链，不创建任何临时播放副本',
  },
]

const topology = useDriveTopologyMode()
const pan123ExpandedManual = ref(false)
const guangyaExpandedManual = ref(false)
const quarkExpandedManual = ref(false)

const pan123Expanded = computed(
  () =>
    !topology.isReady.value ||
    topology.has123Account.value ||
    form.pan123_transport !== 'wan_proxy' ||
    (form.pan123_ephemeral_play_mode || 'auto_on_50006') !== 'auto_on_50006' ||
    pan123ExpandedManual.value,
)

const guangyaExpanded = computed(
  () => !topology.isReady.value || Boolean(topology.hasGuangyaAccount?.value) || form.guangya_transport !== 'auto' || guangyaExpandedManual.value,
)

const hasNonDefaultQuarkConfig = computed(
  () =>
    form.quark_play_mode !== 'download' ||
    form.quark_download_api !== 'auto' ||
    form.quark_intranet_transport !== 'auto' ||
    form.quark_lan_default_quality !== '4k' ||
    form.quark_wan_default_quality !== 'super' ||
    form.quark_streaming_fallback !== 'fallback_raw' ||
    form.quark_m3u8_policy !== 'auto',
)

const quarkExpanded = computed(
  () => !topology.isReady.value || topology.hasQuarkAccount.value || hasNonDefaultQuarkConfig.value || quarkExpandedManual.value,
)
</script>

<template>
  <!-- 子区 2：网盘专属策略（统一承接 123 播放传输策略与夸克转码/防限速策略，按已接入网盘动态展开） -->
  <div v-show="props.mode !== 'policy' || policySubTab === 'quark'" class="space-y-5">
    <!-- 卡片 1：123 云盘播放传输策略 -->
    <SettingCard
      v-if="pan123Expanded"
      data-testid="drive-policy-123-card"
      title="123 云盘播放传输策略"
      description="对 /dl2/123/、:8097 透明反代与 /dav/ 统一生效；按网络环境选择直连或服务端单跳流代"
      :icon="Route"
    >
      <div class="grid gap-2.5 sm:grid-cols-3">
        <button
          v-for="opt in PAN123_TRANSPORT_OPTIONS"
          :key="opt.value"
          type="button"
          :disabled="!canWrite"
          class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed"
          :class="
            form.pan123_transport === opt.value
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 ring-1 ring-[hsl(var(--primary)/0.3)]'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))]/70 hover:bg-[hsl(var(--muted))]/50'
          "
          @click="form.pan123_transport = opt.value"
        >
          <div class="flex w-full flex-wrap items-center justify-between gap-1">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.label }}</span>
            <span
              class="rounded px-1.5 py-0.5 text-[10px] font-medium"
              :class="
                form.pan123_transport === opt.value
                  ? 'bg-[hsl(var(--primary))]/20 text-[hsl(var(--primary))]'
                  : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
              "
            >
              {{ opt.badge }}
            </span>
          </div>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
        </button>
      </div>
      <div class="mt-4 space-y-2 border-t border-[hsl(var(--border)/0.7)] pt-3.5">
        <div class="flex flex-wrap items-center justify-between gap-1">
          <span class="text-xs font-semibold text-[hsl(var(--foreground))]">123 播放防 50006 临时副本策略</span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">独立隐藏目录自动排除扫盘，延迟自动回收</span>
        </div>
        <div class="grid gap-2.5 sm:grid-cols-3">
          <button
            v-for="opt in PAN123_EPHEMERAL_MODE_OPTIONS"
            :key="opt.value"
            type="button"
            :disabled="!canWrite"
            class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed"
            :class="
              form.pan123_ephemeral_play_mode === opt.value
                ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 ring-1 ring-[hsl(var(--primary)/0.3)]'
                : 'border-[hsl(var(--border))] bg-[hsl(var(--card))]/70 hover:bg-[hsl(var(--muted))]/50'
            "
            @click="form.pan123_ephemeral_play_mode = opt.value"
          >
            <div class="flex w-full flex-wrap items-center justify-between gap-1">
              <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.label }}</span>
              <span
                class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                :class="
                  form.pan123_ephemeral_play_mode === opt.value
                    ? 'bg-[hsl(var(--primary))]/20 text-[hsl(var(--primary))]'
                    : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                "
              >
                {{ opt.badge }}
              </span>
            </div>
            <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
          </button>
        </div>
      </div>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
          <Save class="mr-1 h-4 w-4" />
          {{ savingDl302 ? '保存中...' : '保存 123 传输策略' }}
        </Button>
      </template>
    </SettingCard>

    <div
      v-else
      data-testid="drive-policy-123-collapsed"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="pan123ExpandedManual = true"
      >
        <div class="flex flex-wrap items-center gap-2">
          <Route class="h-4 w-4 text-[hsl(var(--primary))]" />
          <span class="font-semibold text-[hsl(var(--foreground))]">123 云盘播放传输策略</span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
            默认：仅外网服务端中转（当前未接入 123 账号，点击按需展开）
          </span>
        </div>
        <ChevronRight class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
      </button>
    </div>

    <!-- 卡片 1.5：光鸭云盘播放传输策略 -->
    <SettingCard
      v-if="guangyaExpanded"
      data-testid="drive-policy-guangya-card"
      title="光鸭云盘播放传输策略"
      description="对 /dl2/guangya/、:8097 透明反代与 /dav/ 统一生效；光鸭直链免 Cookie，小带宽 VPS 可选真 302 省流"
      :icon="Route"
    >
      <div class="grid gap-2.5 sm:grid-cols-3">
        <button
          v-for="opt in GUANGYA_TRANSPORT_OPTIONS"
          :key="opt.value"
          type="button"
          :disabled="!canWrite"
          class="flex flex-col items-start gap-1.5 rounded-xl border p-3 text-left transition-colors cursor-pointer disabled:cursor-not-allowed"
          :class="
            form.guangya_transport === opt.value
              ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary))]/10 ring-1 ring-[hsl(var(--primary)/0.3)]'
              : 'border-[hsl(var(--border))] bg-[hsl(var(--card))]/70 hover:bg-[hsl(var(--muted))]/50'
          "
          @click="form.guangya_transport = opt.value"
        >
          <div class="flex w-full flex-wrap items-center justify-between gap-1">
            <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ opt.label }}</span>
            <span
              class="rounded px-1.5 py-0.5 text-[10px] font-medium"
              :class="
                form.guangya_transport === opt.value
                  ? 'bg-[hsl(var(--primary))]/20 text-[hsl(var(--primary))]'
                  : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
              "
            >
              {{ opt.badge }}
            </span>
          </div>
          <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">{{ opt.desc }}</p>
        </button>
      </div>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
          <Save class="mr-1 h-4 w-4" />
          {{ savingDl302 ? '保存中...' : '保存光鸭传输策略' }}
        </Button>
      </template>
    </SettingCard>

    <div
      v-else
      data-testid="drive-policy-guangya-collapsed"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="guangyaExpandedManual = true"
      >
        <div class="flex flex-wrap items-center gap-2">
          <Route class="h-4 w-4 text-[hsl(var(--primary))]" />
          <span class="font-semibold text-[hsl(var(--foreground))]">光鸭云盘播放传输策略</span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
            默认：智能分流（未限速真 302 / ms=1024 自动流代；当前未接入光鸭账号，点击按需展开）
          </span>
        </div>
        <ChevronRight class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
      </button>
    </div>

    <!-- 卡片 2：夸克播放策略 -->
    <SettingCard
      v-if="quarkExpanded"
      data-testid="drive-policy-quark-card"
      title="夸克播放策略（全场景转码 302 防限速 / TV API）"
      description="按使用场景一键套用，或微调 3 大板块参数；每个选项均附适用场景与优缺点说明"
      :icon="Sparkles"
    >
      <template #actions>
        <button
          type="button"
          class="inline-flex items-center gap-1 rounded-full border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.45)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--accent))] cursor-pointer"
          @click="showQuarkCompareTable = !showQuarkCompareTable"
        >
          <BookOpen class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
          <span>{{ showQuarkCompareTable ? '收起完整对比表' : '三模式完整对比表' }}</span>
          <ChevronDown class="h-3.5 w-3.5 transition-transform" :class="showQuarkCompareTable ? 'rotate-180' : ''" />
        </button>
      </template>
      <div class="space-y-4">

        <!-- 3 场景一键预设卡片 -->
        <div class="space-y-1.5">
          <div class="flex items-center gap-1.5 text-[11px] font-medium text-[hsl(var(--muted-foreground))]">
            <Sparkles class="h-3.5 w-3.5 text-[hsl(var(--primary))]" />
            <span>一键按场景配置（点击自动填充下方 3 项，保存后生效）</span>
          </div>
          <div class="grid gap-2 sm:grid-cols-3">
            <button
              v-for="preset in QUARK_PRESETS"
              :key="preset.key"
              type="button"
              :disabled="!canWrite"
              class="flex flex-col items-start gap-1 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-2.5 text-left transition hover:border-[hsl(var(--primary)/0.6)] hover:bg-[hsl(var(--primary)/0.06)] cursor-pointer disabled:cursor-not-allowed disabled:opacity-60"
              @click="applyQuarkPreset(preset.key)"
            >
              <div class="flex w-full items-center justify-between gap-1">
                <span class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ preset.title }}</span>
                <span class="rounded-full bg-[hsl(var(--primary)/0.14)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]">
                  {{ preset.badge }}
                </span>
              </div>
              <p class="text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">{{ preset.desc }}</p>
            </button>
          </div>
        </div>

        <!-- 实时组合体检提示 -->
        <div class="space-y-1.5">
          <div
            v-for="(diag, idx) in quarkComboDiagnostics"
            :key="idx"
            class="flex items-start gap-2 rounded-lg border px-3 py-2 text-[11.5px] leading-relaxed"
            :class="
              diag.level === 'warn'
                ? 'border-amber-500/35 bg-amber-500/10 text-amber-800 dark:text-amber-300'
                : diag.level === 'info'
                  ? 'border-sky-500/30 bg-sky-500/10 text-sky-800 dark:text-sky-300'
                  : 'border-emerald-500/30 bg-emerald-500/10 text-emerald-800 dark:text-emerald-300'
            "
          >
            <AlertTriangle v-if="diag.level === 'warn'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <Info v-else-if="diag.level === 'info'" class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <CheckCircle2 v-else class="mt-0.5 h-3.5 w-3.5 shrink-0" />
            <span>{{ diag.text }}</span>
          </div>
        </div>

        <!-- 折叠三模式优缺点总表 + 并发风控边界 -->
        <div v-if="showQuarkCompareTable" class="overflow-x-auto rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.2)] p-2.5 text-[11px]">
          <table class="w-full min-w-[540px] border-collapse text-left">
            <thead>
              <tr class="border-b border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))]">
                <th class="py-1.5 pr-2 font-medium">模式</th>
                <th class="px-2 py-1.5 font-medium">下载额度</th>
                <th class="px-2 py-1.5 font-medium">NAS 带宽</th>
                <th class="px-2 py-1.5 font-medium">画质/音轨</th>
                <th class="pl-2 py-1.5 font-medium">最适合谁</th>
              </tr>
            </thead>
            <tbody class="divide-y divide-[hsl(var(--border)/0.5)]">
              <tr>
                <td class="py-1.5 pr-2 font-semibold text-emerald-600 dark:text-emerald-400">全场景转码 302</td>
                <td class="px-2 py-1.5">几乎零消耗</td>
                <td class="px-2 py-1.5">零占用（真 302）</td>
                <td class="px-2 py-1.5">4K/超清转码流（部分原盘音轨精简）</td>
                <td class="pl-2 py-1.5">日常追剧/综艺/防限速首选</td>
              </tr>
              <tr>
                <td class="py-1.5 pr-2 font-semibold text-sky-600 dark:text-sky-400">仅外网转码 302</td>
                <td class="px-2 py-1.5">仅内网原画消耗</td>
                <td class="px-2 py-1.5">外网零占用</td>
                <td class="px-2 py-1.5">内网原盘无损 / 外网流畅转码</td>
                <td class="pl-2 py-1.5">家看 4K 原盘 + 外出手机追剧</td>
              </tr>
              <tr>
                <td class="py-1.5 pr-2 font-semibold text-amber-600 dark:text-amber-400">原画下载（传统）</td>
                <td class="px-2 py-1.5">全额消耗（易限速）</td>
                <td class="px-2 py-1.5">网页反代占带宽</td>
                <td class="px-2 py-1.5">100% 原始比特流 / 杜比全景声</td>
                <td class="pl-2 py-1.5">影音室极致画质 / .iso 原盘</td>
              </tr>
            </tbody>
          </table>
          <div class="mt-2 rounded-md bg-[hsl(var(--background)/0.75)] px-2.5 py-1.5 text-[11px] text-[hsl(var(--muted-foreground))]">
            <strong>夸克并发与异地风控边界：</strong>单账号 TV 接口通常适合个人/家庭同宽带使用；若多人多地异地同时播放，夸克官方可能触发并发数或风控校验，推荐搭配「多账号负载均衡」或将降级接口切为「仅网页反代」统一由 NAS 出口转发。
          </div>
        </div>

        <!-- 全宽 12 栅格分栏：左 7 列播放模式与清晰度，右 5 列原画取链与传输策略 -->
        <div class="grid grid-cols-1 items-start gap-5 xl:grid-cols-12">
          <div class="space-y-4 xl:col-span-7">
        <!-- 板块 1：夸克播放模式三档 -->
        <div class="space-y-2">
          <label class="block text-xs font-semibold text-[hsl(var(--foreground))]">① 夸克播放模式（控制是否走云端转码 302）</label>
          <div class="grid gap-2 sm:grid-cols-3">
            <button
              v-for="modeKey in (['all_streaming', 'wan_streaming', 'download'] as const)"
              :key="modeKey"
              type="button"
              :disabled="!canWrite"
              class="flex flex-col items-start gap-1.5 rounded-xl border p-2.5 text-left transition cursor-pointer disabled:cursor-not-allowed"
              :class="
                form.quark_play_mode === modeKey
                  ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                  : 'border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.25)] hover:bg-[hsl(var(--muted)/0.5)]'
              "
              @click="
                form.quark_play_mode = modeKey;
                form.quark_wan_streaming_enabled = modeKey !== 'download'
              "
            >
              <span class="text-xs font-semibold text-[hsl(var(--foreground))]">
                {{ QUARK_PLAY_MODE_GUIDES[modeKey].title }}
              </span>
              <div class="flex flex-wrap gap-1">
                <span
                  v-for="tag in QUARK_PLAY_MODE_GUIDES[modeKey].tags"
                  :key="tag.text"
                  class="rounded px-1.5 py-0.5 text-[10px] font-medium"
                  :class="
                    tag.tone === 'emerald'
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                      : tag.tone === 'sky'
                        ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                        : 'bg-amber-500/15 text-amber-700 dark:text-amber-300'
                  "
                >
                  {{ tag.text }}
                </span>
              </div>
            </button>
          </div>
          <!-- 当前选中模式的场景与优缺点卡片 -->
          <div class="rounded-lg border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.3)] p-2.5 text-[11.5px] leading-relaxed space-y-1">
            <div><strong class="text-[hsl(var(--foreground))]">适用场景：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_PLAY_MODE_GUIDES[form.quark_play_mode].scenario }}</span></div>
            <div><strong class="text-emerald-600 dark:text-emerald-400">优点：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_PLAY_MODE_GUIDES[form.quark_play_mode].pros }}</span></div>
            <div><strong class="text-amber-600 dark:text-amber-400">缺点/注意：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_PLAY_MODE_GUIDES[form.quark_play_mode].cons }}</span></div>
            <div class="text-[11px] text-[hsl(var(--muted-foreground))]">单次播放仍可在 URL 末尾追加 <code>?q=4k|super|high|low|raw</code> 临时强制切换画质。</div>
          </div>
        </div>

        <!-- 转码画质与无转码流兜底策略 -->
        <div
          v-if="form.quark_play_mode !== 'download'"
          class="grid grid-cols-1 gap-3 rounded-lg bg-[hsl(var(--muted))]/40 p-3 sm:grid-cols-3"
        >
          <div v-if="form.quark_play_mode === 'all_streaming'">
            <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">内网默认清晰度</label>
            <select
              v-model="form.quark_lan_default_quality"
              :disabled="!canWrite"
              class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="4k">4K 优先（无则降超清）</option>
              <option value="super">超清 HLS (super)</option>
              <option value="high">高清 HLS (high)</option>
              <option value="low">流畅 HLS (low)</option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">外网默认清晰度</label>
            <select
              v-model="form.quark_wan_default_quality"
              :disabled="!canWrite"
              class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="4k">4K 优先 MP4</option>
              <option value="super">超清 HLS (super · 推荐)</option>
              <option value="high">高清 HLS (high)</option>
              <option value="low">流畅 HLS (low)</option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">无转码流兜底策略</label>
            <select
              v-model="form.quark_streaming_fallback"
              :disabled="!canWrite"
              class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="fallback_raw">自动降级原画（兼容 .iso/新片）</option>
              <option value="strict">严格仅转码（零下载额度消耗）</option>
            </select>
          </div>
          <div>
            <label class="mb-1 block text-xs font-medium text-[hsl(var(--foreground))]">HLS (.m3u8) 兼容策略（夸克/UC）</label>
            <select
              v-model="form.quark_m3u8_policy"
              :disabled="!canWrite"
              class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
            >
              <option value="auto">自动（渐进式容器优先非 m3u8 / 回退原画）</option>
              <option value="allow">允许返回 .m3u8 转码流</option>
              <option value="fallback_raw">遇 .m3u8 强制回退 TV/Web 原画</option>
            </select>
          </div>
        </div>

          </div>
          <!-- 板块 2 & 板块 3：原画下载/降级取链接口 + 原画下载传输策略 -->
          <div class="space-y-3 xl:col-span-5">
          <div class="space-y-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.18)] p-3">
            <label class="block text-xs font-semibold text-[hsl(var(--foreground))]">② 原画下载 / 降级取链接口</label>
            <div class="mp-tabs flex w-full">
              <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_download_api === 'auto' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_download_api = 'auto'">自动（TV 优先）</button>
              <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_download_api === 'tv' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_download_api = 'tv'">仅 TV API</button>
              <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_download_api === 'web' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_download_api = 'web'">仅网页反代</button>
            </div>
            <div class="space-y-1 text-[11px] leading-relaxed">
              <div><strong class="text-[hsl(var(--foreground))]">适用场景：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_API_GUIDES[form.quark_download_api].scenario }}</span></div>
              <div><strong class="text-emerald-600 dark:text-emerald-400">优点：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_API_GUIDES[form.quark_download_api].pros }}</span></div>
              <div><strong class="text-amber-600 dark:text-amber-400">缺点/边界：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_API_GUIDES[form.quark_download_api].cons }}</span></div>
            </div>
          </div>

          <div class="space-y-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--muted)/0.18)] p-3">
            <span class="block text-xs font-semibold text-[hsl(var(--foreground))]">③ 原画下载传输策略</span>
            <div class="mp-tabs flex w-full">
              <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_intranet_transport === 'auto' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_intranet_transport = 'auto'">自动（推荐）</button>
              <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_intranet_transport === 'proxy' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_intranet_transport = 'proxy'">强制窗口反代</button>
              <button type="button" class="mp-tab flex-1 justify-center py-1.5 text-xs" :class="form.quark_intranet_transport === 'redirect' ? 'mp-tab--active' : ''" :disabled="!canWrite" @click="form.quark_intranet_transport = 'redirect'">强制 307 直链</button>
            </div>
            <div class="space-y-1 text-[11px] leading-relaxed">
              <div><strong class="text-[hsl(var(--foreground))]">适用场景：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_TRANSPORT_GUIDES[form.quark_intranet_transport].scenario }}</span></div>
              <div><strong class="text-emerald-600 dark:text-emerald-400">优点：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_TRANSPORT_GUIDES[form.quark_intranet_transport].pros }}</span></div>
              <div><strong class="text-amber-600 dark:text-amber-400">缺点/边界：</strong><span class="text-[hsl(var(--muted-foreground))]">{{ QUARK_TRANSPORT_GUIDES[form.quark_intranet_transport].cons }}</span></div>
            </div>
          </div>
          </div>
        </div>
      </div>
      <template #footer>
        <Button size="sm" :disabled="!canWrite || !configLoaded || savingDl302" @click="saveDl302">
          <Save class="mr-1 h-4 w-4" />
          {{ savingDl302 ? '保存中...' : '保存夸克播放策略' }}
        </Button>
      </template>
    </SettingCard>

    <div
      v-else
      data-testid="drive-policy-quark-collapsed"
      class="rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] overflow-hidden"
    >
      <button
        type="button"
        class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left text-xs transition hover:bg-[hsl(var(--muted)/0.35)] cursor-pointer"
        @click="quarkExpandedManual = true"
      >
        <div class="flex flex-wrap items-center gap-2">
          <Sparkles class="h-4 w-4 text-[hsl(var(--primary))]" />
          <span class="font-semibold text-[hsl(var(--foreground))]">夸克播放策略（全场景转码 302 防限速 / TV API）</span>
          <span class="text-[11px] text-[hsl(var(--muted-foreground))]">
            当前未接入夸克 / UC 账号，点击按需展开
          </span>
        </div>
        <ChevronRight class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
      </button>
    </div>
  </div>
</template>
