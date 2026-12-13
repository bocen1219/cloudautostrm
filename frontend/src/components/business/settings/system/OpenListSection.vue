<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Badge } from '@/components/ui/badge'
import { SettingCard } from '@/components/ui/setting-card'
import {
  Save,
  Loader2,
  RefreshCw,
  FolderTree,
  ShieldCheck,
  Plus,
  Trash2,
  PlugZap,
  CheckCircle2,
  XCircle,
} from 'lucide-vue-next'
import { useToast } from '@/composables/useToast'
import { SYNC_WRITE, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useOpenListConfigQuery } from '@/hooks/queries/settings'
import { usePatchOpenListConfigMutation } from '@/hooks/mutations/settings'
import { testOpenListEscapeHatch } from '@/api/openlist'
import type { OpenListEscapeHatchTestOut } from '@/types/openlist'
import { getDriveTypeLabel } from '@/utils/driveType'

const { toast } = useToast()
const auth = useAuthStore()
const canWrite = computed(
  () => auth.permissions.includes(TASK_WRITE) || auth.permissions.includes(SYNC_WRITE),
)
const canTestEscapeHatch = computed(() => auth.permissions.includes(TASK_WRITE))

const { data: olData, isLoading, isFetching, refetch } = useOpenListConfigQuery()
const mutation = usePatchOpenListConfigMutation()
const refreshing = ref(false)
const testing = ref(false)
const testResult = ref<OpenListEscapeHatchTestOut | null>(null)

const DRIVE_PRESET_KEYS = ['115', '123pan', 'cloud189', 'cloud139', 'aliyun', 'quark', 'uc', 'baidu', 'xunlei', 'guangya']

type MappingRow = { id: number; key: string; mount_path: string }
let nextRowId = 1
const mappingRows = ref<MappingRow[]>([])

const form = reactive({ url: '', tokenInput: '' })

function syncRowsFromMap(raw?: Record<string, string> | null) {
  const entries = Object.entries(raw || {})
  mappingRows.value = entries.map(([key, mount_path]) => ({
    id: nextRowId++,
    key,
    mount_path,
  }))
}

function buildMappingsRecord(): Record<string, string> {
  const out: Record<string, string> = {}
  for (const row of mappingRows.value) {
    const k = row.key.trim()
    const v = row.mount_path.trim()
    if (k && v) out[k] = v
  }
  return out
}

function addMappingRow(presetKey = '115') {
  mappingRows.value.push({
    id: nextRowId++,
    key: presetKey,
    mount_path: presetKey ? `/${presetKey}` : '/',
  })
}

function removeMappingRow(id: number) {
  mappingRows.value = mappingRows.value.filter((r) => r.id !== id)
}

function getMappingTestBadge(key: string) {
  if (!testResult.value) return null
  return testResult.value.mappings.find((m) => m.key === key.trim()) || null
}

watch(
  olData,
  (d) => {
    if (d) {
      form.url = d.url || ''
      syncRowsFromMap(d.fallback_mappings)
    }
  },
  { immediate: true },
)

async function handleRefresh() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    const res = await refetch()
    if (res.error) toast.error((res.error as any)?.message || '刷新失败')
    else {
      if (res.data) {
        form.url = res.data.url || ''
        syncRowsFromMap(res.data.fallback_mappings)
      }
      testResult.value = null
      toast.success('已刷新 OpenList 配置')
    }
  } finally {
    refreshing.value = false
  }
}

function save() {
  if (!canWrite.value) return
  const payload: { url: string | null; token?: string; fallback_mappings: Record<string, string> } = {
    url: form.url.trim() || null,
    fallback_mappings: buildMappingsRecord(),
  }
  const token = form.tokenInput.trim()
  if (token) payload.token = token
  mutation.mutate(payload, {
    onSuccess: () => {
      form.tokenInput = ''
      toast.success('OpenList 逃生舱配置已保存')
    },
    onError: (err: any) => toast.error(err?.response?.data?.message || '保存失败'),
  })
}

