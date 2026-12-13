<script setup lang="ts">
import { computed, onBeforeUnmount, reactive, watch } from 'vue'
import { CheckCircle2, QrCode, RefreshCw, Smartphone } from 'lucide-vue-next'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import {
  pollPreCreateQrcodeAuth,
  sendDriveAccountSms,
  startPreCreateQrcodeAuth,
  startPreCreateSmsAuth,
  submitDriveAccountCaptcha,
  submitPreCreateSmsAuth,
} from '@/api/extensions'
import {
  CLOUD115_CLIENT_OPTIONS,
  extractErrorMessage,
  parseAuthChallenge,
  qrcodeGuideText,
  supportsQrcodeAuth,
  supportsQrcodeClientType,
  supportsSmsLoginAuth,
  supportsTvQrcodeAuth,
} from '@/lib/driveAuth'

const props = defineProps<{
  driveType: string
  config: Record<string, any>
  disabled?: boolean
}>()

const emit = defineEmits<{
  (e: 'patch-config', patch: Record<string, any>): void
  (e: 'auth-confirmed', kind: 'qrcode' | 'sms'): void
  (e: 'error', msg: string): void
}>()

const canQr = computed(() => supportsQrcodeAuth(props.driveType))
const canSms = computed(() => supportsSmsLoginAuth(props.driveType))
const hasClientType = computed(() => supportsQrcodeClientType(props.driveType))
const isTvDrive = computed(() => supportsTvQrcodeAuth(props.driveType))

const qrState = reactive({
  loading: false,
  polling: false,
  sessionId: '',
  imageSrc: '',
  status: '',
  message: '',
  confirmed: false,
  clientType: 'web',
  remainingSeconds: null as number | null,
  retryDelay: 0,
})
let qrTimer: number | null = null
let qrCountdownTimer: number | null = null
let qrPollGen = 0

const qrCountdownText = computed(() => {
  if (qrState.remainingSeconds === null) return ''
  const secs = Math.max(0, qrState.remainingSeconds)
  const mins = Math.floor(secs / 60)
  const rem = secs % 60
  return `${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`
})

function clearQrPollTimer() {
  if (qrTimer !== null) {
    window.clearTimeout(qrTimer)
    qrTimer = null
  }
}

function stopQrPoll() {
  qrPollGen += 1
  clearQrPollTimer()
  if (qrCountdownTimer !== null) {
    window.clearInterval(qrCountdownTimer)
    qrCountdownTimer = null
  }
}

function resetQr() {
  stopQrPoll()
  qrState.loading = false
  qrState.polling = false
  qrState.sessionId = ''
  qrState.imageSrc = ''
  qrState.status = ''
  qrState.message = ''
  qrState.confirmed = false
  qrState.remainingSeconds = null
  qrState.retryDelay = 0
}

function startQrCountdown(payload?: Record<string, any>) {
  if (qrCountdownTimer !== null) {
    window.clearInterval(qrCountdownTimer)
    qrCountdownTimer = null
  }
  const nowSec = Math.floor(Date.now() / 1000)
  let secs = 300
  if (typeof payload?.expires_at === 'number' && payload.expires_at > nowSec) {
    secs = payload.expires_at - nowSec
  } else if (typeof payload?.expires_in === 'number' && payload.expires_in > 0) {
    secs = Math.floor(payload.expires_in)
  }
  qrState.remainingSeconds = secs
  qrCountdownTimer = window.setInterval(() => {
    if (qrState.remainingSeconds === null) return
    if (qrState.remainingSeconds <= 1) {
      qrState.remainingSeconds = 0
      stopQrPoll()
      qrState.status = 'EXPIRED'
      qrState.message = '二维码已过期，请点击刷新二维码重试'
      return
    }
    qrState.remainingSeconds -= 1
  }, 1000)
}

function scheduleQrPoll(delayMs: number, gen: number) {
  clearQrPollTimer()
  if (gen !== qrPollGen || !qrState.sessionId || qrState.confirmed || qrState.remainingSeconds === 0) return
  qrTimer = window.setTimeout(() => {
    qrTimer = null
    void pollQrOnce(gen)
  }, delayMs)
}

