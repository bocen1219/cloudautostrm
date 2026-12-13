<script setup lang="ts">
import { computed } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  ArrowDown,
  ArrowUp,
  CheckCircle2,
  Eye,
  Link2,
  Loader2,
  Plus,
  Search,
  SlidersHorizontal,
  Sparkles,
  Star,
  Trash2,
} from 'lucide-vue-next'
import { useCreateTaskFormContext } from './useCreateTaskForm'

const {
  state,
  sourceMode,
  switchSourceMode,
  normalizeMainShareurlInput,
  previewing,
  previewError,
  previewItems,
  previewTotal,
  showPreviewModal,
  previewHint,
  backupLinks,
  MAX_BACKUP_LINKS,
  backupInput,
  backupChecking,
  backupEditSnapshot,
  promotingIndex,
  hasEnabled115Account,
  qualitySummaryPillText,
  openQualityPolicyPanel,
  clearLegacyShareLinks,
  mainLinkStatus,
  mainLinkReason,
  addBackupFromInput,
  onBackupUrlEdited,
  removeBackupLink,
  moveBackupLink,
  promoteBackupLink,
  openBackupPreview,
  checkAllShareLinks,
  openResourceSearch,
  openResourceSearchForBackup,
  statusLabel,
  statusClass,
  handlePreview,
} = useCreateTaskFormContext()

const totalCustomLinkCount = computed(() => {
  const main = state.shareurl.trim() ? 1 : 0
  return main + backupLinks.value.length
})
</script>

