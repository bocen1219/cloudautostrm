<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { CalendarCheck, Loader2, RefreshCw } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Badge } from '@/components/ui/badge'
import { ToggleSwitch } from '@/components/ui/toggle-switch'
import HdhiveAccountSection from '@/components/business/settings/system/HdhiveAccountSection.vue'
import { useToast } from '@/composables/useToast'
import { TASK_RUN, TASK_WRITE } from '@/constants/permissions'
import { useAuthStore } from '@/stores/auth'
import { useResourceSearchSourcesQuery } from '@/hooks/queries/settings'
import { usePatchResourceSearchSourceMutation } from '@/hooks/mutations/settings'
import { checkinJuyingSource, checkinRe0Source } from '@/api/resourceSearch'
import { formatTime } from '@/lib/monitorOrganize'

const auth = useAuthStore()
const { toast } = useToast()
const canWrite = computed(() => auth.permissions.includes(TASK_WRITE))
const canRun = computed(() => auth.permissions.includes(TASK_RUN))

const { data: rsData, isFetching, refetch } = useResourceSearchSourcesQuery()
const patchMutation = usePatchResourceSearchSourceMutation()

const checkingJuying = ref(false)
const checkingRe0 = ref(false)
const state = reactive({
  juying: {
    enabled: false,
    configured: false,
    checkin_enabled: true,
    last_checkin_at: '' as string | null,
    last_checkin_result: '' as string | null,
  },
  re0: {
    enabled: false,
    configured: false,
    checkin_enabled: true,
    checkin_is_gambler: false,
    last_checkin_at: '' as string | null,
    last_checkin_result: '' as string | null,
  },
})

watch(
  rsData,
  (payload) => {
    // GET /resource-search/sources 返回 { sources: [...] }（非数组），直接迭代对象会抛 TypeError 致状态永不回填
    for (const item of payload?.sources || []) {
      if (item.key === 'juying') {
        state.juying.enabled = Boolean(item.enabled)
        state.juying.configured = Boolean(item.configured)
        state.juying.checkin_enabled = Boolean(item.checkin_enabled ?? true)
        state.juying.last_checkin_at = item.last_checkin_at || null
        state.juying.last_checkin_result = item.last_checkin_result || null
      } else if (item.key === 're0') {
        state.re0.enabled = Boolean(item.enabled)
        state.re0.configured = Boolean(item.configured)
        state.re0.checkin_enabled = Boolean(item.checkin_enabled ?? true)
        state.re0.checkin_is_gambler = Boolean(item.checkin_is_gambler)
        state.re0.last_checkin_at = item.last_checkin_at || null
        state.re0.last_checkin_result = item.last_checkin_result || null
      }
    }
  },
  { immediate: true },
)

async function toggleSourceCheckin(key: 'juying' | 're0', nextVal: boolean) {
  if (!canWrite.value) return
  try {
    await patchMutation.mutateAsync({ key, payload: { checkin_enabled: nextVal } })
    state[key].checkin_enabled = nextVal
    toast.success(`${key === 'juying' ? '聚影' : 'RE0'}每日自动签到已${nextVal ? '开启' : '关闭'}`)
    await refetch()
  } catch (err: any) {
    toast.error(err?.response?.data?.message || '更新签到开关失败')
  }
}

async function runJuyingCheckin() {
  if (!canRun.value || checkingJuying.value) return
  checkingJuying.value = true
  try {
    const res = await checkinJuyingSource()
    if (res.ok) toast.success(res.message || '聚影签到成功')
    else toast.error(res.message || '聚影签到失败')
    await refetch()
  } catch (err: any) {
    toast.error(err?.response?.data?.message || '聚影签到请求失败')
  } finally {
    checkingJuying.value = false
  }
}

async function runRe0Checkin() {
  if (!canRun.value || checkingRe0.value) return
  checkingRe0.value = true
  try {
    const res = await checkinRe0Source(state.re0.checkin_is_gambler)
    if (res.ok) toast.success(res.message || 'RE0 签到成功')
    else toast.error(res.message || 'RE0 签到失败')
    await refetch()
  } catch (err: any) {
    toast.error(err?.response?.data?.message || 'RE0 签到请求失败')
  } finally {
    checkingRe0.value = false
  }
}
</script>