async function pollQrOnce(gen = qrPollGen) {
  if (gen !== qrPollGen || !qrState.sessionId || qrState.polling || qrState.confirmed || qrState.remainingSeconds === 0) {
    return
  }
  const activeSessionId = qrState.sessionId
  qrState.polling = true
  let nextDelay: number | null = 2000
  try {
    const res = await pollPreCreateQrcodeAuth(activeSessionId, { wait: 0 })
    if (gen !== qrPollGen || qrState.sessionId !== activeSessionId) {
      nextDelay = null
      return
    }
    qrState.retryDelay = 0
    qrState.status = res.status || ''
    qrState.message = res.message || ''
    if (res.confirmed) {
      stopQrPoll()
      qrState.confirmed = true
      qrState.sessionId = ''
      qrState.remainingSeconds = null
      nextDelay = null
      if (res.config_patch && typeof res.config_patch === 'object') {
        emit('patch-config', res.config_patch)
      }
      emit('auth-confirmed', 'qrcode')
      return
    }
    const upper = String(res.status || '').toUpperCase()
    if (upper === 'EXPIRED' || upper === 'CANCELED') {
      stopQrPoll()
      nextDelay = null
      return
    }
  } catch (e: any) {
    if (gen !== qrPollGen || qrState.sessionId !== activeSessionId) {
      nextDelay = null
      return
    }
    const httpStatus = Number(e?.response?.status || 0)
    if (httpStatus === 410) {
      stopQrPoll()
      qrState.remainingSeconds = 0
      qrState.status = 'EXPIRED'
      qrState.message = extractErrorMessage(e, '二维码已过期，请点击刷新二维码重试')
      nextDelay = null
      return
    }
    if (httpStatus === 401 || httpStatus === 403 || httpStatus === 404) {
      stopQrPoll()
      qrState.message = extractErrorMessage(e, '扫码会话已失效，请点击刷新二维码重试')
      nextDelay = null
      return
    }
    qrState.retryDelay = Math.min((qrState.retryDelay || 1000) * 2, 8000)
    qrState.message = '网络波动，正在自动重试…'
    nextDelay = qrState.retryDelay
  } finally {
    qrState.polling = false
    if (nextDelay !== null && gen === qrPollGen && qrState.sessionId && !qrState.confirmed && qrState.remainingSeconds !== 0) {
      scheduleQrPoll(nextDelay, gen)
    }
  }
}

async function startQr() {
  if (!props.driveType) return
  resetQr()
  const gen = qrPollGen
  qrState.loading = true
  try {
    const res = await startPreCreateQrcodeAuth({
      drive_type: props.driveType,
      client_type: hasClientType.value ? qrState.clientType : undefined,
      config: JSON.parse(JSON.stringify(props.config || {})),
    })
    if (gen !== qrPollGen) return
    qrState.sessionId = String(res.session_id || '')
    qrState.imageSrc = String(res.payload?.qrcode_image || res.payload?.qrcode_url || '')
    qrState.status = String(res.payload?.status || 'NEW')
    qrState.message = String(res.payload?.message || '请使用手机网盘 App 扫码确认')
    startQrCountdown(res.payload)
    scheduleQrPoll(2000, gen)
  } catch (e) {
    emit('error', extractErrorMessage(e, '获取二维码失败，可展开下方手动填写凭证'))
  } finally {
    qrState.loading = false
  }
}

// SMS pre-create auth
const smsState = reactive({
  phone: '',
  sessionPhone: '',
  code: '',
  sessionId: '',
  sending: false,
  submitting: false,
  cooldown: 0,
  confirmed: false,
  captchaSessionId: '',
  captchaImageBase64: '',
  captchaCode: '',
  captchaSubmitting: false,
  hint: '',
})
let smsCooldownTimer: number | null = null

function stopSmsCooldown() {
  if (smsCooldownTimer !== null) {
    window.clearInterval(smsCooldownTimer)
    smsCooldownTimer = null
  }
}

function startSmsCooldown(seconds = 60) {
  stopSmsCooldown()
  smsState.cooldown = Math.max(1, Math.floor(seconds || 60))
  smsCooldownTimer = window.setInterval(() => {
    if (smsState.cooldown <= 1) {
      smsState.cooldown = 0
      stopSmsCooldown()
    } else {
      smsState.cooldown -= 1
    }
  }, 1000)
}

function resetSms() {
  stopSmsCooldown()
  smsState.phone = ''
  smsState.sessionPhone = ''
  smsState.code = ''
  smsState.sessionId = ''
  smsState.sending = false
  smsState.submitting = false
  smsState.cooldown = 0
  smsState.confirmed = false
  smsState.captchaSessionId = ''
  smsState.captchaImageBase64 = ''
  smsState.captchaCode = ''
  smsState.captchaSubmitting = false
  smsState.hint = ''
}