<template>
  <!-- ===== 卡片 2：搜源方式与画质策略（位于「作品信息与 TMDB」和「命名与识别」之间） ===== -->
  <section class="space-y-3 rounded-2xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.22)] p-3.5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <h3 class="section-heading !mb-0">
        搜源方式与画质策略
      </h3>
      <button
        type="button"
        class="inline-flex items-center gap-1.5 rounded-full border border-[hsl(var(--primary)/0.35)] bg-[hsl(var(--primary)/0.1)] px-2.5 py-1 text-[11px] font-medium text-[hsl(var(--primary))] transition hover:bg-[hsl(var(--primary)/0.18)] cursor-pointer"
        title="点击展开并调整画质与自动洗版策略"
        @click="openQualityPolicyPanel"
      >
        <SlidersHorizontal class="h-3 w-3 shrink-0" />
        <span>{{ qualitySummaryPillText }}</span>
      </button>
    </div>

    <!-- 二选一模式切换：默认全自动托管 / 可选自定义链接按序转存 -->
    <div
      role="tablist"
      aria-label="搜源方式切换"
      class="grid grid-cols-1 gap-2 sm:grid-cols-2"
    >
      <button
        type="button"
        role="tab"
        :aria-selected="sourceMode === 'auto'"
        data-testid="source-mode-auto"
        class="flex items-start gap-2.5 rounded-xl border px-3 py-2.5 text-left transition cursor-pointer"
        :class="
          sourceMode === 'auto'
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--foreground))] shadow-xs'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.45)] hover:text-[hsl(var(--foreground))]'
        "
        @click="switchSourceMode('auto')"
      >
        <Sparkles
          class="mt-0.5 h-4 w-4 shrink-0"
          :class="sourceMode === 'auto' ? 'text-[hsl(var(--primary))]' : 'opacity-70'"
        />
        <span class="min-w-0">
          <span class="flex items-center gap-1.5 text-xs font-semibold">
            <span>全自动托管</span>
            <span class="rounded-full bg-[hsl(var(--primary)/0.15)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]">
              默认
            </span>
          </span>
          <span class="mt-0.5 block text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
            自动跨盘搜源、择优换主链、失效自愈，无需手动找链接。
          </span>
        </span>
      </button>

      <button
        type="button"
        role="tab"
        :aria-selected="sourceMode === 'manual'"
        data-testid="source-mode-manual"
        class="flex items-start gap-2.5 rounded-xl border px-3 py-2.5 text-left transition cursor-pointer"
        :class="
          sourceMode === 'manual'
            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)] text-[hsl(var(--foreground))] shadow-xs'
            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] text-[hsl(var(--muted-foreground))] hover:border-[hsl(var(--primary)/0.45)] hover:text-[hsl(var(--foreground))]'
        "
        @click="switchSourceMode('manual')"
      >
        <Link2
          class="mt-0.5 h-4 w-4 shrink-0"
          :class="sourceMode === 'manual' ? 'text-[hsl(var(--primary))]' : 'opacity-70'"
        />
        <span class="min-w-0">
          <span class="flex items-center gap-1.5 text-xs font-semibold">
            <span>自定义链接（按序转存）</span>
            <span
              v-if="totalCustomLinkCount > 0"
              class="rounded-full bg-[hsl(var(--primary)/0.15)] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]"
            >
              {{ totalCustomLinkCount }} 条
            </span>
          </span>
          <span class="mt-0.5 block text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
            自定主链与最多 {{ MAX_BACKUP_LINKS }} 条备用链，严格按顺序转存与失效兜底。
          </span>
        </span>
      </button>
    </div>

    <!-- ===== 模式 A：全自动托管 ===== -->
    <div v-if="sourceMode === 'auto'" class="space-y-2.5 pt-0.5">
      <label class="flex items-start gap-2.5 text-sm font-medium text-[hsl(var(--foreground))] cursor-pointer">
        <input
          v-model="state.dynamic_search_each_run"
          type="checkbox"
          class="mt-0.5 h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
        />
        <span class="min-w-0">
          <span class="block">动态按缺集搜源并真校验</span>
          <span class="block text-[11px] font-normal text-[hsl(var(--muted-foreground))]">
            每次追更先核对本地与媒体库进度：已追平直接 0 请求秒过；仅缺集或待洗版时自动跨盘搜源并校验真包内容。
          </span>
        </span>
      </label>

      <label
        v-if="hasEnabled115Account"
        class="flex items-start gap-2.5 text-sm font-medium text-[hsl(var(--foreground))] cursor-pointer"
      >
        <input
          v-model="state.magnet_fallback_enabled"
          type="checkbox"
          class="mt-0.5 h-4 w-4 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
        />
        <span class="min-w-0">
          <span class="block">115 磁力 / RSS 离线兜底</span>
          <span class="block text-[11px] font-normal text-[hsl(var(--muted-foreground))]">
            当全网盘分享链暂未命中新集或高画质源时，自动经 115 离线下载落盘至受监控离线目录并衔接整理入库（单剧并发上限 1 个）。
          </span>
        </span>
      </label>

      <div class="space-y-2 border-t border-[hsl(var(--border)/0.75)] pt-2.5">
        <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
          <input v-model="state.auto_search_enabled" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
          定时后台巡检补源（与上方动态搜源协同）
        </label>
        <div v-if="state.auto_search_enabled" class="flex flex-wrap items-center gap-2 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
          <select
            v-model="state.auto_search_trigger"
            class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
          >
            <option value="when_outdated">落后新集时触发（推荐 · 对比 TMDB）</option>
            <option value="both">定时 + 缺源/封禁时均触发</option>
            <option value="on_missing">仅缺源或封禁时触发（最省配额）</option>
            <option value="scheduled">按周期定时巡检新集</option>
          </select>
          <select
            v-if="state.auto_search_trigger !== 'on_missing'"
            v-model.number="state.auto_search_min_interval_minutes"
            title="已有正常链接时的最小巡检冷却间隔"
            class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
          >
            <option :value="0">冷却：15 分钟</option>
            <option :value="60">冷却：1 小时</option>
            <option :value="180">冷却：3 小时（推荐）</option>
            <option :value="360">冷却：6 小时</option>
            <option :value="720">冷却：12 小时</option>
            <option :value="1440">冷却：24 小时</option>
          </select>
        </div>
      </div>

      <!-- 若当前任务已有系统托管或历史链接，一行轻量展示并可随时接管或清空 -->
      <div
        v-if="state.shareurl.trim() || backupLinks.length > 0"
        class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.65)] px-2.5 py-2 text-[11px]"
      >
        <div class="flex min-w-0 flex-1 items-center gap-1.5">
          <span class="shrink-0 font-medium text-[hsl(var(--muted-foreground))]">当前生效链接：</span>
          <span class="truncate font-mono text-[hsl(var(--foreground))]" :title="state.shareurl">
            {{ state.shareurl.trim() || `${backupLinks.length} 条历史备链` }}
          </span>
          <span
            v-if="backupLinks.length > 0"
            class="shrink-0 rounded-full bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]"
          >
            +{{ backupLinks.length }} 备链
          </span>
        </div>
        <div class="flex shrink-0 items-center gap-1.5">
          <button
            v-if="state.shareurl.trim()"
            type="button"
            class="rounded px-1.5 py-0.5 text-[11px] font-medium text-[hsl(var(--primary))] hover:bg-[hsl(var(--primary)/0.1)] cursor-pointer"
            @click="handlePreview"
          >
            预览
          </button>
          <button
            type="button"
            class="rounded px-1.5 py-0.5 text-[11px] font-medium text-[hsl(var(--primary))] hover:bg-[hsl(var(--primary)/0.1)] cursor-pointer"
            @click="switchSourceMode('manual')"
          >
            接管编辑
          </button>
          <button
            type="button"
            class="rounded px-1.5 py-0.5 text-[11px] font-medium text-rose-600 hover:bg-rose-500/10 cursor-pointer"
            @click="clearLegacyShareLinks"
          >
            清空旧链
          </button>
        </div>
      </div>
    </div>

    <!-- ===== 模式 B：自定义链接（按序转存：主链 #1 + 最多 9 条备用链） ===== -->
    <div v-else class="space-y-3 pt-0.5">
      <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
        按下方排序依次转存：<strong>主链接（#1）优先级最高</strong>，备用链按序补存新集并在主链失效时自动接棒；支持直接粘贴各网盘官方完整分享文案，系统自动提取纯链接与提取码。
      </p>

      <!-- 主链接 #1 -->
      <div class="space-y-1.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <label class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
            <span class="inline-flex h-4 min-w-5 items-center justify-center rounded-full bg-[hsl(var(--primary))] px-1 text-[10px] font-semibold text-[hsl(var(--primary-foreground))]">
              #1
            </span>
            <span>主分享链接（最高优先）</span>
            <span
              v-if="state.shareurl.trim() && mainLinkStatus !== 'unknown'"
              class="rounded-full border px-1.5 py-0.5 text-[10px] font-normal"
              :class="statusClass(mainLinkStatus)"
              :title="mainLinkReason || ''"
            >
              {{ statusLabel(mainLinkStatus) }}
            </span>
          </label>
          <button
            type="button"
            class="inline-flex items-center gap-1 text-[11px] font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
            @click="openResourceSearch"
          >
            <Search class="h-3 w-3" />
            搜索选链
          </button>
        </div>
        <div class="flex gap-1.5">
          <Input
            v-model="state.shareurl"
            placeholder="粘贴任意网盘分享链接或官方完整分享文案..."
            class="flex-1 text-xs"
            @blur="normalizeMainShareurlInput"
          />
          <Button
            variant="outline"
            size="sm"
            :disabled="!state.shareurl.trim() || previewing"
            title="预览主链接内容 / 选子目录"
            @click="handlePreview"
          >
            <Loader2 v-if="previewing" class="h-4 w-4 animate-spin" />
            <Eye v-else class="h-4 w-4" />
          </Button>
        </div>
        <p v-if="mainLinkStatus === 'invalid' && mainLinkReason" class="text-[11px] text-rose-500">
          {{ mainLinkReason }}
        </p>
        <div v-if="previewError" class="rounded-md bg-red-50 p-2 text-xs text-red-600 dark:bg-red-950/30 dark:text-red-400">
          {{ previewError }}
        </div>
        <div v-if="previewHint || previewItems.length > 0" class="flex items-center gap-2">
          <p class="text-xs text-[hsl(var(--muted-foreground))]">
            {{ previewHint || `已预览 ${previewTotal} 个文件` }}
          </p>
          <button type="button" class="text-xs text-[hsl(var(--primary))] hover:underline cursor-pointer" @click="showPreviewModal = true">
            查看详情
          </button>
        </div>
      </div>

      <!-- 备用链接列表 #2 ~ #10 -->
      <div class="space-y-2 rounded-xl border border-[hsl(var(--border)/0.85)] bg-[hsl(var(--background)/0.6)] p-2.5">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="text-xs font-medium text-[hsl(var(--foreground))]">
            备用链接（同网盘按序顺延 · {{ backupLinks.length }}/{{ MAX_BACKUP_LINKS }}）
          </span>
          <div class="flex flex-wrap items-center gap-1.5">
            <Button
              size="sm"
              variant="outline"
              class="h-6 px-2 text-[11px]"
              :disabled="backupLinks.length >= MAX_BACKUP_LINKS"
              @click="openResourceSearchForBackup('backup')"
            >
              <Search class="mr-1 h-3 w-3" />
              搜索添加
            </Button>
            <Button
              size="sm"
              variant="outline"
              class="h-6 px-2 text-[11px]"
              :disabled="backupChecking || totalCustomLinkCount === 0"
              @click="checkAllShareLinks"
            >
              <Loader2 v-if="backupChecking" class="mr-1 h-3 w-3 animate-spin" />
              <CheckCircle2 v-else class="mr-1 h-3 w-3" />
              检测全部状态
            </Button>
          </div>
        </div>

        <!-- 添加备用链接输入行 -->
        <div class="flex gap-1.5">
          <Input
            v-model="backupInput"
            placeholder="粘贴同网盘备用分享链接或分享文案，回车或点添加..."
            class="h-8 flex-1 text-xs"
            @keydown.enter.prevent="addBackupFromInput"
          />
          <Button
            size="sm"
            variant="outline"
            class="h-8 px-2.5 text-xs shrink-0"
            :disabled="!backupInput.trim() || backupLinks.length >= MAX_BACKUP_LINKS"
            @click="addBackupFromInput"
          >
            <Plus class="mr-1 h-3.5 w-3.5" />
            添加
          </Button>
        </div>

        <!-- 已有备用链明细（支持排序 / 改链 / 预览 / 设为主链 / 删除） -->
        <div v-if="backupLinks.length > 0" class="space-y-1.5">
          <div
            v-for="(row, idx) in backupLinks"
            :key="`${idx}-${row.url}`"
            class="space-y-1 rounded-lg border border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background))] p-2"
          >
            <div class="flex flex-wrap items-center gap-1.5">
              <span class="inline-flex h-5 min-w-6 shrink-0 items-center justify-center rounded-full bg-[hsl(var(--muted))] px-1.5 text-[10px] font-semibold text-[hsl(var(--foreground))]">
                #{{ idx + 2 }}
              </span>
              <span
                class="shrink-0 rounded-full border px-1.5 py-0.5 text-[10px]"
                :class="statusClass(row.status)"
                :title="row.reason || ''"
              >
                {{ statusLabel(row.status) }}
              </span>
              <Input
                v-model="row.url"
                class="h-7 min-w-[min(12.5rem,100%)] flex-1 font-mono text-[11px]"
                @focus="backupEditSnapshot = row.url"
                @blur="onBackupUrlEdited(idx, backupEditSnapshot || row.url)"
              />
              <div class="flex shrink-0 items-center gap-0.5">
                <button
                  type="button"
                  class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                  title="预览内容 / 选子目录"
                  @click="openBackupPreview(row)"
                >
                  <Eye class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="rounded p-1 text-amber-600 hover:bg-amber-500/15 disabled:opacity-40 cursor-pointer"
                  title="提升为主链接（#1）"
                  :disabled="promotingIndex === idx"
                  @click="promoteBackupLink(idx)"
                >
                  <Loader2 v-if="promotingIndex === idx" class="h-3.5 w-3.5 animate-spin" />
                  <Star v-else class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                  title="上移优先级"
                  :disabled="idx === 0"
                  @click="moveBackupLink(idx, -1)"
                >
                  <ArrowUp class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-[hsl(var(--accent))] hover:text-[hsl(var(--foreground))] disabled:opacity-35 cursor-pointer"
                  title="下移优先级"
                  :disabled="idx === backupLinks.length - 1"
                  @click="moveBackupLink(idx, 1)"
                >
                  <ArrowDown class="h-3.5 w-3.5" />
                </button>
                <button
                  type="button"
                  class="rounded p-1 text-[hsl(var(--muted-foreground))] hover:bg-rose-500/15 hover:text-rose-500 cursor-pointer"
                  title="移除此备用链接"
                  @click="removeBackupLink(idx)"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </button>
              </div>
            </div>
            <p v-if="row.status === 'invalid' && row.reason" class="pl-7 text-[10.5px] text-rose-500">
              {{ row.reason }}
            </p>
          </div>
        </div>
        <p v-else class="text-[11px] text-[hsl(var(--muted-foreground))]">
          暂未添加备用链接（可选）；也可点上方「搜索添加」一键挑同盘备链。
        </p>
      </div>

      <!-- 自定义链接模式下的失效自愈开关 -->
      <div class="space-y-1 border-t border-[hsl(var(--border)/0.75)] pt-2">
        <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
          <input
            v-model="state.auto_search_enabled"
            type="checkbox"
            class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
          />
          链接全部失效或封禁时自动搜源替换
        </label>
        <p class="pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
          平时严格按你的链接顺序转存，仅在全部自定链接失效或封禁时自动重搜补救；取消勾选即彻底锁死不外搜。
        </p>
      </div>
    </div>

    <!-- ===== 两模式共用：按集/期比对媒体库判重 + 仅转存此集之后 + 完结自删 ===== -->
    <div class="space-y-2 border-t border-[hsl(var(--border)/0.75)] pt-2.5">
      <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
        <input v-model="state.dedup_library_episodes" type="checkbox" class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]" />
        按「作品 + 集/期号」比对媒体库跳过已有集（含关联同步目标盘/本地目录，防删源重存）
      </label>
      <div class="flex flex-wrap items-center gap-2 pl-5 text-xs text-[hsl(var(--muted-foreground))]">
        <span class="shrink-0">仅转存此集之后</span>
        <span class="inline-flex items-center gap-1">
          <span class="font-mono text-[11px] font-medium">S</span>
          <Input
            :model-value="state.only_after_season ?? ''"
            type="number"
            min="1"
            placeholder="季(可选)"
            class="h-7 w-20 text-xs"
            @update:model-value="state.only_after_season = $event && Number($event) > 0 ? Number($event) : null"
          />
        </span>
        <span class="inline-flex items-center gap-1">
          <span class="font-mono text-[11px] font-medium">E</span>
          <Input
            :model-value="state.only_after_episode ?? ''"
            type="number"
            min="1"
            placeholder="留空不限，如 32"
            class="h-7 w-32 text-xs"
            @update:model-value="state.only_after_episode = $event && Number($event) > 0 ? Number($event) : null"
          />
        </span>
      </div>
      <div class="space-y-0.5 pt-1">
        <label class="flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))] cursor-pointer">
          <input
            v-model="state.auto_delete_on_complete"
            type="checkbox"
            class="h-3.5 w-3.5 rounded border-[hsl(var(--border))] text-[hsl(var(--primary))]"
          />
          订阅完成后自动删除追剧任务
        </label>
        <p class="pl-5 text-[11px] text-[hsl(var(--muted-foreground))]">
          剧集已完结且追至最新集（或电影转存完成）并在联动同步结束后自动移除本任务，保留网盘文件与 STRM。
        </p>
      </div>
    </div>
  </section>
</template>