async function handleTestEscapeHatch() {
  if (!canTestEscapeHatch.value || testing.value) return
  testing.value = true
  testResult.value = null
  try {
    const res = await testOpenListEscapeHatch({
      url: form.url.trim() || null,
      token: form.tokenInput.trim() || null,
      fallback_mappings: buildMappingsRecord(),
    })
    testResult.value = res
    if (res.ok) toast.success(res.message)
    else toast.info(res.message)
  } catch (err: any) {
    toast.error(err?.response?.data?.message || '连通性测试失败')
  } finally {
    testing.value = false
  }
}
</script>

<template>
  <div class="mx-auto max-w-3xl space-y-6">
    <!-- 顶部定位说明卡 -->
    <div class="rounded-xl border border-sky-500/35 bg-sky-500/5 p-4 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-1.5">
      <div class="flex items-center gap-2 text-sm font-semibold text-[hsl(var(--foreground))]">
        <FolderTree class="h-4 w-4 text-sky-500" />
        <span>OpenList 播放取链只读逃生舱（形态①）</span>
      </div>
      <p>
        当本站原生 302 驱动因网盘风控或接口临时变动取链失败时，可将对应网盘的只读播放路径平滑回退至外部 OpenList 实例取链，日常扫盘、整理、转存与 STRM 生成仍 100% 由本站原生引擎承担。
      </p>
    </div>

    <!-- 最小只读子账号安全指引 -->
    <div class="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 text-xs leading-relaxed text-amber-800 dark:text-amber-200 space-y-1.5">
      <div class="flex items-center gap-2 text-sm font-semibold">
        <ShieldCheck class="h-4 w-4 shrink-0" />
        <span>安全建议：务必在 OpenList 创建「最小权限只读子账号」</span>
      </div>
      <ul class="list-disc pl-4 space-y-1">
        <li>严禁直接使用 OpenList 超级管理员（admin）Token；请新建专用只读账号，仅勾选「查看 / 列出目录 / 读取直链」权限。</li>
        <li>关闭写入、改名、删除、离线下载与管理后台权限，并限定基本路径至所需媒体目录。</li>
        <li>跨源更换 OpenList 地址时，系统会自动清空旧 Token，需重新填写新实例的只读令牌。</li>
      </ul>
    </div>

    <SettingCard title="OpenList 连接与播放映射配置" description="配置 OpenList 服务地址、只读 Token 与网盘逃生舱路径映射" :icon="FolderTree">
      <template #actions>
        <Button variant="outline" size="sm" title="刷新 OpenList 配置" :disabled="refreshing || isFetching" @click="handleRefresh">
          <RefreshCw class="h-4 w-4" :class="{ 'animate-spin': refreshing || isFetching }" />
        </Button>
      </template>

      <div v-if="isLoading" class="flex items-center gap-2 text-sm text-[hsl(var(--muted-foreground))]">
        <Loader2 class="h-4 w-4 animate-spin" /> 加载中...
      </div>

      <template v-else>
        <div class="space-y-4">
          <div>
            <label class="mb-1.5 block text-xs font-medium text-[hsl(var(--foreground))]">OpenList 服务地址</label>
            <Input v-model="form.url" placeholder="http://192.168.1.10:5244" class="h-9 text-sm" />
          </div>
          <div>
            <label class="mb-1.5 flex items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))]">
              只读子账号 Token
              <Badge v-if="olData?.has_token" variant="outline" class="text-[10px]">已设置</Badge>
            </label>
            <Input
              v-model="form.tokenInput"
              type="password"
              class="h-9 text-sm"
              :placeholder="olData?.has_token ? '已设置（留空保持不变；换源时须重填）' : '输入 OpenList 只读 Token'"
            />
          </div>

          <!-- 逃生舱路径映射可视化编辑器 -->
          <div class="space-y-2.5 border-t border-[hsl(var(--border)/0.7)] pt-4">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div>
                <div class="text-sm font-semibold text-[hsl(var(--foreground))]">逃生舱路径映射（fallback_mappings）</div>
                <p class="text-xs text-[hsl(var(--muted-foreground))]">
                  左列选择网盘类型（或自定义前缀），右列填该网盘在 OpenList 内的挂载路径（如 <code>/115</code>、<code>/夸克</code>）。
                </p>
              </div>
              <Button v-if="canWrite" type="button" variant="outline" size="sm" @click="addMappingRow('115')">
                <Plus class="mr-1 h-3.5 w-3.5" />
                新增映射
              </Button>
            </div>

            <div v-if="!mappingRows.length" class="rounded-lg border border-dashed border-[hsl(var(--border))] px-3 py-4 text-center text-xs text-[hsl(var(--muted-foreground))]">
              尚未配置网盘逃生舱映射；点击右上角「新增映射」添加需要只读回退取链的网盘。
            </div>

            <div v-else class="space-y-2">
              <div
                v-for="row in mappingRows"
                :key="row.id"
                class="flex flex-wrap items-center gap-2 rounded-lg border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/.15)] p-2.5"
              >
                <select
                  v-if="DRIVE_PRESET_KEYS.includes(row.key)"
                  v-model="row.key"
                  :disabled="!canWrite"
                  class="h-9 min-w-[140px] rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2.5 text-xs text-[hsl(var(--foreground))]"
                >
                  <option v-for="dk in DRIVE_PRESET_KEYS" :key="dk" :value="dk">
                    {{ getDriveTypeLabel(dk) }}
                  </option>
                </select>
                <Input
                  v-else
                  v-model="row.key"
                  :disabled="!canWrite"
                  placeholder="网盘键或路径前缀"
                  class="h-9 w-[150px] text-xs font-mono"
                />
                <Input
                  v-model="row.mount_path"
                  :disabled="!canWrite"
                  placeholder="/115 或 /媒体库"
                  class="h-9 min-w-[180px] flex-1 text-xs font-mono"
                />
                <span
                  v-if="getMappingTestBadge(row.key)"
                  class="inline-flex items-center gap-1 rounded-full px-2 py-0.5 text-[11px] font-medium"
                  :class="
                    getMappingTestBadge(row.key)?.ok
                      ? 'bg-emerald-500/15 text-emerald-700 dark:text-emerald-300'
                      : 'bg-rose-500/15 text-rose-700 dark:text-rose-300'
                  "
                  :title="getMappingTestBadge(row.key)?.message"
                >
                  <CheckCircle2 v-if="getMappingTestBadge(row.key)?.ok" class="h-3 w-3" />
                  <XCircle v-else class="h-3 w-3" />
                  {{ getMappingTestBadge(row.key)?.message }}
                </span>
                <Button
                  v-if="canWrite"
                  type="button"
                  variant="outline"
                  size="sm"
                  class="h-9 px-2 text-rose-500 hover:text-rose-600"
                  title="删除映射"
                  @click="removeMappingRow(row.id)"
                >
                  <Trash2 class="h-3.5 w-3.5" />
                </Button>
              </div>
            </div>

            <div
              v-if="testResult"
              class="rounded-lg border px-3 py-2 text-xs"
              :class="
                testResult.ok
                  ? 'border-emerald-500/40 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300'
                  : 'border-amber-500/40 bg-amber-500/10 text-amber-800 dark:text-amber-200'
              "
            >
              {{ testResult.message }}
            </div>
          </div>
        </div>
      </template>

      <template #footer>
        <div class="flex flex-wrap items-center gap-2">
          <Button :disabled="!canWrite || mutation.isPending.value" @click="save">
            <Loader2 v-if="mutation.isPending.value" class="mr-2 h-4 w-4 animate-spin" />
            <Save v-else class="mr-2 h-4 w-4" />
            保存 OpenList 配置
          </Button>
          <Button
            v-if="canTestEscapeHatch"
            type="button"
            variant="outline"
            :disabled="testing"
            @click="handleTestEscapeHatch"
          >
            <Loader2 v-if="testing" class="mr-2 h-4 w-4 animate-spin" />
            <PlugZap v-else class="mr-2 h-4 w-4" />
            测试连通与全部映射
          </Button>
        </div>
      </template>
    </SettingCard>
  </div>
</template>