async function handleSendSms() {
  const phone = smsState.phone.trim()
  if (!phone) {
    emit('error', '请先输入 11 位绑定手机号')
    return
  }
  if (smsState.sessionId && smsState.sessionPhone && smsState.sessionPhone !== phone) {
    smsState.sessionId = ''
    smsState.code = ''
  }
  smsState.sending = true
  smsState.confirmed = false
  emit('error', '')
  try {
    if (!smsState.sessionId) {
      const started = await startPreCreateSmsAuth({
        drive_type: props.driveType,
        phone,
        config: JSON.parse(JSON.stringify(props.config || {})),
      })
      smsState.sessionId = String(started.session_id || '')
      smsState.sessionPhone = phone
      smsState.hint = String(started.payload?.hint || '')
    }
    const res = await sendDriveAccountSms(smsState.sessionId, { phone })
    startSmsCooldown(Number(res?.cooldown_seconds || 60))
  } catch (e) {
    const challenge = parseAuthChallenge(e)
    if (challenge && challenge.method === 'captcha') {
      smsState.captchaSessionId = challenge.session_id
      smsState.captchaImageBase64 = String(challenge.payload?.image_base64 || '')
      smsState.captchaCode = ''
      return
    }
    smsState.sessionId = ''
    smsState.sessionPhone = ''
    emit('error', extractErrorMessage(e, '发送短信验证码失败'))
  } finally {
    smsState.sending = false
  }
}

async function handleSubmitSmsCaptcha() {
  if (!smsState.captchaSessionId || !smsState.captchaCode.trim()) return
  smsState.captchaSubmitting = true
  emit('error', '')
  try {
    await submitDriveAccountCaptcha(smsState.captchaSessionId, smsState.captchaCode.trim())
    smsState.captchaSessionId = ''
    smsState.captchaImageBase64 = ''
    smsState.captchaCode = ''
  } catch (e) {
    const challenge = parseAuthChallenge(e)
    if (challenge && challenge.method === 'sms') {
      smsState.sessionId = challenge.session_id
      smsState.captchaSessionId = ''
      smsState.captchaImageBase64 = ''
      smsState.captchaCode = ''
      startSmsCooldown(Number(challenge.payload?.cooldown_seconds || 60))
      return
    }
    emit('error', extractErrorMessage(e, '图形验证码校验失败'))
  } finally {
    smsState.captchaSubmitting = false
  }
}

async function handleSubmitSms() {
  if (!smsState.sessionId || !smsState.code.trim()) return
  smsState.submitting = true
  emit('error', '')
  try {
    const res = await submitPreCreateSmsAuth(smsState.sessionId, smsState.code.trim())
    const patch: Record<string, any> = {}
    for (const [k, v] of Object.entries(res.config_patch || {})) {
      if (v !== undefined && v !== null && String(v).trim() !== '') {
        patch[k] = v
      }
    }
    if (smsState.phone && !patch.username && props.driveType !== 'guangya') {
      patch.username = smsState.phone
    }
    emit('patch-config', patch)
    smsState.confirmed = true
    smsState.sessionId = ''
    smsState.sessionPhone = ''
    smsState.code = ''
    stopSmsCooldown()
    smsState.cooldown = 0
    emit('auth-confirmed', 'sms')
  } catch (e: any) {
    const httpStatus = Number(e?.response?.status || 0)
    if (httpStatus === 410 || httpStatus === 404) {
      smsState.sessionId = ''
      smsState.sessionPhone = ''
    }
    emit('error', extractErrorMessage(e, '短信验证码校验失败'))
  } finally {
    smsState.submitting = false
  }
}

watch(
  () => props.driveType,
  (code) => {
    resetQr()
    resetSms()
    if (code && supportsQrcodeAuth(code)) {
      void startQr()
    }
  },
  { immediate: true },
)

onBeforeUnmount(() => {
  stopQrPoll()
  stopSmsCooldown()
})
</script>