<template>
  <div class="space-y-5">
    <div class="rounded-2xl border border-[hsl(var(--border)/0.8)] bg-[hsl(var(--muted)/0.25)] p-4 space-y-3">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div class="text-sm font-semibold text-[hsl(var(--foreground))]">聚影 / RE0 每日自动签到</div>
          <p class="mt-0.5 text-xs text-[hsl(var(--muted-foreground))]">
            每天 08:17 自动执行已启用且已配置凭证的站点签到；需先在「TMDB、搜源与 AI」填好对应站点凭证。
          </p>
        </div>
        <Button variant="outline" size="sm" :disabled="isFetching" @click="refetch()">
          <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': isFetching }" />
        </Button>
      </div>

      <div class="grid gap-3 sm:grid-cols-2">
        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3 space-y-2.5 text-xs">
          <div class="flex items-center justify-between gap-2">
            <div class="flex items-center gap-2 font-semibold text-[hsl(var(--foreground))]">
              <span>聚影 (jying.top)</span>
              <Badge :variant="state.juying.configured ? 'default' : 'outline'" class="text-[10px]">
                {{ state.juying.configured ? '已配置' : '未配置' }}
              </Badge>
            </div>
            <ToggleSwitch
              :model-value="state.juying.checkin_enabled"
              :disabled="!canWrite || !state.juying.enabled"
              @update:model-value="(v: boolean) => toggleSourceCheckin('juying', v)"
            />
          </div>
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
            <span v-if="state.juying.last_checkin_at">上次：{{ formatTime(state.juying.last_checkin_at) }}</span>
            <span v-else>暂无签到记录</span>
            <div v-if="state.juying.last_checkin_result" class="mt-0.5 truncate">
              {{ state.juying.last_checkin_result }}
            </div>
          </div>
          <div>
            <Button
              size="sm"
              variant="outline"
              class="h-7 text-xs"
              :disabled="!canRun || !state.juying.configured || checkingJuying"
              @click="runJuyingCheckin"
            >
              <Loader2 v-if="checkingJuying" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <CalendarCheck v-else class="mr-1 h-3.5 w-3.5" />
              立即签到
            </Button>
          </div>
        </div>

        <div class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3 space-y-2.5 text-xs">
          <div class="flex items-center justify-between gap-2">
            <div class="flex items-center gap-2 font-semibold text-[hsl(var(--foreground))]">
              <span>RE0 (re0.me)</span>
              <Badge :variant="state.re0.configured ? 'default' : 'outline'" class="text-[10px]">
                {{ state.re0.configured ? '已配置' : '未配置' }}
              </Badge>
            </div>
            <ToggleSwitch
              :model-value="state.re0.checkin_enabled"
              :disabled="!canWrite || !state.re0.enabled"
              @update:model-value="(v: boolean) => toggleSourceCheckin('re0', v)"
            />
          </div>
          <div class="text-[11px] text-[hsl(var(--muted-foreground))]">
            <span v-if="state.re0.last_checkin_at">上次：{{ formatTime(state.re0.last_checkin_at) }}</span>
            <span v-else>暂无签到记录</span>
            <div v-if="state.re0.last_checkin_result" class="mt-0.5 truncate">
              {{ state.re0.last_checkin_result }}
            </div>
          </div>
          <div>
            <Button
              size="sm"
              variant="outline"
              class="h-7 text-xs"
              :disabled="!canRun || !state.re0.configured || checkingRe0"
              @click="runRe0Checkin"
            >
              <Loader2 v-if="checkingRe0" class="mr-1 h-3.5 w-3.5 animate-spin" />
              <CalendarCheck v-else class="mr-1 h-3.5 w-3.5" />
              立即签到
            </Button>
          </div>
        </div>
      </div>
    </div>

    <div id="hdhive-accounts">
      <HdhiveAccountSection />
    </div>
  </div>
</template>