<template>
  <div v-if="canQr || canSms" class="space-y-3">
    <!-- 扫码登录 -->
    <div
      v-if="canQr"
      class="space-y-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/0.3)] p-3.5"
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
          <QrCode class="h-4 w-4 text-[hsl(var(--primary))]" />
          <span>{{ isTvDrive ? 'TV 扫码获取凭证' : '手机扫码一键登录（推荐）' }}</span>
        </div>
        <div class="flex items-center gap-1.5">
          <select
            v-if="hasClientType"
            v-model="qrState.clientType"
            class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
            :disabled="disabled"
            @change="startQr"
          >
            <option v-for="opt in CLOUD115_CLIENT_OPTIONS" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
          <Button
            type="button"
            size="sm"
            variant="outline"
            class="h-7 px-2.5 text-xs"
            :disabled="disabled || qrState.loading"
            @click="startQr"
          >
            <RefreshCw v-if="qrState.loading" class="mr-1 h-3 w-3 animate-spin" />
            <QrCode v-else class="mr-1 h-3 w-3" />
            {{ qrState.imageSrc ? '刷新二维码' : '生成二维码' }}
          </Button>
        </div>
      </div>

      <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
        {{ qrcodeGuideText(driveType) }}
      </p>

      <div
        v-if="qrState.confirmed"
        class="flex items-center gap-2 rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300"
      >
        <CheckCircle2 class="h-4 w-4 shrink-0" />
        <span>扫码成功！登录凭证已自动填入，直接点击下方「添加并继续」即可。</span>
      </div>

      <div v-else-if="qrState.imageSrc" class="flex flex-col items-center gap-2 py-1">
        <img
          :src="qrState.imageSrc"
          alt="网盘登录二维码"
          class="h-[168px] w-[168px] rounded-lg border border-[hsl(var(--border))] bg-white p-1.5 object-contain"
        />
        <div class="text-xs font-medium text-[hsl(var(--foreground))]">
          {{ qrState.message || qrState.status || '等待扫码' }}
        </div>
        <div
          v-if="qrCountdownText"
          class="font-mono text-[11px]"
          :class="(qrState.remainingSeconds ?? 0) <= 30 ? 'text-amber-500' : 'text-[hsl(var(--muted-foreground))]'"
        >
          {{ (qrState.remainingSeconds ?? 0) > 0 ? `有效期剩余 ${qrCountdownText}` : '二维码已过期，请点击上方「刷新二维码」' }}
        </div>
      </div>
    </div>

    <!-- 短信验证码登录 -->
    <div
      v-if="canSms"
      class="space-y-2.5 rounded-xl border border-sky-500/30 bg-sky-500/5 p-3.5"
    >
      <div class="flex items-center gap-1.5 text-xs font-semibold text-[hsl(var(--foreground))]">
        <Smartphone class="h-4 w-4 text-sky-500" />
        <span>手机号 + 短信验证码一键登录</span>
      </div>
      <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
        {{ smsState.hint || '填写绑定手机号并获取验证码，校验通过后自动填入登录凭证。' }}
      </p>

      <div
        v-if="smsState.confirmed"
        class="flex items-center gap-2 rounded-lg border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-300"
      >
        <CheckCircle2 class="h-4 w-4 shrink-0" />
        <span>短信验证成功！登录凭证已自动填入，点击下方「添加并继续」即可。</span>
      </div>

      <div v-else class="space-y-2">
        <div class="flex gap-2">
          <Input
            v-model="smsState.phone"
            type="tel"
            inputmode="numeric"
            maxlength="16"
            placeholder="输入 11 位手机号"
            class="h-8 flex-1 text-xs"
            :disabled="disabled"
          />
          <Button
            type="button"
            size="sm"
            variant="outline"
            class="h-8 shrink-0 min-w-[100px] text-xs"
            :disabled="disabled || smsState.sending || smsState.cooldown > 0"
            @click="handleSendSms"
          >
            {{ smsState.sending ? '发送中...' : smsState.cooldown > 0 ? `${smsState.cooldown}s 后重发` : '获取验证码' }}
          </Button>
        </div>

        <div
          v-if="smsState.captchaSessionId"
          class="flex flex-wrap items-center gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 p-2"
        >
          <img
            v-if="smsState.captchaImageBase64"
            :src="`data:image/png;base64,${smsState.captchaImageBase64}`"
            alt="图形验证码"
            class="h-9 rounded border border-[hsl(var(--border))] bg-white object-contain"
          />
          <Input
            v-model="smsState.captchaCode"
            placeholder="输入图形验证码"
            class="h-8 flex-1 text-xs"
            @keyup.enter="handleSubmitSmsCaptcha"
          />
          <Button
            type="button"
            size="sm"
            class="h-8 text-xs"
            :disabled="smsState.captchaSubmitting || !smsState.captchaCode.trim()"
            @click="handleSubmitSmsCaptcha"
          >
            {{ smsState.captchaSubmitting ? '校验中...' : '确认图形码' }}
          </Button>
        </div>

        <div v-if="smsState.sessionId" class="flex gap-2">
          <Input
            v-model="smsState.code"
            inputmode="numeric"
            maxlength="10"
            placeholder="输入收到的短信验证码"
            class="h-8 flex-1 text-xs"
            @keyup.enter="smsState.code.trim() && !smsState.submitting && handleSubmitSms()"
          />
          <Button
            type="button"
            size="sm"
            class="h-8 shrink-0 text-xs"
            :disabled="disabled || smsState.submitting || !smsState.code.trim()"
            @click="handleSubmitSms"
          >
            {{ smsState.submitting ? '验证中...' : '验证并填入' }}
          </Button>
        </div>
      </div>
    </div>
  </div>
</template>
