<script setup lang="ts">
import BaseModal from '@/components/ui/BaseModal.vue'
import OpenListDriveForm from '@/components/business/settings/OpenListDriveForm.vue'
import { computed, watch, reactive, ref, onBeforeUnmount } from 'vue'
import { useRouter } from 'vue-router'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Eye, EyeOff, X, BookOpen, RefreshCw, QrCode, CheckCircle2, Search, ArrowLeft, Smartphone, FolderOpen, Folder, FolderPlus, ChevronRight, ChevronDown, Loader2, Sparkles } from 'lucide-vue-next'
import { browseStorageDir, fetchStorageSources, mkdirInStorage } from '@/api/organizeHub'
import type { StorageEntryItem } from '@/types/organizeHub'
import {
  fetchCloud189Families,
  fetchDriveAccountReferences,
  fetchDriveScanProfiles,
  pollPreCreateQrcodeAuth,
  previewBrowseDriveAccountDirs,
  sendDriveAccountSms,
  startPreCreateQrcodeAuth,
  startPreCreateSmsAuth,
  submitDriveAccountCaptcha,
  submitPreCreateSmsAuth,
} from '@/api/extensions'
import DriveIcon from '@/components/business/drive/DriveIcon.vue'
import { driveCaps, driveLoginHint } from '@/components/business/drive/driveUiMeta'
import SecondDriveIntentWizard, {
  type SecondDriveIntentChoice,
  type SecondDriveIntentKind,
} from './SecondDriveIntentWizard.vue'
import { useToast } from '@/composables/useToast'
import {
  buildNewDriveAccountConfig,
  CLOUD115_CLIENT_OPTIONS,
  extractErrorMessage,
  parseAuthChallenge,
  qrcodeGuideText,
  supportsDualWebTvQrcode,
  supportsQrcodeAuth,
  supportsQrcodeClientType,
  supportsSmsLoginAuth,
  supportsTvQrcodeAuth,
} from '@/lib/driveAuth'
import type {
  Cloud189FamilyItem,
  Cloud189StorageSpace,
  ConfigFieldItem,
  DriveAccountItem,
  DriveAccountRole,
  DriveScanProfileItem,
  DriveTypeItem,
  MasterPlaybackPolicy,
  OffloadMode,
} from '@/types/extensions'

interface Props {
  open: boolean
  editAccount?: DriveAccountItem | null
  driveTypes: DriveTypeItem[]
  accounts?: DriveAccountItem[]
  submitting?: boolean
}

const props = withDefaults(defineProps<Props>(), {
  editAccount: null,
  accounts: () => [],
  submitting: false,
})

const emit = defineEmits<{
  close: []
  save: [payload: {
    name: string
    drive_type: string
    config: Record<string, any>
    enabled: boolean
    is_default: boolean
    priority: number
    capacity_warning_threshold: number
    promote_master_account_id?: number | null
    second_drive_intent?: SecondDriveIntentKind | null
  }]
}>()

const secondDriveIntent = ref<SecondDriveIntentKind | null>(null)
const promoteMasterAccountId = ref<number | null>(null)
const isFirstAccountCreate = computed(() => !props.editAccount && (props.accounts || []).length === 0)

const CAS_BACKUP_ROLE_DRIVES = new Set(['cloud189', '115', 'cloud139', '123pan', 'quark', 'uc', 'aliyun'])
const casAutoClearedDirs = ref(false)
const switchedFromCasBackup = ref(false)
const missingDirsConfirmOpen = ref(false)
const overlapDirsConfirmOpen = ref(false)
const businessDirsSectionRef = ref<HTMLElement | null>(null)

function clearBusinessAndScanPathsForCasBackup(): boolean {
  const hadAny = Boolean(
    String(state.default_transfer_dir || '').trim() ||
      String(state.default_library_root || '').trim() ||
      String(state.configData.lsdir_cache_path ?? '').trim() ||
      String(state.configData.static_lsdir_cache_path ?? '').trim() ||
      String(state.configData.strm_scan_path ?? '').trim() ||
      String(state.configData['302_path'] ?? '').trim(),
  )
  state.default_transfer_dir = ''
  state.default_library_root = ''
  for (const key of ['lsdir_cache_path', 'static_lsdir_cache_path', 'strm_scan_path', '302_path']) {
    if (key in state.configData) {
      state.configData[key] = ''
    }
  }
  return hadAny
}

function selectAccountRole(nextRole: DriveAccountRole) {
  const prevRole = state.account_role
  state.account_role = nextRole
  if (nextRole === 'cas_backup') {
    state.master_account_id = ''
    promoteMasterAccountId.value = null
    switchedFromCasBackup.value = false
    const cleared = clearBusinessAndScanPathsForCasBackup()
    if (cleared) {
      casAutoClearedDirs.value = true
      toast.info('已自动清空原业务目录与自定义扫盘路径，点击保存后生效')
    }
    return
  }
  casAutoClearedDirs.value = false
  if (prevRole === 'cas_backup' && (nextRole === 'standalone' || nextRole === 'master')) {
    switchedFromCasBackup.value = true
  }
}

function handleSelectSecondDriveIntent(choice: SecondDriveIntentChoice) {
  secondDriveIntent.value = choice.kind
  if (choice.kind === 'same_sub_player' && choice.promoteMasterAccountId) {
    selectAccountRole('sub_player')
    state.master_account_id = String(choice.promoteMasterAccountId)
    promoteMasterAccountId.value = choice.promoteMasterAccountId
    if (String(state.drive_type || '').toLowerCase() === 'cloud189') {
      if (choice.inheritCloud189FamilyId) {
        state.storage_space = 'family'
        state.configData.family_id = choice.inheritCloud189FamilyId
      } else {
        state.storage_space = 'personal'
      }
    }
  } else if (choice.kind === 'cross_cas_backup') {
    selectAccountRole('cas_backup')
  } else {
    selectAccountRole('standalone')
    state.master_account_id = ''
    promoteMasterAccountId.value = null
  }
}

const state = reactive({
  name: '',
  drive_type: '',
  configData: {} as Record<string, any>,
  enabled: true,
  is_default: false,
  priority: 100,
  dl2_weight: 100,
  dl2_max_qps: '' as string | number,
  dl2_daily_redirect_limit: '' as string | number,
  account_group: '',
  account_role: 'standalone' as DriveAccountRole,
  master_account_id: '' as string | number,
  master_playback_policy: 'master_fallback_only' as MasterPlaybackPolicy,
  offload_mode: 'auto' as OffloadMode,
  replica_cache_dir: '/_cloudautostrm_play_cache',
  replica_quota_gb: 200 as string | number,
  storage_space: 'personal' as Cloud189StorageSpace,
  proxy_url: '',
  clear_proxy: false,
  existing_proxy_masked: '',
  scan_rps: '' as string | number,
  scan_concurrency: '' as string | number,
  default_transfer_dir: '',
  default_library_root: '',
  capacity_warning_threshold: 85,
  step: 'pick' as 'pick' | 'config',
  driveKeyword: '',
})
watch(
  () => [props.open, state.drive_type, props.editAccount?.id] as const,
  () => {
    secondDriveIntent.value = null
    promoteMasterAccountId.value = null
  },
)
const renameRefsHint = ref('')
const driveScanProfiles = ref<Record<string, DriveScanProfileItem>>({})
const activeDriveScanProfile = computed<DriveScanProfileItem | null>(() => {
  const key = String(state.drive_type || '').trim().toLowerCase()
  return driveScanProfiles.value[key] || null
})
let scanProfilesLoaded = false
async function ensureScanProfilesLoaded() {
  if (scanProfilesLoaded) return
  scanProfilesLoaded = true
  try {
    driveScanProfiles.value = await fetchDriveScanProfiles()
  } catch {
    scanProfilesLoaded = false
  }
}

// v2.41.3 / v2.57.3: 账号默认业务目录可视化点选器（编辑态优先缓存 0 风控，新建扫码/填凭据或改凭据后立刻可实时预览选目录）
const dirPicker = reactive({
  open: false,
  mode: 'saved' as 'saved' | 'preview',
  targetField: 'default_transfer_dir' as 'default_transfer_dir' | 'default_library_root',
  loading: false,
  fallbackNotice: '',
  fatalError: '',
  sourceKey: '',
  currentPath: '/',
  items: [] as StorageEntryItem[],
  fromCache: false,
  truncated: false,
  mkdirOpen: false,
  mkdirName: '',
  mkdirSubmitting: false,
})
let dirPickerReqSeq = 0

function closeDirPicker() {
  dirPickerReqSeq += 1
  dirPicker.open = false
  dirPicker.loading = false
  dirPicker.mkdirOpen = false
  dirPicker.mkdirName = ''
  dirPicker.mkdirSubmitting = false
}

async function submitDirPickerMkdir() {
  const cleanName = String(dirPicker.mkdirName || '')
    .trim()
    .replace(/\\/g, '/')
    .replace(/^\/+|\/+$/g, '')
  if (!cleanName || cleanName.includes('/') || cleanName === '.' || cleanName === '..') {
    toast.error('请输入有效的单级文件夹名（不能包含 /）')
    return
  }
  const base = dirPicker.currentPath === '/' ? '' : dirPicker.currentPath.replace(/\/+$/, '')
  const createdPath = `${base}/${cleanName}`
  if (dirPicker.mode === 'saved' && dirPicker.sourceKey) {
    dirPicker.mkdirSubmitting = true
    try {
      await mkdirInStorage({
        source_key: dirPicker.sourceKey,
        parent_path: dirPicker.currentPath || '/',
        name: cleanName,
      })
      dirPicker.mkdirOpen = false
      dirPicker.mkdirName = ''
      toast.success(`已在云盘新建目录 ${createdPath}`)
      await loadDirPickerPath(dirPicker.currentPath || '/', true)
    } catch (e) {
      toast.error(extractErrorMessage(e, '新建文件夹失败'))
    } finally {
      dirPicker.mkdirSubmitting = false
    }
    return
  }
  // 预览态（新账号尚未保存落库）：直接预填该路径，首次转存/整理自动建目录
  dirPicker.mkdirOpen = false
  dirPicker.mkdirName = ''
  confirmDirPicker(createdPath)
  toast.success(`已填入 ${createdPath}（保存并完成首次探测后会自动在云盘创建）`)
}

const NON_CONNECTION_CONFIG_KEYS = new Set([
  'default_transfer_dir',
  'default_library_root',
  'lsdir_cache_path',
  'static_lsdir_cache_path',
  'strm_scan_path',
  'strm_output_subdir',
  '302_path',
  'dl2_weight',
  'dl2_max_qps',
  'dl2_daily_redirect_limit',
  'account_group',
  'account_role',
  'master_account_id',
  'master_playback_policy',
  'offload_mode',
  'replica_cache_dir',
  'replica_quota_gb',
  'storage_space',
  'scan_rps',
  'scan_concurrency',
  'life_delta_enabled',
  'life_realtime_enabled',
  'life_poll_interval',
  'recycle_enabled',
  'recycle_keep_days',
  'recycle_password',
  'auto_clean_recycle',
])

function hasEditedConnectionConfig(): boolean {
  if (!props.editAccount) return false
  const orig = (props.editAccount.config || {}) as Record<string, any>
  const cur = (state.configData || {}) as Record<string, any>
  const allKeys = new Set([...Object.keys(orig), ...Object.keys(cur)])
  for (const key of allKeys) {
    if (NON_CONNECTION_CONFIG_KEYS.has(key)) continue
    const origVal = orig[key] === undefined || orig[key] === null ? '' : String(orig[key]).trim()
    const curVal = cur[key] === undefined || cur[key] === null ? '' : String(cur[key]).trim()
    if (curVal !== origVal) return true
  }
  return false
}

function isSuspiciousLocalDrivePath(raw: string): boolean {
  const text = String(raw || '').trim()
  if (!text) return false
  if (/^[A-Za-z]:/.test(text)) return true
  return /^\/(?:vol\d+|mnt|media\/strm|home|Users|app|var|etc|tmp|opt|srv|root)(?:\/|$)/i.test(text)
}

const suspiciousLocalDirFields = computed(() => {
  const hits: string[] = []
  if (isSuspiciousLocalDrivePath(state.default_transfer_dir)) hits.push('默认转存目录')
  if (isSuspiciousLocalDrivePath(state.default_library_root)) hits.push('默认媒体库根目录')
  return hits
})

const rootSlashDirFields = computed(() => {
  const hits: string[] = []
  if (state.default_transfer_dir.trim() === '/') hits.push('默认转存目录')
  if (state.default_library_root.trim() === '/') hits.push('默认媒体库根目录')
  return hits
})

const canBrowseCloudDirs = computed(() =>
  Boolean(
    isEditing.value ||
      qrState.confirmed ||
      smsState.confirmed ||
      hasFilledLoginCredentials(state.configData),
  ),
)

function buildPreviewBrowseConfig(): Record<string, any> {
  const cfg = cloneConfig(state.configData)
  const rawProxy = String(state.proxy_url || '').trim()
  if (state.clear_proxy) {
    cfg.proxy_url = ''
  } else if (rawProxy) {
    cfg.proxy_url = rawProxy
  }
  return cfg
}

const dirPickerBreadcrumbs = computed(() => {
  const cur = String(dirPicker.currentPath || '/').trim() || '/'
  if (cur === '/') return [{ name: '根目录', path: '/' }]
  const segs = cur.split('/').filter(Boolean)
  const out = [{ name: '根目录', path: '/' }]
  let acc = ''
  for (const s of segs) {
    acc += `/${s}`
    out.push({ name: s, path: acc })
  }
  return out
})

async function loadDirPickerPath(path: string, refresh = false) {
  if (dirPicker.mode === 'saved' && !dirPicker.sourceKey) return
  const seq = ++dirPickerReqSeq
  dirPicker.loading = true
  dirPicker.fallbackNotice = ''
  dirPicker.fatalError = ''
  dirPicker.truncated = false
  const reqPath = path || '/'
  try {
    if (dirPicker.mode === 'preview') {
      const res = await previewBrowseDriveAccountDirs({
        drive_type: state.drive_type,
        config: buildPreviewBrowseConfig(),
        account_id: props.editAccount?.id,
        path: reqPath,
      })
      if (seq !== dirPickerReqSeq || !dirPicker.open) return
      dirPicker.currentPath = res.path || reqPath
      dirPicker.items = (res.items || []).map((it) => ({
        fid: it.fid || '',
        name: it.name,
        path: it.path,
        is_dir: true,
        size: 0,
        updated_at: null,
        children_count: null,
        from_cache: false,
      }))
      dirPicker.fromCache = false
      dirPicker.truncated = Boolean(res.truncated)
      return
    }
    const res = await browseStorageDir({
      source_key: dirPicker.sourceKey,
      path: reqPath,
      refresh,
      intent: 'dir_picker',
    })
    if (seq !== dirPickerReqSeq || !dirPicker.open) return
    dirPicker.currentPath = res.path || reqPath
    dirPicker.items = (res.items || []).filter((it) => it.is_dir)
    dirPicker.fromCache = Boolean(res.from_cache)
  } catch (e: any) {
    if (seq !== dirPickerReqSeq || !dirPicker.open) return
    const httpStatus = Number(e?.response?.status || 0)
    const errCode = String(e?.response?.data?.code || '')
    const isNotFound =
      errCode !== 'DRIVE_ACCOUNT_NOT_FOUND' &&
      (httpStatus === 404 || /FILE_MANAGER_PATH_NOT_FOUND|DIR_NOT_FOUND|PATH_NOT_FOUND/i.test(errCode))
    if (isNotFound && reqPath && reqPath !== '/') {
      try {
        if (dirPicker.mode === 'preview') {
          const rootRes = await previewBrowseDriveAccountDirs({
            drive_type: state.drive_type,
            config: buildPreviewBrowseConfig(),
            account_id: props.editAccount?.id,
            path: '/',
          })
          if (seq !== dirPickerReqSeq || !dirPicker.open) return
          dirPicker.currentPath = rootRes.path || '/'
          dirPicker.items = (rootRes.items || []).map((it) => ({
            fid: it.fid || '',
            name: it.name,
            path: it.path,
            is_dir: true,
            size: 0,
            updated_at: null,
            children_count: null,
            from_cache: false,
          }))
          dirPicker.fromCache = false
          dirPicker.truncated = Boolean(rootRes.truncated)
        } else {
          const rootRes = await browseStorageDir({
            source_key: dirPicker.sourceKey,
            path: '/',
            refresh: false,
            intent: 'dir_picker',
          })
          if (seq !== dirPickerReqSeq || !dirPicker.open) return
          dirPicker.currentPath = rootRes.path || '/'
          dirPicker.items = (rootRes.items || []).filter((it) => it.is_dir)
          dirPicker.fromCache = Boolean(rootRes.from_cache)
        }
        dirPicker.fallbackNotice = `原目录「${reqPath}」在云盘中不存在，已回退到根目录，请直接点选正确目录`
        return
      } catch (rootErr: any) {
        if (seq !== dirPickerReqSeq || !dirPicker.open) return
        dirPicker.fatalError = extractErrorMessage(rootErr, '读取云盘目录失败')
        dirPicker.items = []
        return
      }
    }
    dirPicker.fatalError = extractErrorMessage(e, '读取云盘目录失败')
    dirPicker.items = []
  } finally {
    if (seq === dirPickerReqSeq) {
      dirPicker.loading = false
    }
  }
}

async function openDirPicker(field: 'default_transfer_dir' | 'default_library_root') {
  if (!canBrowseCloudDirs.value) {
    toast.info('请先完成上方扫码登录或填写 Cookie / 登录凭据，即可直接点选云盘目录')
    return
  }
  const rawProxy = String(state.proxy_url || '').trim()
  if (rawProxy && !state.clear_proxy && !/^(https?|socks5h?|socks4a?):\/\//i.test(rawProxy)) {
    toast.error('独立出口代理格式无效，仅支持 http://、https://、socks5:// 或 socks5h://')
    return
  }
  const openSeq = ++dirPickerReqSeq
  dirPicker.targetField = field
  dirPicker.open = true
  dirPicker.loading = true
  dirPicker.fallbackNotice = ''
  dirPicker.fatalError = ''
  dirPicker.items = []
  dirPicker.sourceKey = ''
  dirPicker.fromCache = false
  dirPicker.truncated = false

  const rawInit = String(state[field] || '/').trim() || '/'
  const initialPath = isSuspiciousLocalDrivePath(rawInit) ? '/' : rawInit
  const preferSavedCache =
    isEditing.value &&
    !qrState.confirmed &&
    !smsState.confirmed &&
    !rawProxy &&
    !state.clear_proxy &&
    !hasEditedConnectionConfig()

  if (preferSavedCache && props.editAccount?.id) {
    try {
      const sources = await fetchStorageSources()
      if (openSeq !== dirPickerReqSeq || !dirPicker.open) return
      const matched = sources.find(
        (s) => s.storage_kind === 'cloud' && (s.account_id === props.editAccount?.id || s.account_name === props.editAccount?.name),
      )
      if (matched) {
        dirPicker.mode = 'saved'
        dirPicker.sourceKey = matched.source_key
        await loadDirPickerPath(initialPath, false)
        return
      }
    } catch {
      if (openSeq !== dirPickerReqSeq || !dirPicker.open) return
      // 存储源未就绪时自动回退到实时预览浏览
    }
  }

  dirPicker.mode = 'preview'
  await loadDirPickerPath(initialPath, true)
}

function confirmDirPicker(chosen?: string) {
  if (dirPicker.loading || dirPicker.fatalError) return
  const val = String(chosen || dirPicker.currentPath || '/').trim()
  state[dirPicker.targetField] = val === '/' ? '/' : val.replace(/\/+$/, '')
  closeDirPicker()
}

const filteredDriveTypes = computed(() => {
  const kw = state.driveKeyword.trim().toLowerCase()
  if (!kw) return props.driveTypes
  return props.driveTypes.filter(
    (d) => d.drive_name.toLowerCase().includes(kw) || d.code.toLowerCase().includes(kw),
  )
})

const autoGeneratedAccountName = ref('')
const manualCredentialsOpen = ref(false)

function generateUniqueAccountName(driveCode: string): string {
  const target = props.driveTypes.find((d) => d.code === driveCode)
  const base = String(target?.drive_name || driveCode || '网盘账号').trim()
  const used = new Set(
    (props.accounts || [])
      .filter((a) => a.id !== props.editAccount?.id)
      .map((a) => String(a.name || '').trim().toLowerCase()),
  )
  if (!used.has(base.toLowerCase())) return base
  for (let i = 2; i <= 99; i += 1) {
    const candidate = `${base}-${i}`
    if (!used.has(candidate.toLowerCase())) return candidate
  }
  return `${base}-${Date.now().toString().slice(-4)}`
}

function pickDrive(code: string) {
  state.drive_type = code
  userEdited115LifeMode.value = false
  const target = props.driveTypes.find((item) => item.code === code)
  state.configData = buildNewDriveAccountConfig(code, target?.default_config, { accountRole: state.account_role })
  resetInlineQr()
  resetInlineSms()
  if (!state.name.trim() || state.name === autoGeneratedAccountName.value) {
    const generated = generateUniqueAccountName(code)
    state.name = generated
    autoGeneratedAccountName.value = generated
  }
  manualCredentialsOpen.value = !supportsQrcodeAuth(code) && !supportsSmsLoginAuth(code)
  advancedOptionsOpen.value = false
  weightGuideOpen.value = false
  geekTuningOpen.value = false
  state.step = 'config'
  initialFormSnapshot.value = buildFormSnapshot()
  if (supportsQrcodeAuth(code)) {
    void startInlineQr()
  }
}

async function checkRenameRefs() {
  if (!props.editAccount?.id) {
    renameRefsHint.value = ''
    return
  }
  const trimmed = state.name.trim()
  if (!trimmed || trimmed === props.editAccount.name) {
    renameRefsHint.value = ''
    return
  }
  try {
    const res = await fetchDriveAccountReferences(props.editAccount.id)
    if (res.total > 0) {
      const parts = Object.entries(res.references || {})
        .filter(([, cnt]) => cnt > 0)
        .map(([label, cnt]) => `${label} ${cnt}`)
      renameRefsHint.value = parts.length ? `改名将同步更新：${parts.join('、')}` : ''
    } else {
      renameRefsHint.value = ''
    }
  } catch {
    renameRefsHint.value = ''
  }
}
const revealedSecretFields = ref<Record<string, boolean>>({})

const isEditing = computed(() => Boolean(props.editAccount?.id))
const currentDriveType = computed(() => props.driveTypes.find((item) => item.code === state.drive_type) || null)
const currentDriveFields = computed<ConfigFieldItem[]>(() => currentDriveType.value?.config_fields || [])
const isTvCredentialDrive = computed(() => supportsTvQrcodeAuth(state.drive_type))
const isDualWebTvQrDrive = computed(() => supportsDualWebTvQrcode(state.drive_type))
const canInlineQrcode = computed(() => supportsQrcodeAuth(state.drive_type))
const canInlineSms = computed(() => supportsSmsLoginAuth(state.drive_type))
const hasClientTypeSelect = computed(() => supportsQrcodeClientType(state.drive_type))
const qrChannel = ref<'web' | 'tv'>('web')
const credentialsSectionOpen = ref(true)
const isMasterStorageOnly = computed(
  () => state.account_role === 'master' && state.master_playback_policy === 'master_storage_only',
)
const { toast } = useToast()
const router = useRouter()
function goStrmOrphanReconcile() {
  emit('close')
  router?.push({ path: '/settings', query: { section: 'dl302' } })
}

// v2.31.0: 抽屉内嵌「手机号 + 短信验证码」一键获取凭据（支持天翼 189 / 移动 139 / 123 / 光鸭）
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

function stopInlineSmsCooldown() {
  if (smsCooldownTimer !== null) {
    window.clearInterval(smsCooldownTimer)
    smsCooldownTimer = null
  }
}

function startInlineSmsCooldown(seconds = 60) {
  stopInlineSmsCooldown()
  smsState.cooldown = Math.max(1, Math.floor(seconds || 60))
  smsCooldownTimer = window.setInterval(() => {
    if (smsState.cooldown <= 1) {
      smsState.cooldown = 0
      stopInlineSmsCooldown()
    } else {
      smsState.cooldown -= 1
    }
  }, 1000)
}

function resetInlineSms() {
  stopInlineSmsCooldown()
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

async function handleInlineSendSms() {
  const phone = (smsState.phone || String(state.configData?.username || state.configData?.phone_number || '')).trim()
  if (!phone) {
    toast.error('请先输入 11 位绑定手机号')
    return
  }
  smsState.phone = phone
  if (smsState.sessionId && smsState.sessionPhone && smsState.sessionPhone !== phone) {
    smsState.sessionId = ''
    smsState.code = ''
  }
  smsState.sending = true
  smsState.confirmed = false
  try {
    if (!smsState.sessionId) {
      const started = await startPreCreateSmsAuth({
        drive_type: state.drive_type,
        phone,
        config: cloneConfig(state.configData),
      })
      smsState.sessionId = String(started.session_id || '')
      smsState.sessionPhone = phone
      smsState.hint = String(started.payload?.hint || '')
    }
    const res = await sendDriveAccountSms(smsState.sessionId, { phone })
    startInlineSmsCooldown(Number(res?.cooldown_seconds || 60))
    toast.success(String(res?.message || '短信验证码已发送，请查收'))
  } catch (e) {
    const challenge = parseAuthChallenge(e)
    if (challenge && challenge.method === 'captcha') {
      smsState.captchaSessionId = challenge.session_id
      smsState.captchaImageBase64 = String(challenge.payload?.image_base64 || '')
      smsState.captchaCode = ''
      toast.info('发送短信前需要输入图形验证码，校验后将自动发送短信')
      return
    }
    smsState.sessionId = ''
    smsState.sessionPhone = ''
    toast.error(extractErrorMessage(e, '发送短信验证码失败'))
  } finally {
    smsState.sending = false
  }
}

async function handleInlineSubmitSmsCaptcha() {
  if (!smsState.captchaSessionId || !smsState.captchaCode.trim()) return
  smsState.captchaSubmitting = true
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
      startInlineSmsCooldown(Number(challenge.payload?.cooldown_seconds || 60))
      toast.success('图形验证码通过，短信验证码已发送')
      return
    }
    toast.error(extractErrorMessage(e, '图形验证码校验失败'))
  } finally {
    smsState.captchaSubmitting = false
  }
}

async function handleInlineSubmitSms() {
  if (!smsState.sessionId || !smsState.code.trim()) return
  smsState.submitting = true
  try {
    const res = await submitPreCreateSmsAuth(smsState.sessionId, smsState.code.trim())
    const patch = res.config_patch || {}
    for (const [k, v] of Object.entries(patch)) {
      if (v !== undefined && v !== null && String(v).trim() !== '') {
        state.configData[k] = v
      }
    }
    if (smsState.phone && !state.configData.username && state.drive_type !== 'guangya') {
      state.configData.username = smsState.phone
    }
    if (!state.name.trim()) {
      const generated = generateUniqueAccountName(state.drive_type)
      state.name = generated
      autoGeneratedAccountName.value = generated
    }
    smsState.confirmed = true
    smsState.sessionId = ''
    smsState.sessionPhone = ''
    smsState.code = ''
    stopInlineSmsCooldown()
    smsState.cooldown = 0
    toast.success(res.message || '短信登录成功！凭据已自动填入表单，点击保存即可')
  } catch (e: any) {
    const httpStatus = Number(e?.response?.status || 0)
    if (httpStatus === 410 || httpStatus === 404) {
      smsState.sessionId = ''
      smsState.sessionPhone = ''
    }
    toast.error(extractErrorMessage(e, '短信验证码校验失败'))
  } finally {
    smsState.submitting = false
  }
}

// 抽屉内嵌扫码状态（支持添加账号一步扫码自动填入凭据）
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
let qrPollGeneration = 0

const qrCountdownText = computed(() => {
  if (qrState.remainingSeconds === null) return ''
  const secs = Math.max(0, qrState.remainingSeconds)
  const mins = Math.floor(secs / 60)
  const rem = secs % 60
  return `${String(mins).padStart(2, '0')}:${String(rem).padStart(2, '0')}`
})

function clearInlineQrPollTimer() {
  if (qrTimer !== null) {
    window.clearTimeout(qrTimer)
    qrTimer = null
  }
}

function stopInlineQrPoll() {
  qrPollGeneration += 1
  clearInlineQrPollTimer()
  if (qrCountdownTimer !== null) {
    window.clearInterval(qrCountdownTimer)
    qrCountdownTimer = null
  }
}

function scheduleInlineQrPoll(delayMs: number, gen: number) {
  clearInlineQrPollTimer()
  if (gen !== qrPollGeneration || !qrState.sessionId || qrState.confirmed || qrState.remainingSeconds === 0) {
    return
  }
  qrTimer = window.setTimeout(() => {
    qrTimer = null
    void pollInlineQrOnce(gen)
  }, delayMs)
}

function startInlineQrCountdown(p?: Record<string, any>) {
  if (qrCountdownTimer !== null) {
    window.clearInterval(qrCountdownTimer)
    qrCountdownTimer = null
  }
  const nowSec = Math.floor(Date.now() / 1000)
  let secs = 300
  if (typeof p?.expires_at === 'number' && p.expires_at > nowSec) {
    secs = p.expires_at - nowSec
  } else if (typeof p?.expires_in === 'number' && p.expires_in > 0) {
    secs = Math.floor(p.expires_in)
  }
  qrState.remainingSeconds = secs
  qrCountdownTimer = window.setInterval(() => {
    if (qrState.remainingSeconds === null) return
    if (qrState.remainingSeconds <= 1) {
      qrState.remainingSeconds = 0
      stopInlineQrPoll()
      qrState.status = 'EXPIRED'
      qrState.message = '二维码已过期，请点击刷新二维码重试'
      return
    }
    qrState.remainingSeconds -= 1
  }, 1000)
}

function resetInlineQr() {
  stopInlineQrPoll()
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

async function pollInlineQrOnce(gen = qrPollGeneration) {
  if (gen !== qrPollGeneration || !qrState.sessionId || qrState.polling || qrState.confirmed || qrState.remainingSeconds === 0) {
    return
  }
  const activeSessionId = qrState.sessionId
  qrState.polling = true
  let nextDelay: number | null = 2000
  try {
    const res = await pollPreCreateQrcodeAuth(activeSessionId, { wait: 0 })
    if (gen !== qrPollGeneration || qrState.sessionId !== activeSessionId) {
      nextDelay = null
      return
    }
    qrState.retryDelay = 0
    qrState.status = res.status || ''
    qrState.message = res.message || ''
    if (res.confirmed) {
      stopInlineQrPoll()
      qrState.confirmed = true
      qrState.sessionId = ''
      qrState.remainingSeconds = null
      nextDelay = null
      if (res.config_patch && typeof res.config_patch === 'object') {
        state.configData = { ...state.configData, ...res.config_patch }
      }
      if (!state.name.trim()) {
        const generated = generateUniqueAccountName(state.drive_type)
        state.name = generated
        autoGeneratedAccountName.value = generated
      }
      toast.success(
        isDualWebTvQrDrive.value && qrChannel.value === 'tv'
          ? 'TV 扫码成功！已自动回填 TV 刷新令牌并保留原有网页 Cookie'
          : state.drive_type === 'quark'
            ? '已获取夸克网页 Cookie，保存后即可直接开始整理与 302/STRM'
            : isTvCredentialDrive.value
              ? 'TV 扫码成功，凭据已填入表单（如需目录整理/302 请补充网页 Cookie）'
              : '扫码成功，登录凭据已自动填入表单',
      )
      return
    }
    const upperStatus = String(res.status || '').toUpperCase()
    if (upperStatus === 'EXPIRED' || upperStatus === 'CANCELED') {
      stopInlineQrPoll()
      nextDelay = null
      return
    }
  } catch (e: any) {
    if (gen !== qrPollGeneration || qrState.sessionId !== activeSessionId) {
      nextDelay = null
      return
    }
    const httpStatus = Number(e?.response?.status || 0)
    const errCode = String(e?.response?.data?.code || '')
    if (httpStatus === 410) {
      stopInlineQrPoll()
      qrState.remainingSeconds = 0
      qrState.status = 'EXPIRED'
      qrState.message = extractErrorMessage(e, '二维码已过期，请点击刷新二维码重试')
      nextDelay = null
      return
    }
    if (httpStatus === 401 || httpStatus === 403 || httpStatus === 404 || errCode === 'DRIVE_ACCOUNT_AUTH_METHOD_MISMATCH') {
      stopInlineQrPoll()
      qrState.message = extractErrorMessage(e, '扫码会话已失效，请点击刷新二维码重试')
      nextDelay = null
      return
    }
    // D-32: 网络抖动 / 超时 / 5xx 等瞬态异常只退避不终止，避免长期停轮询且不暴露 raw "Network Error"
    qrState.retryDelay = Math.min((qrState.retryDelay || 1000) * 2, 8000)
    qrState.message = '网络不稳，正在重试…'
    nextDelay = qrState.retryDelay
  } finally {
    qrState.polling = false
    if (nextDelay !== null && gen === qrPollGeneration && qrState.sessionId && !qrState.confirmed && qrState.remainingSeconds !== 0) {
      scheduleInlineQrPoll(nextDelay, gen)
    }
  }
}

async function startInlineQr(overrideChannel?: 'web' | 'tv') {
  if (!state.drive_type) return
  if (overrideChannel === 'web' || overrideChannel === 'tv') {
    qrChannel.value = overrideChannel
    credentialsSectionOpen.value = true
  }
  resetInlineQr()
  const gen = qrPollGeneration
  qrState.loading = true
  try {
    const res = await startPreCreateQrcodeAuth({
      drive_type: state.drive_type,
      client_type: hasClientTypeSelect.value
        ? qrState.clientType
        : isDualWebTvQrDrive.value
          ? qrChannel.value
          : undefined,
      config: cloneConfig(state.configData),
    })
    if (gen !== qrPollGeneration) return
    qrState.sessionId = String(res.session_id || '')
    qrState.imageSrc = String(res.payload?.qrcode_image || res.payload?.qrcode_url || '')
    qrState.status = String(res.payload?.status || 'NEW')
    qrState.message = String(res.payload?.message || '等待扫码')
    qrState.retryDelay = 0
    startInlineQrCountdown(res.payload)
    // D-32: 串行轮询（上一次返回后再排 2s 后的下一次，同源并发恒为 1）
    scheduleInlineQrPoll(2000, gen)
  } catch (e) {
    toast.error(extractErrorMessage(e, '获取二维码失败'))
  } finally {
    qrState.loading = false
  }
}

onBeforeUnmount(() => {
  stopInlineQrPoll()
  stopInlineSmsCooldown()
})

// 路径类配置字段：label 旁展示「路径说明」文档跳转
const PATH_FIELD_KEYS = new Set([
  'lsdir_cache_path',
  'strm_scan_path',
  'static_lsdir_cache_path',
  'strm_output_subdir',
  '302_path',
])
const MULTI_ROOT_PATH_KEYS = new Set(['lsdir_cache_path', 'strm_scan_path'])
function isPathField(key: string): boolean {
  return PATH_FIELD_KEYS.has(String(key || '').trim())
}
function isMultiRootPathField(key: string): boolean {
  return MULTI_ROOT_PATH_KEYS.has(String(key || '').trim())
}

function formatMultiRootForInput(val: unknown): string {
  if (Array.isArray(val)) {
    return val.map((item) => String(item ?? '').trim()).filter(Boolean).join('\n')
  }
  const text = String(val ?? '').trim()
  if (!text) return ''
  if (text.includes(',') || text.includes('，') || text.includes(';')) {
    return text.split(/[\r\n,;，；]+/).map((s) => s.trim()).filter(Boolean).join('\n')
  }
  return text
}

function parseMultiRootForSubmit(val: unknown): string[] | string {
  const parts = Array.isArray(val)
    ? val.map((item) => String(item ?? '').trim()).filter(Boolean)
    : String(val ?? '')
        .split(/[\r\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean)
  if (!parts.length) return ''
  return parts
}

const advancedPathsOpen = ref(false)
const advancedOptionsOpen = ref(false)
const weightGuideOpen = ref(false)
const geekTuningOpen = ref(false)
const dirtyConfirmOpen = ref(false)
const initialFormSnapshot = ref('')

function buildFormSnapshot(): string {
  return JSON.stringify({
    name: state.name,
    drive_type: state.drive_type,
    configData: state.configData,
    enabled: state.enabled,
    is_default: state.is_default,
    priority: Number(state.priority) || 100,
    dl2_weight: Number(state.dl2_weight) || 100,
    dl2_max_qps: String(state.dl2_max_qps ?? '').trim(),
    dl2_daily_redirect_limit: String(state.dl2_daily_redirect_limit ?? '').trim(),
    account_group: String(state.account_group || '').trim(),
    account_role: state.account_role,
    master_account_id: String(state.master_account_id ?? '').trim(),
    master_playback_policy: state.master_playback_policy,
    offload_mode: state.offload_mode,
    replica_cache_dir: String(state.replica_cache_dir || '').trim(),
    replica_quota_gb: String(state.replica_quota_gb ?? '').trim() === '' ? 200 : Math.max(0, Math.min(1000000, Math.round(Number(state.replica_quota_gb)))),
    storage_space: state.storage_space,
    proxy_url: String(state.proxy_url || '').trim(),
    clear_proxy: Boolean(state.clear_proxy),
    scan_rps: String(state.scan_rps ?? '').trim(),
    scan_concurrency: String(state.scan_concurrency ?? '').trim(),
    default_transfer_dir: state.default_transfer_dir,
    default_library_root: state.default_library_root,
    capacity_warning_threshold: Number(state.capacity_warning_threshold) || 85,
  })
}

const isDirty = computed(() => {
  if (!props.open) return false
  if (!isEditing.value && state.step === 'pick') return false
  return Boolean(initialFormSnapshot.value) && buildFormSnapshot() !== initialFormSnapshot.value
})

const hasCustomGeekTuning = computed(
  () =>
    String(state.dl2_max_qps ?? '').trim() !== '' ||
    String(state.dl2_daily_redirect_limit ?? '').trim() !== '' ||
    String(state.account_group || '').trim() !== '' ||
    String(state.proxy_url || '').trim() !== '' ||
    Boolean(state.existing_proxy_masked) ||
    String(state.scan_rps ?? '').trim() !== '' ||
    String(state.scan_concurrency ?? '').trim() !== '',
)

const hasCustomAdvancedOptions = computed(
  () =>
    Number(state.priority) !== 100 ||
    Number(state.dl2_weight) !== 100 ||
    hasCustomGeekTuning.value ||
    state.account_role !== 'standalone' ||
    state.storage_space === 'family' ||
    Number(state.capacity_warning_threshold) !== 85 ||
    state.enabled === false ||
    state.is_default === true,
)

const CLOUD115_ACCEL_FIELD_KEYS = new Set([
  'life_delta_enabled',
  'life_delta_interval_minutes',
  'life_realtime_enabled',
  'life_realtime_interval_seconds',
  'life_delete_sync_strm',
  'fast_flat_scan_enabled',
])
const OPENAPI_EXPERIMENTAL_FIELD_KEYS = new Set([
  'open_access_token',
  'open_refresh_token',
  'open_client_id',
  'open_client_secret',
  'fast_listall_enabled',
])
const advanced115AccelOpen = ref(false)
const advancedOpenApiOpen = ref(false)

function is115AccelField(key: string): boolean {
  return CLOUD115_ACCEL_FIELD_KEYS.has(String(key || '').trim())
}

function isOpenApiExperimentalField(key: string): boolean {
  return OPENAPI_EXPERIMENTAL_FIELD_KEYS.has(String(key || '').trim())
}

watch(
  () => props.open,
  (isOpen) => {
    if (isOpen) {
      advancedPathsOpen.value = false
      advancedOptionsOpen.value = false
      weightGuideOpen.value = false
      geekTuningOpen.value = false
      advanced115AccelOpen.value = false
      advancedOpenApiOpen.value = false
      dirtyConfirmOpen.value = false
    }
  },
)

const nonPathDriveFields = computed(() =>
  currentDriveFields.value.filter(
    (field) => !isPathField(field.key) && !isOpenApiExperimentalField(field.key) && !is115AccelField(field.key),
  ),
)
const cloud115AccelDriveFields = computed(() =>
  currentDriveFields.value.filter((field) => is115AccelField(field.key)),
)
const hasCustom115AccelFields = computed(() =>
  cloud115AccelDriveFields.value.some((field) => {
    const val = state.configData[field.key]
    if (typeof val === 'boolean') return val
    return false
  }),
)
const advancedOpenApiDriveFields = computed(() =>
  currentDriveFields.value.filter((field) => isOpenApiExperimentalField(field.key)),
)
const hasCustomOpenApiFields = computed(() =>
  advancedOpenApiDriveFields.value.some((field) => {
    const val = state.configData[field.key]
    if (field.input_type === 'switch') return Boolean(val)
    return Boolean(String(val ?? '').trim())
  }),
)
const openApiDriveTip = computed(() => {
  const dt = String(state.drive_type || '').trim().toLowerCase()
  if (dt === '115') return '纯 Cookie/扫码用户无需填写；配置 115 开放平台 OAuth 令牌后列目录与直链自动走 OpenAPI 降风控（建议同时保留网页 Cookie 以支持生活事件与容量查询）。'
  if (dt === '123pan' || dt === 'pan123') return '纯账密/短信用户无需填写；配置 123 官方开放平台 Client ID/Secret 后自动切 OpenAPI V2 高速列目录与直链（系统自动加锁续期）。'
  if (dt === 'aliyun') return '纯扫码用户无需填写；配置阿里云盘 OpenAPI Access Token 后开启 200 条/页列目录与 openFile/search 增量监控短路（注意 Access Token 有效期约 2 小时，建议配合外部刷新脚本更新）。'
  if (dt === 'baidu') return '默认关闭；PB 级大库可按需开启二级分治 listall 极速扫盘（触及页数上限自动安全回退标准 BFS）。'
  return '开放平台凭据与实验加速项均为可选，纯 Cookie/扫码用户可保持默认折叠。'
})
const CLOUD115_LIFE_MODE_FIELD_KEYS = new Set([
  'life_delta_enabled',
  'life_delta_interval_minutes',
  'life_realtime_enabled',
  'life_realtime_interval_seconds',
])
const cloud115OtherAccelFields = computed(() =>
  cloud115AccelDriveFields.value.filter((field) => !CLOUD115_LIFE_MODE_FIELD_KEYS.has(field.key)),
)
type Cloud115LifeMode = 'off' | 'delta' | 'realtime'
const userEdited115LifeMode = ref(false)
const cloud115LifeMode = computed<Cloud115LifeMode>({
  get() {
    if (state.configData.life_realtime_enabled) return 'realtime'
    if (state.configData.life_delta_enabled) return 'delta'
    return 'off'
  },
  set(mode: Cloud115LifeMode) {
    userEdited115LifeMode.value = true
    if (mode === 'realtime') {
      state.configData.life_realtime_enabled = true
      state.configData.life_delta_enabled = false
      if (!Number(state.configData.life_realtime_interval_seconds)) {
        state.configData.life_realtime_interval_seconds = 20
      }
    } else if (mode === 'delta') {
      state.configData.life_delta_enabled = true
      state.configData.life_realtime_enabled = false
      if (!Number(state.configData.life_delta_interval_minutes)) {
        state.configData.life_delta_interval_minutes = 5
      }
    } else {
      state.configData.life_delta_enabled = false
      state.configData.life_realtime_enabled = false
    }
  },
})
const cloud115AccelBadgeLabel = computed(() => {
  if (cloud115LifeMode.value === 'realtime') {
    const sec = Number(state.configData.life_realtime_interval_seconds) || 20
    return `高频实时监听 · 每 ${sec} 秒`
  }
  if (cloud115LifeMode.value === 'delta') {
    const mins = Number(state.configData.life_delta_interval_minutes) || 5
    return `标准定时增量 · 每 ${mins} 分钟`
  }
  if (hasCustom115AccelFields.value) return '已启用'
  return ''
})
watch(
  () => state.account_role,
  (role) => {
    if (isEditing.value || userEdited115LifeMode.value) return
    if (String(state.drive_type || '').trim().toLowerCase() !== '115') return
    if (role === 'sub_player' || role === 'cas_backup') {
      state.configData.life_delta_enabled = false
      state.configData.life_realtime_enabled = false
    } else if (!state.configData.life_realtime_enabled) {
      state.configData.life_delta_enabled = true
      if (!String(state.configData.life_delta_interval_minutes ?? '').trim()) {
        state.configData.life_delta_interval_minutes = '5'
      }
    }
  },
)
const hasLegacyBoth115LifeModes = computed(
  () => Boolean(state.configData.life_delta_enabled) && Boolean(state.configData.life_realtime_enabled),
)
function is115OtherFieldDimmed(key: string): boolean {
  if (key === 'life_delete_sync_strm') {
    return cloud115LifeMode.value === 'off'
  }
  return false
}
const advancedPathDriveFields = computed(() =>
  currentDriveFields.value.filter((field) => isPathField(field.key)),
)

function normalizeDisplayPath(raw: unknown): string {
  const parts = parseMultiRootForSubmit(raw)
  if (Array.isArray(parts)) return parts.join('、')
  return String(raw ?? '').trim()
}

const hasCustomAdvancedPaths = computed(() =>
  Boolean(
    normalizeDisplayPath(state.configData.lsdir_cache_path) ||
      normalizeDisplayPath(state.configData['302_path']) ||
      normalizeDisplayPath(state.configData.static_lsdir_cache_path) ||
      normalizeDisplayPath(state.configData.strm_scan_path) ||
      String(state.configData.strm_output_subdir || '').trim(),
  ),
)

const customAdvancedPathSync = computed(() => {
  const explicitDynamic =
    normalizeDisplayPath(state.configData.lsdir_cache_path) ||
    normalizeDisplayPath(state.configData['302_path'])
  const explicitStatic = normalizeDisplayPath(state.configData.static_lsdir_cache_path)
  const explicitStrm = normalizeDisplayPath(state.configData.strm_scan_path)
  const defaultTransfer = state.default_transfer_dir.trim()
  const defaultLibrary = state.default_library_root.trim()

  const hasPathOverride = Boolean(explicitDynamic || explicitStatic || explicitStrm)
  const mismatches: string[] = []
  if (explicitDynamic && defaultTransfer && explicitDynamic !== defaultTransfer) {
    mismatches.push(`动态缓存=${explicitDynamic}`)
  }
  if (explicitStatic && defaultLibrary && explicitStatic !== defaultLibrary) {
    mismatches.push(`静态大库=${explicitStatic}`)
  }
  if (explicitStrm && defaultLibrary && explicitStrm !== defaultLibrary) {
    mismatches.push(`STRM 扫描=${explicitStrm}`)
  }
  return {
    hasPathOverride,
    hasMismatch: mismatches.length > 0,
    mismatches,
  }
})

const effectivePathSummary = computed(() => {
  const explicitDynamic =
    normalizeDisplayPath(state.configData.lsdir_cache_path) ||
    normalizeDisplayPath(state.configData['302_path'])
  const explicitStatic = normalizeDisplayPath(state.configData.static_lsdir_cache_path)
  const explicitStrm = normalizeDisplayPath(state.configData.strm_scan_path)
  const outputSubdir = String(state.configData.strm_output_subdir || '')
    .trim()
    .replace(/\\/g, '/')
    .replace(/^\/+|\/+$/g, '')
  const defaultTransfer = state.default_transfer_dir.trim()
  const defaultLibrary = state.default_library_root.trim()

  const dynamicVal = explicitDynamic || defaultTransfer
  const dynamicAuto = !explicitDynamic && Boolean(defaultTransfer)

  let staticVal = explicitStatic
  let staticAuto = false
  if (!staticVal && defaultLibrary) {
    const dynRoots = parseMultiRootForSubmit(state.configData.lsdir_cache_path || state.configData['302_path'])
    const dynList = Array.isArray(dynRoots) ? dynRoots : []
    const coveredByExplicitDynamic = dynList.some(
      (b) => defaultLibrary === b || b === '/' || defaultLibrary.startsWith(`${b.replace(/\/+$/, '')}/`),
    )
    if (!coveredByExplicitDynamic) {
      staticVal = defaultLibrary
      staticAuto = true
    }
  }

  const strmVal = explicitStrm || defaultLibrary || explicitStatic || dynamicVal
  const strmAuto = !explicitStrm && Boolean(strmVal)

  return {
    dynamicVal,
    dynamicAuto,
    staticVal,
    staticAuto,
    strmVal,
    strmAuto,
    outputSubdir,
    hasAny: Boolean(dynamicVal || staticVal || strmVal || outputSubdir),
  }
})

const suggestedOutputSubdir = computed(() => {
  const rawFirst = (effectivePathSummary.value.strmVal || '').split('、')[0]?.trim() || ''
  if (!rawFirst || rawFirst === '/') return ''
  const parts = rawFirst.replace(/\\/g, '/').split('/').filter(Boolean)
  return parts[parts.length - 1] || ''
})

function normalizeBizDirForCheck(raw: string): string {
  const text = String(raw || '').trim().replace(/\\/g, '/').replace(/\/+/g, '/')
  if (!text) return ''
  const withLead = text.startsWith('/') ? text : `/${text}`
  return withLead.length > 1 ? withLead.replace(/\/+$/, '') : '/'
}

const businessDirOverlapIssue = computed<{
  kind: 'same' | 'transfer_in_library' | 'library_in_transfer'
  title: string
  detail: string
} | null>(() => {
  if (state.account_role === 'sub_player' || state.account_role === 'cas_backup') return null
  const t = normalizeBizDirForCheck(state.default_transfer_dir)
  const l = normalizeBizDirForCheck(state.default_library_root)
  if (!t || !l || t === '/' || l === '/') return null
  if (t === l) {
    return {
      kind: 'same',
      title: '默认转存目录与默认媒体库根目录填写了相同路径',
      detail: `两者均为 ${t}，未整理转存文件会与归档大库混放，导致动静分离缓存失效；建议拆成同级平铺目录（如 /转存目录 与 /媒体库）。`,
    }
  }
  if (t.startsWith(`${l}/`)) {
    return {
      kind: 'transfer_in_library',
      title: '默认转存目录嵌套在了默认媒体库根目录内部',
      detail: `${t} 位于 ${l} 下方，会导致静态大库重复扫描转存区，且监控整理源目录与目标库易产生嵌套冲突；建议改为同级目录（如 /转存目录 与 /媒体库）。`,
    }
  }
  if (l.startsWith(`${t}/`)) {
    return {
      kind: 'library_in_transfer',
      title: '默认媒体库根目录反向嵌套在了默认转存目录内部',
      detail: `${l} 位于 ${t} 下方，整个归档媒体库容易被识别为暂存区从而跳过 STRM 生成；强烈建议改为同级目录（如 /转存目录 与 /媒体库）。`,
    }
  }
  return null
})

function applyRecommendedFlatBusinessDirs() {
  state.default_transfer_dir = '/转存目录'
  state.default_library_root = '/媒体库'
  overlapDirsConfirmOpen.value = false
  toast.success('已改为推荐同级目录：/转存目录 与 /媒体库')
}

function advancedPathPlaceholder(fieldKey: string, fallback?: string): string {
  const s = effectivePathSummary.value
  if ((fieldKey === 'lsdir_cache_path' || fieldKey === '302_path') && s.dynamicVal) {
    return `留空自动沿用上方：${s.dynamicVal}（多根可每行填一个覆盖）`
  }
  if (fieldKey === 'static_lsdir_cache_path' && s.staticVal) {
    return `留空自动沿用上方：${s.staticVal}`
  }
  if (fieldKey === 'strm_scan_path' && s.strmVal) {
    return `留空自动沿用上方：${s.strmVal}（多根可每行填一个覆盖）`
  }
  return fallback || '留空自动沿用上方默认业务目录'
}

function fillOutputSubdirFromScanPath() {
  const seg = suggestedOutputSubdir.value
  if (!seg) {
    toast.info('请先填写「默认媒体库根目录」或「STRM 扫描路径」（非根目录 /）')
    return
  }
  state.configData.strm_output_subdir = seg
  toast.success(`已填入本地 STRM 输出子目录：${seg}`)
}

function syncDefaultDirsToAdvancedPaths() {
  state.configData.lsdir_cache_path = ''
  state.configData.static_lsdir_cache_path = ''
  state.configData.strm_scan_path = ''
  if ('302_path' in state.configData) {
    state.configData['302_path'] = ''
  }
  toast.success('已同步到下方高级路径（已清空旧自定义覆盖，后续修改上方默认目录将自动联动）')
}

function applyDefaultDirsToAdvancedPaths() {
  const transfer = state.default_transfer_dir.trim()
  const library = state.default_library_root.trim()
  if (!transfer && !library) {
    toast.info('请先在上方填写「默认转存目录」或「默认媒体库根目录」')
    return
  }
  if (transfer) state.configData.lsdir_cache_path = transfer
  if (library) {
    state.configData.static_lsdir_cache_path = library
    state.configData.strm_scan_path = library
  }
  if ('302_path' in state.configData) {
    state.configData['302_path'] = ''
  }
  toast.success('已将上方默认目录写入高级自定义框（便于追加多根目录微调）')
}

function clearAdvancedPathsToAuto() {
  state.configData.lsdir_cache_path = ''
  state.configData.static_lsdir_cache_path = ''
  state.configData.strm_scan_path = ''
  state.configData.strm_output_subdir = ''
  if ('302_path' in state.configData) {
    state.configData['302_path'] = ''
  }
  toast.success('已清空自定义路径，恢复由上方默认业务目录自动推导')
}

// R2-34: 检测 Cookie 字段是否误粘了非 ASCII 字符（如中文路径或说明文字）
function hasNonAsciiCookieWarning(field: ConfigFieldItem): boolean {
  const k = String(field.key || '').toLowerCase()
  if (!k.includes('cookie')) return false
  const val = String(state.configData[field.key] || '')
  return /[^\x00-\x7f]/.test(val)
}

// cloud189 家庭云 ID：编辑态从接口拉取列表下拉选择（展示 remarkName，保存 familyId）
const isCloud189Drive = computed(() => String(state.drive_type || '').trim().toLowerCase() === 'cloud189')
const familyOptions = ref<Cloud189FamilyItem[]>([])
const familyLoading = ref(false)
const familyError = ref('')
const familyLoadedAccountId = ref<number | null>(null)

function isFamilyField(key: string): boolean {
  return isCloud189Drive.value && String(key || '').trim() === 'family_id'
}

// 当前已保存的 family_id 不在拉取到的列表里时，额外补一个选项避免选中态丢失
const currentFamilyIdMissing = computed(() => {
  const current = String(state.configData?.family_id || '').trim()
  if (!current) return ''
  return familyOptions.value.some((f) => String(f.family_id) === current) ? '' : current
})

async function loadFamilyOptions(force = false) {
  const accountId = props.editAccount?.id
  if (!accountId || familyLoading.value) return
  if (!force && familyLoadedAccountId.value === accountId) return
  familyLoading.value = true
  familyError.value = ''
  try {
    familyOptions.value = await fetchCloud189Families(accountId)
    familyLoadedAccountId.value = accountId
  } catch (e: any) {
    familyError.value = e?.response?.data?.message || e?.message || '家庭云列表获取失败'
  } finally {
    familyLoading.value = false
  }
}

function cloneConfig<T>(value: T): T {
  return JSON.parse(JSON.stringify(value ?? {}))
}

function resetRevealedSecretFields() {
  revealedSecretFields.value = {}
}

function isSecretFieldRevealed(key: string) {
  return Boolean(revealedSecretFields.value[key])
}

function toggleSecretField(key: string) {
  revealedSecretFields.value = {
    ...revealedSecretFields.value,
    [key]: !revealedSecretFields.value[key],
  }
}

function syncState() {
  resetRevealedSecretFields()
  resetInlineQr()
  resetInlineSms()
  closeDirPicker()
  dirPicker.fallbackNotice = ''
  dirPicker.fatalError = ''
  renameRefsHint.value = ''
  state.driveKeyword = ''
  qrChannel.value = 'web'
  userEdited115LifeMode.value = false
  if (props.editAccount) {
    state.step = 'config'
    manualCredentialsOpen.value = true
    const editErr = Boolean(
      (props.editAccount as any).last_error ||
      String((props.editAccount as any).status || '').toLowerCase() === 'error' ||
      String((props.editAccount as any).auth_status || '').toLowerCase() === 'expired',
    )
    credentialsSectionOpen.value = editErr || !hasFilledLoginCredentials(props.editAccount.config || {})
    autoGeneratedAccountName.value = ''
    state.name = props.editAccount.name
    state.drive_type = props.editAccount.drive_type
    const loadedConfig = cloneConfig(props.editAccount.config || {})
    for (const k of MULTI_ROOT_PATH_KEYS) {
      if (k in loadedConfig) {
        loadedConfig[k] = formatMultiRootForInput(loadedConfig[k])
      }
    }
    state.configData = loadedConfig
    state.enabled = props.editAccount.enabled
    state.is_default = props.editAccount.is_default
    state.priority = Number(props.editAccount.priority ?? 100) || 100
    const rawW = loadedConfig.dl2_weight
    const parsedW = rawW === undefined || rawW === null || rawW === '' ? 100 : Number(rawW)
    state.dl2_weight = Number.isFinite(parsedW) ? Math.max(0, Math.min(100, Math.round(parsedW))) : 100
    state.dl2_max_qps =
      loadedConfig.dl2_max_qps !== undefined && loadedConfig.dl2_max_qps !== null && Number(loadedConfig.dl2_max_qps) > 0
        ? String(loadedConfig.dl2_max_qps)
        : ''
    state.dl2_daily_redirect_limit =
      loadedConfig.dl2_daily_redirect_limit !== undefined &&
      loadedConfig.dl2_daily_redirect_limit !== null &&
      Number(loadedConfig.dl2_daily_redirect_limit) > 0
        ? String(loadedConfig.dl2_daily_redirect_limit)
        : ''
    state.account_group = String(props.editAccount.account_group || loadedConfig.account_group || '').trim()
    const rawRole = String(props.editAccount.account_role || loadedConfig.account_role || 'standalone').trim().toLowerCase()
    state.account_role = (
      rawRole === 'master' || rawRole === 'sub_player' || rawRole === 'cas_backup' ? rawRole : 'standalone'
    ) as DriveAccountRole
    casAutoClearedDirs.value = false
    switchedFromCasBackup.value = false
    missingDirsConfirmOpen.value = false
    overlapDirsConfirmOpen.value = false
    const rawMasterId = props.editAccount.master_account_id ?? loadedConfig.master_account_id
    state.master_account_id = rawMasterId !== undefined && rawMasterId !== null && Number(rawMasterId) > 0 ? String(rawMasterId) : ''
    const rawPolicy = String(props.editAccount.master_playback_policy || loadedConfig.master_playback_policy || 'master_fallback_only').trim().toLowerCase()
    state.master_playback_policy = (
      rawPolicy === 'master_storage_only' || rawPolicy === 'master_active' ? rawPolicy : 'master_fallback_only'
    ) as MasterPlaybackPolicy
    const rawOffload = String(props.editAccount.offload_mode || loadedConfig.offload_mode || 'auto').trim().toLowerCase()
    state.offload_mode = (
      rawOffload === 'post_ingest_mirror' || rawOffload === 'jit' || rawOffload === 'mirror_only' ? rawOffload : 'auto'
    ) as OffloadMode
    state.replica_cache_dir = String(props.editAccount.replica_cache_dir || loadedConfig.replica_cache_dir || '/_cloudautostrm_play_cache').trim() || '/_cloudautostrm_play_cache'
    const rawQuota = props.editAccount.replica_quota_gb ?? loadedConfig.replica_quota_gb
    const parsedQuota = rawQuota === undefined || rawQuota === null || String(rawQuota).trim() === '' ? 200 : Number(rawQuota)
    state.replica_quota_gb = Number.isFinite(parsedQuota) && parsedQuota >= 0 ? Math.min(1000000, Math.round(parsedQuota)) : 200
    const rawSpace = String(props.editAccount.storage_space || loadedConfig.storage_space || 'personal').trim().toLowerCase()
    state.storage_space = (rawSpace === 'family' ? 'family' : 'personal') as Cloud189StorageSpace
    state.proxy_url = ''
    state.clear_proxy = false
    state.existing_proxy_masked = String(props.editAccount.proxy_url_masked || '').trim()
    state.scan_rps = loadedConfig.scan_rps !== undefined && loadedConfig.scan_rps !== null && String(loadedConfig.scan_rps).trim() !== ''
      ? String(loadedConfig.scan_rps)
      : ''
    state.scan_concurrency = loadedConfig.scan_concurrency !== undefined && loadedConfig.scan_concurrency !== null && String(loadedConfig.scan_concurrency).trim() !== ''
      ? String(loadedConfig.scan_concurrency)
      : ''
    state.default_transfer_dir = String(loadedConfig.default_transfer_dir || '').trim()
    state.default_library_root = String(loadedConfig.default_library_root || '').trim()
    state.capacity_warning_threshold = props.editAccount.capacity_warning_threshold || 85
    initialFormSnapshot.value = buildFormSnapshot()
    return
  }
  state.step = 'pick'
  state.name = ''
  autoGeneratedAccountName.value = ''
  manualCredentialsOpen.value = false
  credentialsSectionOpen.value = true
  state.drive_type = props.driveTypes[0]?.code || ''
  state.configData = buildNewDriveAccountConfig(props.driveTypes[0]?.code, props.driveTypes[0]?.default_config)
  state.enabled = true
  state.is_default = false
  state.priority = 100
  state.dl2_weight = 100
  state.dl2_max_qps = ''
  state.dl2_daily_redirect_limit = ''
  state.account_group = ''
  state.account_role = 'standalone'
  state.master_account_id = ''
  casAutoClearedDirs.value = false
  switchedFromCasBackup.value = false
  missingDirsConfirmOpen.value = false
  overlapDirsConfirmOpen.value = false
  state.master_playback_policy = 'master_fallback_only'
  state.offload_mode = 'auto'
  state.replica_cache_dir = '/_cloudautostrm_play_cache'
  state.replica_quota_gb = 200
  state.storage_space = 'personal'
  state.proxy_url = ''
  state.clear_proxy = false
  state.existing_proxy_masked = ''
  state.scan_rps = ''
  state.scan_concurrency = ''
  state.default_transfer_dir = ''
  state.default_library_root = ''
  state.capacity_warning_threshold = 85
  initialFormSnapshot.value = buildFormSnapshot()
}

watch(
  () => [props.open, props.editAccount?.id ?? null] as const,
  ([visible]) => {
    if (!visible) {
      stopInlineQrPoll()
      stopInlineSmsCooldown()
      return
    }
    syncState()
    void ensureScanProfilesLoaded()
    if (props.editAccount?.id && String(props.editAccount.drive_type || '').toLowerCase() === 'cloud189') {
      loadFamilyOptions()
    } else {
      familyOptions.value = []
      familyError.value = ''
      familyLoadedAccountId.value = null
    }
  },
  { immediate: true },
)

watch(
  () => props.driveTypes,
  (list) => {
    if (!props.open || isEditing.value || state.drive_type || !list.length) return
    const first = list[0]
    if (first) {
      state.drive_type = first.code
      state.configData = buildNewDriveAccountConfig(first.code, first.default_config, { accountRole: state.account_role })
      initialFormSnapshot.value = buildFormSnapshot()
    }
  },
)

watch(
  () => state.step,
  (step) => {
    if (step === 'pick') {
      stopInlineQrPoll()
    }
  },
)

watch(
  () => state.drive_type,
  (value, oldValue) => {
    if (!value || value === oldValue || isEditing.value) return
    if (state.step === 'pick') {
      resetInlineQr()
      resetInlineSms()
      const target = props.driveTypes.find((item) => item.code === value)
      userEdited115LifeMode.value = false
      state.configData = buildNewDriveAccountConfig(value, target?.default_config, { accountRole: state.account_role })
      initialFormSnapshot.value = buildFormSnapshot()
    }
  },
)

const CREDENTIAL_FIELD_KEYS = new Set([
  'cookie',
  'ssoncookie',
  'refresh_token',
  'access_token',
  'open_access_token',
  'open_refresh_token',
  'authorization',
  'token',
  'password',
])

function hasFilledLoginCredentials(config: Record<string, any>): boolean {
  for (const field of currentDriveFields.value) {
    const key = String(field.key || '').trim()
    if (!key || isPathField(key) || field.input_type === 'switch' || key === 'recycle_password') continue
    if (!field.secret && !CREDENTIAL_FIELD_KEYS.has(key.toLowerCase())) continue
    const raw = config[key]
    if (typeof raw === 'string' && raw.trim() !== '') return true
    if (typeof raw === 'number' && !Number.isNaN(raw)) return true
  }
  for (const key of CREDENTIAL_FIELD_KEYS) {
    const raw = config[key]
    if (typeof raw === 'string' && raw.trim() !== '') return true
  }
  return false
}

const supportsCasBackupRole = computed(() =>
  CAS_BACKUP_ROLE_DRIVES.has(String(state.drive_type || '').trim().toLowerCase()),
)

const accountRoleOptions = computed(() => {
  const base = [
    { value: 'standalone', label: '独立账号', desc: '常规转存 + 刮削 + 播放' },
    { value: 'master', label: '主库号 (Master)', desc: '存片、扫库与生成唯一 STRM' },
    { value: 'sub_player', label: '播放子号 (Sub)', desc: '同盘纯播放分流，不入库不建 STRM' },
  ]
  if (supportsCasBackupRole.value || state.account_role === 'cas_backup') {
    base.push({
      value: 'cas_backup',
      label: '纯秒传灾备盘 (CAS)',
      desc: '接收跨盘秒传与 302 灾备播放，禁被追剧选中、不建 STRM',
    })
  }
  return base
})

const needsBusinessDirsReminder = computed(() => {
  if (state.account_role !== 'standalone' && state.account_role !== 'master') return false
  const origRole = String(props.editAccount?.account_role || props.editAccount?.config?.account_role || 'standalone').trim().toLowerCase()
  const promotedFromCas = (isEditing.value && origRole === 'cas_backup') || switchedFromCasBackup.value
  if (!promotedFromCas) return false
  const hasDefaultDirs = Boolean(String(state.default_transfer_dir || '').trim() || String(state.default_library_root || '').trim())
  return !hasDefaultDirs && !hasCustomAdvancedPaths.value
})

function focusBusinessDirsFromReminder() {
  missingDirsConfirmOpen.value = false
  overlapDirsConfirmOpen.value = false
  businessDirsSectionRef.value?.scrollIntoView({ behavior: 'smooth', block: 'center' })
}

function forceClose() {
  dirtyConfirmOpen.value = false
  missingDirsConfirmOpen.value = false
  overlapDirsConfirmOpen.value = false
  resetRevealedSecretFields()
  resetInlineQr()
  resetInlineSms()
  emit('close')
}

function handleClose() {
  if (props.submitting) return
  if (isDirty.value) {
    dirtyConfirmOpen.value = true
    return
  }
  forceClose()
}

function handleSubmit(skipGuardCheck: boolean | Event = false) {
  const skipCheck = skipGuardCheck === true
  if (!skipCheck && businessDirOverlapIssue.value) {
    overlapDirsConfirmOpen.value = true
    return
  }
  if (!skipCheck && needsBusinessDirsReminder.value) {
    missingDirsConfirmOpen.value = true
    return
  }
  overlapDirsConfirmOpen.value = false
  missingDirsConfirmOpen.value = false
  const prio = Math.max(1, Math.min(999, Math.round(Number(state.priority) || 100)))
  const rawWeight = Number(state.dl2_weight)
  const dl2Weight = Number.isFinite(rawWeight) ? Math.max(0, Math.min(100, Math.round(rawWeight))) : 100
  const submitConfig = cloneConfig(state.configData)
  submitConfig.dl2_weight = dl2Weight
  const rawMaxQps = String(state.dl2_max_qps ?? '').trim()
  if (rawMaxQps) {
    const parsedQps = Number(rawMaxQps)
    if (Number.isFinite(parsedQps) && parsedQps > 0) {
      submitConfig.dl2_max_qps = Math.min(50, Math.round(parsedQps * 100) / 100)
    }
  } else {
    delete submitConfig.dl2_max_qps
  }
  const rawDailyLimit = String(state.dl2_daily_redirect_limit ?? '').trim()
  if (rawDailyLimit) {
    const parsedDaily = Math.round(Number(rawDailyLimit))
    if (Number.isFinite(parsedDaily) && parsedDaily > 0) {
      submitConfig.dl2_daily_redirect_limit = Math.min(1000000, parsedDaily)
    }
  } else {
    delete submitConfig.dl2_daily_redirect_limit
  }
  const cleanGroup = String(state.account_group || '').trim().slice(0, 48)
  if (cleanGroup) {
    submitConfig.account_group = cleanGroup
  } else {
    delete submitConfig.account_group
  }
  submitConfig.account_role = state.account_role
  if (state.account_role === 'sub_player') {
    const mid = Math.round(Number(state.master_account_id))
    if (!Number.isFinite(mid) || mid <= 0) {
      toast.error('播放子号必须绑定一个同网盘的主库号（master）')
      return
    }
    const cacheDir = String(state.replica_cache_dir || '').trim() || '/_cloudautostrm_play_cache'
    if (cacheDir === '/' || !cacheDir.startsWith('/')) {
      toast.error('子号副本隔离目录必须为非根目录路径（例如 /_cloudautostrm_play_cache）')
      return
    }
    submitConfig.master_account_id = mid
    submitConfig.offload_mode = state.offload_mode
    submitConfig.replica_cache_dir = cacheDir
    const rawQ = String(state.replica_quota_gb ?? '').trim()
    const parsedQ = rawQ === '' ? 200 : Math.round(Number(rawQ))
    submitConfig.replica_quota_gb = Number.isFinite(parsedQ) && parsedQ >= 0 ? Math.min(1000000, parsedQ) : 200
    delete submitConfig.master_playback_policy
  } else if (state.account_role === 'master') {
    submitConfig.master_playback_policy = state.master_playback_policy
    delete submitConfig.master_account_id
  } else {
    delete submitConfig.master_account_id
    delete submitConfig.master_playback_policy
  }
  if (String(state.drive_type || '').toLowerCase() === 'cloud189') {
    submitConfig.storage_space = state.storage_space
  } else {
    delete submitConfig.storage_space
  }
  if (String(state.drive_type || '').toLowerCase() === 'openlist') {
    const rawWl = Array.isArray(submitConfig.mount_whitelist) ? submitConfig.mount_whitelist : []
    const cleanWl = Array.from(
      new Set(
        rawWl
          .map((x: unknown) => String(x || '').trim().replace(/\\/g, '/').replace(/\/+/g, '/'))
          .map((p: string) => (p.length > 1 ? p.replace(/\/+$/, '') : p))
          .filter((p: string) => Boolean(p) && p !== '/'),
      ),
    )
    if (!cleanWl.length) {
      toast.error('请至少选择一个非根 OpenList 挂载子目录（禁止绑定根目录 /）')
      return
    }
    submitConfig.mount_whitelist = cleanWl
    const rawMode = String(submitConfig.transport_mode || 'auto').trim().toLowerCase()
    submitConfig.transport_mode = ['auto', 'redirect_302', 'proxy_stream'].includes(rawMode) ? rawMode : 'auto'
    const rawTtl = Number(submitConfig.link_ttl_sec)
    submitConfig.link_ttl_sec = Number.isFinite(rawTtl) ? Math.max(60, Math.min(7200, Math.round(rawTtl))) : 600
    delete submitConfig.allow_root_scan
  }
  const rawProxy = String(state.proxy_url || '').trim()
  if (state.clear_proxy) {
    submitConfig.proxy_url = ''
  } else if (rawProxy) {
    if (!/^(https?|socks5h?|socks4a?):\/\//i.test(rawProxy)) {
      toast.error('独立出口代理格式无效，仅支持 http://、https://、socks5:// 或 socks5h://')
      return
    }
    submitConfig.proxy_url = rawProxy
  }
  const rawScanRps = String(state.scan_rps ?? '').trim()
  if (rawScanRps) {
    const parsedRps = Number(rawScanRps)
    if (Number.isFinite(parsedRps) && parsedRps > 0) {
      submitConfig.scan_rps = parsedRps
    }
  } else {
    delete submitConfig.scan_rps
  }
  const rawScanConc = String(state.scan_concurrency ?? '').trim()
  if (rawScanConc) {
    const parsedConc = Math.round(Number(rawScanConc))
    if (Number.isFinite(parsedConc) && parsedConc >= 1) {
      submitConfig.scan_concurrency = parsedConc
    }
  } else {
    delete submitConfig.scan_concurrency
  }
  submitConfig.default_transfer_dir = state.account_role === 'cas_backup' ? '' : String(state.default_transfer_dir || '').trim()
  submitConfig.default_library_root = state.account_role === 'cas_backup' ? '' : String(state.default_library_root || '').trim()
  if (state.account_role === 'cas_backup') {
    for (const pkey of ['lsdir_cache_path', 'static_lsdir_cache_path', 'strm_scan_path', '302_path']) {
      if (pkey in submitConfig) {
        submitConfig[pkey] = ''
      }
    }
  }
  // 115 生活事件定时增量与高频实时监听互斥，提交时规范为单选避免历史配置残留双开
  if (submitConfig.life_realtime_enabled && submitConfig.life_delta_enabled) {
    submitConfig.life_delta_enabled = false
  }
  // 新建纯开放平台令牌（无网页 Cookie）的 115 账号默认关闭依赖 Cookie 的生活事件轮询（用户手动开启则尊重）
  if (
    !isEditing.value
    && !userEdited115LifeMode.value
    && String(state.drive_type || '').trim().toLowerCase() === '115'
    && !String(submitConfig.cookie || '').trim()
  ) {
    submitConfig.life_delta_enabled = false
  }
  for (const k of MULTI_ROOT_PATH_KEYS) {
    if (k in submitConfig) {
      submitConfig[k] = parseMultiRootForSubmit(submitConfig[k])
    }
  }
  // D-33: 新建支持扫码/短信一键登录的网盘账号时，未完成认证且未填写任何登录凭据，前端直接拦下给出中文提示
  if (!isEditing.value && !qrState.confirmed && !smsState.confirmed && !hasFilledLoginCredentials(submitConfig)) {
    if (canInlineQrcode.value && canInlineSms.value) {
      toast.error('请先扫码登录或完成短信验证码登录（点击「验证并填入」），也可展开下方手动填写凭据')
      return
    }
    if (canInlineQrcode.value) {
      toast.error('请先用手机扫码完成登录（或改填下方 Cookie/凭据参数）')
      return
    }
    if (canInlineSms.value) {
      toast.error('请先完成短信验证码登录（点击「验证并填入」），或展开下方手动填写凭据参数')
      return
    }
  }
  emit('save', {
    name: state.name.trim(),
    drive_type: state.drive_type,
    config: submitConfig,
    enabled: state.enabled,
    is_default: state.is_default,
    priority: prio,
    capacity_warning_threshold: state.capacity_warning_threshold,
    ...(promoteMasterAccountId.value && state.account_role === 'sub_player'
      ? { promote_master_account_id: promoteMasterAccountId.value }
      : {}),
    ...(!isEditing.value && secondDriveIntent.value ? { second_drive_intent: secondDriveIntent.value } : {}),
  })
}
</script>

<template>
  <BaseModal
    :open="open"
    hide-header
    width="max-w-[900px]"
    z-class="z-[80]"
    @close="handleClose"
  >
          <!-- Header -->
          <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-5 py-4">
            <div class="flex items-center gap-2.5">
              <button
                v-if="!isEditing && state.step === 'config'"
                type="button"
                class="inline-flex h-7 w-7 items-center justify-center rounded-lg border border-[hsl(var(--border))] text-[hsl(var(--muted-foreground))] transition hover:bg-[hsl(var(--muted))] hover:text-[hsl(var(--foreground))] cursor-pointer"
                title="返回选择网盘"
                @click="state.step = 'pick'"
              >
                <ArrowLeft class="h-4 w-4" />
              </button>
              <DriveIcon v-if="state.step === 'config' && state.drive_type" :code="state.drive_type" :name="currentDriveType?.drive_name" size="sm" />
              <h3 class="text-base font-semibold text-[hsl(var(--foreground))]">
                {{ isEditing ? '编辑网盘账号' : (state.step === 'pick' ? '添加网盘账号' : `配置 ${currentDriveType?.drive_name || state.drive_type}`) }}
              </h3>
            </div>
            <button
              type="button"
              class="rounded-lg p-1.5 hover:bg-[hsl(var(--muted))] transition-colors cursor-pointer"
              @click="handleClose"
            >
              <X class="h-4 w-4 text-[hsl(var(--muted-foreground))]" />
            </button>
          </div>

          <!-- Two-step indicator (create mode only) -->
          <div v-if="!isEditing" class="flex items-center gap-2.5 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/.3)] px-5 py-2.5 text-xs">
            <button
              type="button"
              class="inline-flex items-center gap-1.5 transition cursor-pointer"
              :class="state.step === 'pick' ? 'font-semibold text-[hsl(var(--primary))]' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
              @click="state.step = 'pick'"
            >
              <span
                class="inline-flex h-4 w-4 items-center justify-center rounded-full text-[10px] font-bold"
                :class="state.step === 'pick' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
              >1</span>
              选择网盘
            </button>
            <span class="h-px w-6 bg-[hsl(var(--border))]" />
            <span
              class="inline-flex items-center gap-1.5"
              :class="state.step === 'config' ? 'font-semibold text-[hsl(var(--primary))]' : 'text-[hsl(var(--muted-foreground))]'"
            >
              <span
                class="inline-flex h-4 w-4 items-center justify-center rounded-full text-[10px] font-bold"
                :class="state.step === 'config' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))]' : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'"
              >2</span>
              输入配置
            </span>
          </div>

          <!-- Step 1: Searchable Drive Type Card Grid -->
          <div v-if="!isEditing && state.step === 'pick'" class="flex-1 overflow-y-auto px-5 py-4">
            <div class="relative mb-4">
              <Search class="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-[hsl(var(--muted-foreground))]" />
              <Input v-model="state.driveKeyword" class="pl-9" placeholder="搜索网盘名称或标识，例如：夸克 / 115 / 天翼..." />
            </div>
            <div class="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
              <button
                v-for="item in filteredDriveTypes"
                :key="item.code"
                type="button"
                class="group flex flex-col items-start gap-2.5 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--card))] p-3.5 text-left transition hover:-translate-y-0.5 hover:border-[hsl(var(--primary))]/50 hover:shadow-md cursor-pointer"
                :class="state.drive_type === item.code ? 'ring-2 ring-[hsl(var(--primary))]' : ''"
                @click="pickDrive(item.code)"
              >
                <div class="flex w-full items-center gap-2.5">
                  <DriveIcon :code="item.code" :name="item.drive_name" size="lg" />
                  <div class="min-w-0 flex-1">
                    <div class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">{{ item.drive_name }}</div>
                    <div class="mt-0.5 truncate text-[11px] text-[hsl(var(--muted-foreground))]">{{ driveLoginHint(item.code) }}</div>
                  </div>
                </div>
                <div class="flex flex-wrap gap-1">
                  <span
                    v-for="cap in driveCaps(item.code)"
                    :key="cap"
                    class="rounded-md bg-[hsl(var(--muted))] px-1.5 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))]"
                  >{{ cap }}</span>
                </div>
              </button>
            </div>
          </div>

          <!-- Step 2: Config Body -->
          <div v-else class="flex-1 overflow-y-auto px-5 py-5 space-y-6">
            <!-- 基本信息 -->
            <div class="grid gap-4 sm:grid-cols-2">
              <div class="space-y-2">
                <label class="text-sm text-[hsl(var(--muted-foreground))]">账号名称</label>
                <Input v-model="state.name" placeholder="例如：夸克主账号" @blur="checkRenameRefs" />
                <p v-if="renameRefsHint" class="rounded-md border border-amber-500/35 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-600 dark:text-amber-300">
                  {{ renameRefsHint }}
                </p>
              </div>

              <div class="space-y-2">
                <label class="text-sm text-[hsl(var(--muted-foreground))]">当前网盘类型</label>
                <div class="flex h-10 items-center justify-between rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--muted)/.45)] px-3 text-sm">
                  <span class="inline-flex items-center gap-2 font-medium text-[hsl(var(--foreground))]">
                    <DriveIcon :code="state.drive_type" :name="currentDriveType?.drive_name" size="xs" />
                    {{ currentDriveType?.drive_name || state.drive_type }}
                  </span>
                  <button
                    v-if="!isEditing"
                    type="button"
                    class="text-xs font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                    @click="state.step = 'pick'"
                  >
                    更换网盘
                  </button>
                </div>
              </div>
            </div>

            <!-- v3.3.0 WP-7: 统一三块有序排布（编辑态默认业务目录+高级路径置顶、凭据默认折叠；新建态凭据置顶） -->
            <div class="flex flex-col gap-6">
            <!-- 登录配置 -->
            <div class="space-y-4" :class="isEditing ? 'order-2' : 'order-1'">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">
                  {{ isEditing ? '② 登录凭据' : '① 登录认证' }}
                </h4>
                <div v-if="isEditing" class="flex items-center gap-2">
                  <Button
                    v-if="canInlineQrcode"
                    type="button"
                    size="sm"
                    variant="outline"
                    class="h-7 px-2.5 text-xs"
                    @click="credentialsSectionOpen = true; startInlineQr()"
                  >
                    <QrCode class="mr-1 h-3 w-3" />
                    重新扫码更新
                  </Button>
                  <Button
                    v-if="canInlineSms"
                    type="button"
                    size="sm"
                    variant="outline"
                    class="h-7 px-2.5 text-xs"
                    @click="credentialsSectionOpen = true; resetInlineSms()"
                  >
                    <Smartphone class="mr-1 h-3 w-3" />
                    重新短信登录
                  </Button>
                  <button
                    type="button"
                    class="text-xs font-medium text-[hsl(var(--primary))] hover:underline cursor-pointer"
                    @click="credentialsSectionOpen = !credentialsSectionOpen"
                  >
                    {{ credentialsSectionOpen ? '收起凭据' : '展开编辑凭据' }}
                  </button>
                </div>
              </div>

              <div
                v-if="isEditing && !credentialsSectionOpen"
                class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-500/35 bg-emerald-500/5 px-3.5 py-2.5 text-xs text-[hsl(var(--muted-foreground))]"
              >
                <div class="flex items-center gap-2">
                  <CheckCircle2 class="h-4 w-4 shrink-0 text-emerald-500" />
                  <span>已配置登录凭据（未改动时保存会完整保留原凭据；如需换号或续期可点右上角「重新扫码更新」）。</span>
                </div>
              </div>

              <div v-if="!isEditing || credentialsSectionOpen" class="space-y-4">
              <div
                v-if="isEditing"
                class="rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--muted))] px-3 py-2 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]"
              >
                当前显示的是已保存的登录参数，保存后会保留未修改的存量字段。
              </div>

              <div
                v-if="isTvCredentialDrive"
                class="rounded-xl border border-amber-500/40 bg-amber-500/10 px-3 py-2.5 text-xs leading-relaxed text-amber-600 dark:text-amber-300"
              >
                <div class="font-semibold">TV 扫码与网页 Cookie 能力说明</div>
                <p class="mt-1">
                  TV 扫码仅产出 TV 刷新令牌（不含网页 Cookie），<strong>不支持查询空间容量与 302 直链</strong>。如需完整功能，请浏览器登录网盘网页版 → 按 F12 打开 Network → 复制任意请求的 <code class="rounded bg-black/15 px-1">cookie</code> 请求头粘贴到下方 Cookie 字段。
                </p>
              </div>

              <!-- 抽屉内嵌扫码获取凭据（支持 115 / 天翼 / 阿里云盘 / 夸克网页 / UC 网页） -->
              <div
                v-if="canInlineQrcode"
                class="space-y-3 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--muted))]/30 p-3"
              >
                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
                    <QrCode class="h-4 w-4 text-[hsl(var(--primary))]" />
                    <span>
                      {{
                        isDualWebTvQrDrive
                          ? (qrChannel === 'tv' ? 'TV 扫码（获取 TV 令牌 · 真 302 与 4K 转码必选）' : '网页扫码（获取 Cookie · 扫盘/整理必选）')
                          : isTvCredentialDrive
                            ? 'TV 扫码填入凭据'
                            : '扫码获取登录凭据'
                      }}
                    </span>
                  </div>
                  <div class="flex items-center gap-1.5">
                    <select
                      v-if="hasClientTypeSelect"
                      v-model="qrState.clientType"
                      class="h-7 rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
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
                      :disabled="qrState.loading"
                      @click="startInlineQr()"
                    >
                      <RefreshCw v-if="qrState.loading" class="mr-1 h-3 w-3 animate-spin" />
                      <QrCode v-else class="mr-1 h-3 w-3" />
                      {{ qrState.imageSrc ? '刷新二维码' : '生成二维码' }}
                    </Button>
                  </div>
                </div>
                <div
                  v-if="isDualWebTvQrDrive"
                  class="inline-flex flex-wrap gap-1 rounded-lg border border-[hsl(var(--border))] bg-[hsl(var(--background)/0.75)] p-0.5"
                >
                  <button
                    type="button"
                    class="rounded-md px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer"
                    :class="qrChannel === 'web' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                    @click="startInlineQr('web')"
                  >
                    网页扫码（获取 Cookie）
                  </button>
                  <button
                    type="button"
                    class="rounded-md px-2.5 py-1 text-xs font-medium transition-colors cursor-pointer"
                    :class="qrChannel === 'tv' ? 'bg-[hsl(var(--primary))] text-[hsl(var(--primary-foreground))] shadow-sm' : 'text-[hsl(var(--muted-foreground))] hover:text-[hsl(var(--foreground))]'"
                    @click="startInlineQr('tv')"
                  >
                    TV 扫码（获取 TV 令牌）
                  </button>
                </div>
                <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  {{ qrcodeGuideText(state.drive_type, qrChannel) }}
                </p>

                <div
                  v-if="qrState.confirmed"
                  class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-400"
                >
                  <div class="flex items-center gap-2 min-w-0">
                    <CheckCircle2 class="h-4 w-4 shrink-0" />
                    <span>扫码成功！凭据已自动填入，可直接点选云盘目录，补全名称后保存即可。</span>
                  </div>
                  <div class="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      class="rounded-md border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-medium hover:bg-emerald-500/25 cursor-pointer"
                      @click="openDirPicker('default_transfer_dir')"
                    >
                      选转存目录
                    </button>
                    <button
                      type="button"
                      class="rounded-md border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-medium hover:bg-emerald-500/25 cursor-pointer"
                      @click="openDirPicker('default_library_root')"
                    >
                      选媒体库目录
                    </button>
                  </div>
                </div>

                <div v-else-if="qrState.imageSrc" class="flex flex-col items-center gap-2 pt-1">
                  <img
                    :src="qrState.imageSrc"
                    alt="登录二维码"
                    class="h-[180px] w-[180px] rounded-lg border border-[hsl(var(--border))] bg-white p-1.5 object-contain"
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

              <!-- v2.31.0: 抽屉内嵌「手机号 + 短信验证码」一键获取凭据（支持天翼 189 / 移动 139 / 123 / 光鸭） -->
              <div
                v-if="canInlineSms"
                class="space-y-2.5 rounded-lg border border-sky-500/30 bg-sky-500/5 p-3"
              >
                <div class="flex items-center gap-1.5 text-xs font-medium text-[hsl(var(--foreground))]">
                  <Smartphone class="h-4 w-4 text-sky-500" />
                  <span>手机号 + 短信验证码一键登录（免输密码 / 自动填入凭据）</span>
                </div>
                <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                  {{ smsState.hint || '填写绑定手机号并获取短信验证码，验证通过后自动填入 Cookie / Authorization 凭据；若选择下方账密登录并在保存后触发二次短信校验，也会自动弹出验证码窗口。' }}
                </p>

                <div
                  v-if="smsState.confirmed"
                  class="flex flex-wrap items-center justify-between gap-2 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-700 dark:text-emerald-400"
                >
                  <div class="flex items-center gap-2 min-w-0">
                    <CheckCircle2 class="h-4 w-4 shrink-0" />
                    <span>短信登录成功！凭据已自动填入，可直接点选云盘目录，补全名称后保存即可。</span>
                  </div>
                  <div class="flex items-center gap-1.5 shrink-0">
                    <button
                      type="button"
                      class="rounded-md border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-medium hover:bg-emerald-500/25 cursor-pointer"
                      @click="openDirPicker('default_transfer_dir')"
                    >
                      选转存目录
                    </button>
                    <button
                      type="button"
                      class="rounded-md border border-emerald-500/40 bg-emerald-500/15 px-2 py-0.5 text-[11px] font-medium hover:bg-emerald-500/25 cursor-pointer"
                      @click="openDirPicker('default_library_root')"
                    >
                      选媒体库目录
                    </button>
                  </div>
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
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      class="h-8 shrink-0 min-w-[104px] text-xs"
                      :disabled="smsState.sending || smsState.cooldown > 0"
                      @click="handleInlineSendSms"
                    >
                      {{ smsState.sending ? '发送中...' : smsState.cooldown > 0 ? `${smsState.cooldown}s 后重发` : '获取验证码' }}
                    </Button>
                  </div>

                  <!-- 发送前若触发图形验证码 -->
                  <div
                    v-if="smsState.captchaSessionId"
                    class="flex flex-wrap items-center gap-2 rounded-md border border-amber-500/40 bg-amber-500/10 p-2"
                  >
                    <img
                      v-if="smsState.captchaImageBase64"
                      :src="`data:image/png;base64,${smsState.captchaImageBase64}`"
                      alt="captcha"
                      class="h-9 rounded border border-[hsl(var(--border))] bg-white object-contain"
                    />
                    <Input
                      v-model="smsState.captchaCode"
                      placeholder="输入图形验证码"
                      class="h-8 flex-1 text-xs"
                      @keyup.enter="handleInlineSubmitSmsCaptcha"
                    />
                    <Button
                      type="button"
                      size="sm"
                      class="h-8 text-xs"
                      :disabled="smsState.captchaSubmitting || !smsState.captchaCode.trim()"
                      @click="handleInlineSubmitSmsCaptcha"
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
                      @keyup.enter="smsState.code.trim() && !smsState.submitting && handleInlineSubmitSms()"
                    />
                    <Button
                      type="button"
                      size="sm"
                      class="h-8 shrink-0 text-xs"
                      :disabled="smsState.submitting || !smsState.code.trim()"
                      @click="handleInlineSubmitSms"
                    >
                      {{ smsState.submitting ? '验证中...' : '验证并填入' }}
                    </Button>
                  </div>
                </div>
              </div>

              <div
                v-if="nonPathDriveFields.length"
                class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.15)] overflow-hidden"
              >
                <button
                  v-if="!isEditing && (canInlineQrcode || canInlineSms)"
                  type="button"
                  class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left transition-colors hover:bg-[hsl(var(--muted)/.3)] cursor-pointer"
                  @click="manualCredentialsOpen = !manualCredentialsOpen"
                >
                  <div class="flex min-w-0 items-center gap-2">
                    <ChevronDown v-if="manualCredentialsOpen" class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <ChevronRight v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <div class="min-w-0">
                      <div class="text-xs font-medium text-[hsl(var(--foreground))]">
                        手动填写 Cookie / 登录参数（备选）
                      </div>
                      <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                        已通过上方扫码或短信登录时无需展开；如需手动粘贴网页 Cookie 或查看参数请点此展开。
                      </p>
                    </div>
                  </div>
                </button>
                <div
                  v-if="isEditing || (!canInlineQrcode && !canInlineSms) || manualCredentialsOpen"
                  class="space-y-4 px-4 py-4"
                  :class="!isEditing && (canInlineQrcode || canInlineSms) ? 'border-t border-[hsl(var(--border)/0.7)]' : ''"
                >
              <div v-for="field in nonPathDriveFields" :key="field.key" class="space-y-2">
                <label class="flex items-center justify-between text-xs font-medium text-[hsl(var(--foreground))]">
                  <span>{{ field.label || field.key }}</span>
                  <button
                    v-if="isDualWebTvQrDrive && field.key === 'refresh_token'"
                    type="button"
                    class="inline-flex items-center gap-1 rounded-md border border-[hsl(var(--primary)/0.45)] bg-[hsl(var(--primary)/0.1)] px-2 py-0.5 text-[11px] font-medium text-[hsl(var(--primary))] hover:bg-[hsl(var(--primary)/0.2)] cursor-pointer"
                    @click="startInlineQr('tv')"
                  >
                    <QrCode class="h-3 w-3" />
                    一键 TV 扫码
                  </button>
                </label>

                <!-- Switch -->
                <label
                  v-if="field.input_type === 'switch'"
                  class="flex items-center gap-2 text-sm cursor-pointer"
                >
                  <input
                    type="checkbox"
                    v-model="state.configData[field.key]"
                    class="h-4 w-4 rounded border-[hsl(var(--input))] accent-[hsl(var(--primary))]"
                  />
                  <span class="text-[hsl(var(--foreground))]">{{ state.configData[field.key] ? '开启' : '关闭' }}</span>
                </label>

                <!-- Number -->
                <Input
                  v-else-if="field.input_type === 'number'"
                  v-model="state.configData[field.key]"
                  type="number"
                  :placeholder="field.placeholder || ''"
                />

                <!-- F-110: 多同步根目录（每行一个，保存为数组；不得互相包含） -->
                <div v-else-if="isMultiRootPathField(field.key)" class="space-y-1">
                  <textarea
                    v-model="state.configData[field.key]"
                    :placeholder="field.placeholder || '每行填写一个网盘目录，例如：\n/媒体库\n/转存目录'"
                    rows="3"
                    class="flex w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-xs text-[hsl(var(--foreground))] ring-offset-[hsl(var(--background))] placeholder:text-[hsl(var(--muted-foreground))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[hsl(var(--ring))] focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50 resize-y"
                  />
                  <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                    支持多根目录（每行一个），根目录间不得互相包含；暂存目录（如 /转存目录）默认不生成 .strm，变更根目录后将自动全量重建缓存。
                  </p>
                </div>

                <!-- Textarea -->
                <textarea
                  v-else-if="field.input_type === 'textarea'"
                  v-model="state.configData[field.key]"
                  :placeholder="field.placeholder || ''"
                  :rows="field.secret ? 4 : 3"
                  class="flex w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))] ring-offset-[hsl(var(--background))] placeholder:text-[hsl(var(--muted-foreground))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[hsl(var(--ring))] focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50 resize-none"
                />

                <!-- cloud189 家庭云 ID：下拉选择（展示 remarkName，保存 familyId） -->
                <div v-else-if="isFamilyField(field.key)" class="space-y-1.5">
                  <div v-if="isEditing" class="flex items-center gap-2">
                    <select
                      v-model="state.configData[field.key]"
                      :disabled="familyLoading"
                      class="flex h-10 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 text-sm text-[hsl(var(--foreground))] ring-offset-[hsl(var(--background))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[hsl(var(--ring))] focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50"
                    >
                      <option value="">不使用家庭云</option>
                      <option v-for="f in familyOptions" :key="f.family_id" :value="String(f.family_id)">
                        {{ f.remark_name || f.family_id }}
                      </option>
                      <option v-if="currentFamilyIdMissing" :value="currentFamilyIdMissing">
                        {{ currentFamilyIdMissing }}（当前已保存）
                      </option>
                    </select>
                    <button
                      type="button"
                      class="rounded-md border border-[hsl(var(--input))] p-2.5 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] disabled:cursor-not-allowed disabled:opacity-50"
                      title="重新获取家庭云列表"
                      :disabled="familyLoading"
                      @click="loadFamilyOptions(true)"
                    >
                      <RefreshCw class="h-4 w-4" :class="familyLoading ? 'animate-spin' : ''" />
                    </button>
                  </div>
                  <Input
                    v-else
                    v-model="state.configData[field.key]"
                    :placeholder="field.placeholder || '保存账号并登录后可下拉选择'"
                  />
                  <p v-if="familyError" class="text-xs text-[hsl(var(--destructive))]">{{ familyError }}</p>
                  <p v-else-if="isEditing && !familyLoading && !familyOptions.length" class="text-xs text-[hsl(var(--muted-foreground))]">
                    未获取到家庭云，可点右侧按钮重试（需账号已登录）
                  </p>
                </div>

                <!-- Password / Text -->
                <div v-else class="relative">
                  <Input
                    v-model="state.configData[field.key]"
                    :type="field.input_type === 'password' && !isSecretFieldRevealed(field.key) ? 'password' : 'text'"
                    :placeholder="field.placeholder || ''"
                    :class="field.input_type === 'password' ? 'pr-10' : ''"
                  />
                  <button
                    v-if="field.input_type === 'password'"
                    type="button"
                    class="absolute right-3 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))]"
                    :aria-label="isSecretFieldRevealed(field.key) ? '隐藏' : '显示'"
                    @click="toggleSecretField(field.key)"
                  >
                    <EyeOff v-if="isSecretFieldRevealed(field.key)" class="h-4 w-4" />
                    <Eye v-else class="h-4 w-4" />
                  </button>
                </div>

                <p v-if="hasNonAsciiCookieWarning(field)" class="rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 py-1.5 text-[11px] text-amber-600 dark:text-amber-300">
                  检测到 Cookie 中包含中文或非 ASCII 字符，请确认没有把路径或说明文字误粘贴进来（保存后后端会自动编码/过滤）。
                </p>
                <p v-if="field.description" class="text-xs text-[hsl(var(--muted-foreground))]">
                  {{ field.description }}
                </p>
              </div>

                </div>
              </div>

              <OpenListDriveForm
                v-if="state.drive_type === 'openlist'"
                :config-data="state.configData"
                :account-id="props.editAccount?.id"
              />

              <!-- v2.48.0: 进阶 · 开放平台凭据与实验加速（默认折叠，保持纯 Cookie/扫码主表单紧凑） -->
              <!-- U-2: 115 生活事件与极速建库独立分区（Cookie 即可用，不再深埋在开放平台凭据里） -->
              <div
                v-if="cloud115AccelDriveFields.length"
                class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.15)] overflow-hidden"
              >
                <button
                  type="button"
                  class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left transition-colors hover:bg-[hsl(var(--muted)/.3)] cursor-pointer"
                  @click="advanced115AccelOpen = !advanced115AccelOpen"
                >
                  <div class="flex min-w-0 items-center gap-2">
                    <ChevronDown v-if="advanced115AccelOpen" class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <ChevronRight v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <div class="min-w-0">
                      <div class="flex flex-wrap items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))]">
                        <span>115 生活事件与极速建库（无需开放平台，Cookie 即可用）</span>
                        <span
                          v-if="cloud115AccelBadgeLabel"
                          class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                        >
                          {{ cloud115AccelBadgeLabel }}
                        </span>
                        <span
                          v-else
                          class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))]"
                        >
                          按需开启
                        </span>
                      </div>
                      <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                        站内追剧/整理/删改已内置 0 秒同步 STRM；此处配置 115 官方 App/网页端等站外操作的生活事件监听（新建主号默认开启「标准定时增量」），以及删除事件同步清理 STRM 与扁平全量极速扫盘。
                      </p>
                    </div>
                  </div>
                </button>

                <div v-if="advanced115AccelOpen" class="space-y-4 border-t border-[hsl(var(--border)/0.7)] px-4 py-4">
                  <div
                    v-if="hasLegacyBoth115LifeModes"
                    class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-[11px] text-amber-700 dark:text-amber-300"
                  >
                    检测到旧配置曾同时勾选了两项监听：当前实际以「高频实时监听」生效，保存后将自动规范为单选，避免重复拉取与游标冲突。
                  </div>

                  <!-- 115 生活事件监听模式：三态互斥单选（彻底杜绝双勾困惑） -->
                  <div class="space-y-2.5">
                    <label class="block text-xs font-medium text-[hsl(var(--foreground))]">
                      115 生活事件增量监听模式（三选一互斥 · 仅监听站外操作，需 115 App 开启「最近操作」）
                    </label>
                    <div class="grid gap-2 sm:grid-cols-3">
                      <button
                        type="button"
                        class="flex flex-col items-start rounded-lg border px-3 py-2.5 text-left transition cursor-pointer"
                        :class="
                          cloud115LifeMode === 'off'
                            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] hover:bg-[hsl(var(--muted)/0.4)]'
                        "
                        @click="cloud115LifeMode = 'off'"
                      >
                        <span class="text-xs font-semibold text-[hsl(var(--foreground))]">关闭监听</span>
                        <span class="mt-0.5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                          仅按需手动或定时扫盘，零后台生活事件请求
                        </span>
                      </button>

                      <button
                        type="button"
                        class="flex flex-col items-start rounded-lg border px-3 py-2.5 text-left transition cursor-pointer"
                        :class="
                          cloud115LifeMode === 'delta'
                            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] hover:bg-[hsl(var(--muted)/0.4)]'
                        "
                        @click="cloud115LifeMode = 'delta'"
                      >
                        <div class="flex items-center gap-1.5">
                          <span class="text-xs font-semibold text-[hsl(var(--foreground))]">标准定时增量</span>
                          <span class="rounded-full bg-emerald-500/15 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300">推荐</span>
                        </div>
                        <span class="mt-0.5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                          分钟级低频拉取变动目录并联动 STRM，最稳低风控
                        </span>
                      </button>

                      <button
                        type="button"
                        class="flex flex-col items-start rounded-lg border px-3 py-2.5 text-left transition cursor-pointer"
                        :class="
                          cloud115LifeMode === 'realtime'
                            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.08)] ring-1 ring-[hsl(var(--primary)/0.35)]'
                            : 'border-[hsl(var(--border))] bg-[hsl(var(--background)/0.65)] hover:bg-[hsl(var(--muted)/0.4)]'
                        "
                        @click="cloud115LifeMode = 'realtime'"
                      >
                        <span class="text-xs font-semibold text-[hsl(var(--foreground))]">高频实时监听</span>
                        <span class="mt-0.5 text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                          秒级常驻监听直推 STRM 与 Emby 局部刷新
                        </span>
                      </button>
                    </div>

                    <div v-if="cloud115LifeMode === 'delta'" class="space-y-1.5 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.55)] p-3">
                      <label class="block text-xs font-medium text-[hsl(var(--foreground))]">
                        定时增量轮询间隔（分钟）
                      </label>
                      <Input
                        v-model="state.configData.life_delta_interval_minutes"
                        type="number"
                        min="2"
                        max="60"
                        placeholder="5"
                        class="h-8 text-xs"
                      />
                      <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                        建议 3–15 分钟（允许范围 2–60），按间隔定向刷新发生变动的目录并联动 STRM。
                      </p>
                    </div>

                    <div v-else-if="cloud115LifeMode === 'realtime'" class="space-y-1.5 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.55)] p-3">
                      <label class="block text-xs font-medium text-[hsl(var(--foreground))]">
                        高频实时监听间隔（秒）
                      </label>
                      <Input
                        v-model="state.configData.life_realtime_interval_seconds"
                        type="number"
                        min="15"
                        max="120"
                        placeholder="20"
                        class="h-8 text-xs"
                      />
                      <p class="text-[11px] text-[hsl(var(--muted-foreground))]">
                        建议 20–30 秒（允许范围 15–120），独立常驻监听协程直推 STRM 与 Emby 局部刷新；遇 405 自动退避并切 WebAPI 24h 兜底。
                      </p>
                    </div>
                  </div>

                  <div
                    v-for="field in cloud115OtherAccelFields"
                    :key="field.key"
                    class="space-y-2 transition-opacity"
                    :class="is115OtherFieldDimmed(field.key) ? 'opacity-60' : ''"
                  >
                    <label class="flex items-center justify-between text-xs font-medium text-[hsl(var(--foreground))]">
                      <span>{{ field.label || field.key }}</span>
                    </label>
                    <label
                      v-if="field.input_type === 'switch'"
                      class="flex items-center gap-2 text-sm cursor-pointer"
                    >
                      <input
                        type="checkbox"
                        v-model="state.configData[field.key]"
                        class="h-4 w-4 rounded border-[hsl(var(--input))] accent-[hsl(var(--primary))]"
                      />
                      <span class="text-xs text-[hsl(var(--foreground))]">{{ state.configData[field.key] ? '已开启' : '未开启' }}</span>
                    </label>
                    <Input
                      v-else-if="field.input_type === 'number'"
                      v-model="state.configData[field.key]"
                      type="number"
                      :placeholder="field.placeholder || ''"
                    />
                    <Input
                      v-else
                      v-model="state.configData[field.key]"
                      type="text"
                      :placeholder="field.placeholder || ''"
                    />
                    <p v-if="field.description" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      {{ field.description }}
                    </p>
                  </div>
                </div>
              </div>

              <div
                v-if="advancedOpenApiDriveFields.length"
                class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.15)] overflow-hidden"
              >
                <button
                  type="button"
                  class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left transition-colors hover:bg-[hsl(var(--muted)/.3)] cursor-pointer"
                  @click="advancedOpenApiOpen = !advancedOpenApiOpen"
                >
                  <div class="flex min-w-0 items-center gap-2">
                    <ChevronDown v-if="advancedOpenApiOpen" class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <ChevronRight v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                    <div class="min-w-0">
                      <div class="flex flex-wrap items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))]">
                        <span>进阶：开放平台凭据与实验加速（可选）</span>
                        <span
                          v-if="hasCustomOpenApiFields"
                          class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] font-medium text-sky-700 dark:text-sky-300"
                        >
                          已配置
                        </span>
                        <span
                          v-else
                          class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--muted-foreground))]"
                        >
                          选填
                        </span>
                      </div>
                      <p class="mt-0.5 text-[11px] text-[hsl(var(--muted-foreground))]">
                        {{ openApiDriveTip }}
                      </p>
                    </div>
                  </div>
                </button>

                <div v-if="advancedOpenApiOpen" class="space-y-4 border-t border-[hsl(var(--border)/0.7)] px-4 py-4">
                  <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.65)] px-3 py-2 text-[11px] text-[hsl(var(--muted-foreground))]">
                    <span>
                      提示：编辑时以 <code class="rounded bg-[hsl(var(--muted))] px-1">****</code> 展示的已保存密钥保持不改将自动保留原值，无需重复粘贴。
                    </span>
                    <a
                      href="/docs#drive-openapi"
                      target="_blank"
                      rel="noopener noreferrer"
                      class="inline-flex shrink-0 items-center gap-1 font-medium text-[hsl(var(--primary))] hover:underline"
                    >
                      <BookOpen class="h-3 w-3" />
                      凭据获取指引
                    </a>
                  </div>
                  <div v-for="field in advancedOpenApiDriveFields" :key="field.key" class="space-y-2">
                    <label class="flex items-center justify-between text-xs font-medium text-[hsl(var(--foreground))]">
                      <span>{{ field.label || field.key }}</span>
                    </label>

                    <label
                      v-if="field.input_type === 'switch'"
                      class="flex items-center gap-2 text-sm cursor-pointer"
                    >
                      <input
                        type="checkbox"
                        v-model="state.configData[field.key]"
                        class="h-4 w-4 rounded border-[hsl(var(--input))] accent-[hsl(var(--primary))]"
                      />
                      <span class="text-xs text-[hsl(var(--foreground))]">{{ state.configData[field.key] ? '已开启' : '未开启' }}</span>
                    </label>

                    <Input
                      v-else-if="field.input_type === 'number'"
                      v-model="state.configData[field.key]"
                      type="number"
                      :placeholder="field.placeholder || ''"
                    />

                    <textarea
                      v-else-if="field.input_type === 'textarea'"
                      v-model="state.configData[field.key]"
                      :placeholder="field.placeholder || ''"
                      rows="2"
                      class="flex w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 text-xs text-[hsl(var(--foreground))] ring-offset-[hsl(var(--background))] placeholder:text-[hsl(var(--muted-foreground))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[hsl(var(--ring))] focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50 resize-y"
                    />

                    <div v-else class="relative">
                      <Input
                        v-model="state.configData[field.key]"
                        :type="field.input_type === 'password' && !isSecretFieldRevealed(field.key) ? 'password' : 'text'"
                        :placeholder="field.placeholder || ''"
                        :class="field.input_type === 'password' ? 'pr-10' : ''"
                      />
                      <button
                        v-if="field.input_type === 'password'"
                        type="button"
                        class="absolute right-3 top-1/2 -translate-y-1/2 text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))]"
                        :aria-label="isSecretFieldRevealed(field.key) ? '隐藏' : '显示'"
                        @click="toggleSecretField(field.key)"
                      >
                        <EyeOff v-if="isSecretFieldRevealed(field.key)" class="h-4 w-4" />
                        <Eye v-else class="h-4 w-4" />
                      </button>
                    </div>

                    <p v-if="field.description" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                      {{ field.description }}
                    </p>
                  </div>
                </div>
              </div>
              </div>
            </div>

            <!-- v3.3.2 Phase U2: 第 2+ 账号意图向导（薄组件独立挂载，支持同盘原子升格与跨盘定位） -->
            <div v-if="!isEditing && state.drive_type && (props.accounts || []).length > 0" class="order-1">
              <SecondDriveIntentWizard
                :drive-type="state.drive_type"
                :existing-accounts="props.accounts || []"
                :selected-intent="secondDriveIntent"
                @select="handleSelectSecondDriveIntent"
              />
            </div>

            <!-- v3.3.0 WP-7: 默认业务目录置于「高级：自定义扫盘与 STRM 路径」正上方（编辑态整体置顶，新建态紧随登录认证；播放子号/纯秒传灾备盘自动收起无关目录配置） -->
            <div ref="businessDirsSectionRef" class="space-y-4" :class="isEditing ? 'order-1' : 'order-2'">
            <div
              v-if="state.account_role === 'sub_player' || state.account_role === 'cas_backup'"
              :data-testid="state.account_role === 'cas_backup' ? 'cas-backup-dirs-omitted-hint' : 'sub-player-dirs-omitted-hint'"
              class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-emerald-500/30 bg-emerald-500/5 px-4 py-3 text-xs text-[hsl(var(--muted-foreground))]"
            >
              <div class="flex items-center gap-2 min-w-0">
                <CheckCircle2 class="h-4 w-4 shrink-0 text-emerald-500" />
                <span v-if="state.account_role === 'cas_backup'">
                  <b class="text-[hsl(var(--foreground))]">纯秒传灾备盘无需配置业务目录与 STRM 路径</b>：该账号仅接收 CAS 跨盘秒传副本与提供 302 灾备播放，<b>禁止被追剧任务选中</b>、不扫盘不生成重复 .strm，完成登录认证后即可直接保存。
                  <template v-if="casAutoClearedDirs">
                    <span class="ml-1 font-medium text-emerald-700 dark:text-emerald-300">（已自动清空原业务目录与自定义扫盘路径，保存后生效）</span>
                  </template>
                </span>
                <span v-else>
                  <b class="text-[hsl(var(--foreground))]">播放分流子号无需配置业务目录与 STRM 路径</b>：该账号仅分担 302 播放并发，不扫盘、不生成重复 .strm，完成登录认证后即可直接保存。
                </span>
              </div>
              <button
                v-if="isEditing && state.account_role === 'cas_backup' && String(props.editAccount?.account_role || 'standalone') !== 'cas_backup'"
                type="button"
                class="shrink-0 rounded-md border border-emerald-500/40 bg-emerald-500/10 px-2 py-1 text-[11px] font-medium text-emerald-700 hover:bg-emerald-500/20 dark:text-emerald-300 cursor-pointer"
                @click="goStrmOrphanReconcile"
              >
                前往孤儿 STRM 对账清理 →
              </button>
            </div>
            <template v-else>
            <div class="space-y-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.2)] p-4">
              <div
                v-if="needsBusinessDirsReminder"
                data-testid="cas-to-primary-dirs-reminder"
                class="rounded-lg border border-amber-500/45 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-800 dark:text-amber-200"
              >
                已从「纯秒传灾备盘」切回主力存片盘，请按需填写下方<b>默认转存目录</b>与<b>默认媒体库根目录</b>；若两者继续留空，保存后暂不会参与 STRM 扫盘与生成。
              </div>
              <div>
                <h4 class="text-sm font-semibold text-[hsl(var(--foreground))]">
                  {{ isEditing ? '① 默认业务目录（全部填云盘内路径 · 一次配置全站复用）' : '② 默认业务目录（全部填云盘内路径 · 一次配置全站复用）' }}
                </h4>
                <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                  均填写<b>网盘内目录</b>（不是 NAS 本地目录）；配好后追剧推荐路径、手动整理目标库、监控目录预设与下方的<b>动静分离缓存 / STRM 扫描路径</b>均自动对齐，无需重复手填。
                </p>
              </div>
              <div class="grid gap-4 sm:grid-cols-2">
                <div class="space-y-1.5">
                  <label class="text-xs font-medium text-[hsl(var(--foreground))]">默认转存目录（云盘内 · 动态区）</label>
                  <div class="flex items-center gap-1.5">
                    <Input
                      v-model="state.default_transfer_dir"
                      placeholder="例如：/转存目录（登录凭据就绪后可点右侧选目录）"
                      class="h-9 text-xs font-mono"
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      class="h-9 shrink-0 px-2.5 text-xs"
                      :class="!canBrowseCloudDirs ? 'opacity-65' : ''"
                      :title="canBrowseCloudDirs ? '实时浏览云盘目录并点选' : '请先完成扫码登录或填写 Cookie / 凭据'"
                      @click="openDirPicker('default_transfer_dir')"
                    >
                      <FolderOpen class="mr-1 h-3.5 w-3.5" />
                      选目录
                    </Button>
                  </div>
                  <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                    新建追剧任务默认落此目录下（如 <code>/转存目录/剧名 (年份)</code>），且未自定义时自动作为动态缓存路径。
                  </p>
                </div>

                <div class="space-y-1.5">
                  <label class="text-xs font-medium text-[hsl(var(--foreground))]">默认媒体库根目录（云盘内 · 归档大库）</label>
                  <div class="flex items-center gap-1.5">
                    <Input
                      v-model="state.default_library_root"
                      placeholder="例如：/媒体库 或 /影视"
                      class="h-9 text-xs font-mono"
                    />
                    <Button
                      type="button"
                      size="sm"
                      variant="outline"
                      class="h-9 shrink-0 px-2.5 text-xs"
                      :class="!canBrowseCloudDirs ? 'opacity-65' : ''"
                      :title="canBrowseCloudDirs ? '实时浏览云盘目录并点选' : '请先完成扫码登录或填写 Cookie / 凭据'"
                      @click="openDirPicker('default_library_root')"
                    >
                      <FolderOpen class="mr-1 h-3.5 w-3.5" />
                      选目录
                    </Button>
                  </div>
                  <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                    手动整理/监控目标库预设，且未自定义时自动作为静态缓存与 STRM 扫描路径；<b>两个目录均留空则仅作 302 播放/辅助号，不参与 STRM 扫盘与生成</b>。
                  </p>
                </div>
              </div>

              <div
                v-if="suspiciousLocalDirFields.length"
                class="rounded-lg border border-amber-500/45 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-800 dark:text-amber-200"
              >
                ⚠ 检测到「{{ suspiciousLocalDirFields.join('、') }}」疑似填写了 NAS / 本地磁盘路径：此处必须填写<b>网盘内目录</b>，否则扫盘会报目录不存在或转存建错目录；建议直接点击上方「选目录」从云盘真实目录树挑选。
              </div>

              <div
                v-if="rootSlashDirFields.length"
                class="rounded-lg border border-amber-500/45 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-800 dark:text-amber-200"
              >
                ⚠ 「{{ rootSlashDirFields.join('、') }}」当前填写为网盘根目录 <code>/</code>，保存后可能触发整盘扫描（耗时较长且易触发网盘风控）；强烈建议点「选目录」挑选具体子目录（如 <code>/转存</code> 或 <code>/影视</code>），纯 302 播放号直接留空即可。
              </div>

              <div
                v-if="businessDirOverlapIssue"
                data-testid="business-dir-overlap-warning"
                class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/45 bg-amber-500/10 px-3 py-2 text-xs leading-relaxed text-amber-800 dark:text-amber-200"
              >
                <div class="min-w-0 flex-1">
                  <div class="font-semibold">⚠ {{ businessDirOverlapIssue.title }}</div>
                  <p class="mt-0.5">{{ businessDirOverlapIssue.detail }}</p>
                </div>
                <button
                  type="button"
                  data-testid="apply-flat-dirs-btn"
                  class="inline-flex shrink-0 items-center gap-1 rounded-md border border-amber-500/50 bg-amber-500/20 px-2.5 py-1 text-xs font-semibold text-amber-900 transition-colors hover:bg-amber-500/30 dark:text-amber-100 cursor-pointer"
                  @click="applyRecommendedFlatBusinessDirs"
                >
                  <Sparkles class="h-3 w-3" />
                  一键改为同级（/转存目录 + /媒体库）
                </button>
              </div>

              <!-- 实时生效路径预览条 + 高级覆盖冲突一键同步 -->
              <div
                v-if="advancedPathDriveFields.length"
                class="space-y-2 rounded-lg border px-3 py-2.5 text-xs"
                :class="
                  customAdvancedPathSync.hasMismatch
                    ? 'border-amber-500/45 bg-amber-500/10 text-amber-800 dark:text-amber-200'
                    : 'border-[hsl(var(--border)/0.75)] bg-[hsl(var(--background)/0.7)] text-[hsl(var(--muted-foreground))]'
                "
              >
                <div
                  v-if="customAdvancedPathSync.hasMismatch"
                  class="flex flex-wrap items-center justify-between gap-2 pb-1.5 border-b border-amber-500/25"
                >
                  <span class="font-medium">
                    检测到下方「高级自定义路径」仍保留旧值（{{ customAdvancedPathSync.mismatches.join('、') }}），已覆盖上方默认目录
                  </span>
                  <button
                    type="button"
                    class="inline-flex shrink-0 items-center gap-1 rounded-md border border-amber-500/50 bg-amber-500/20 px-2.5 py-1 text-xs font-semibold text-amber-900 transition-colors hover:bg-amber-500/30 dark:text-amber-100 cursor-pointer"
                    @click="syncDefaultDirsToAdvancedPaths"
                  >
                    <Sparkles class="h-3 w-3" />
                    一键同步到下方（恢复自动跟随）
                  </button>
                </div>
                <div class="flex flex-wrap items-center justify-between gap-x-3 gap-y-1.5">
                  <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
                    <span class="font-medium text-[hsl(var(--foreground))]">
                      {{ customAdvancedPathSync.hasPathOverride ? '当前生效（含高级自定义）' : '已自动生效（动静分离）' }}：
                    </span>
                    <span>
                      动态缓存
                      <code class="rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[hsl(var(--foreground))]">{{ effectivePathSummary.dynamicVal || '未设' }}</code>
                    </span>
                    <span>
                      静态大库
                      <code class="rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[hsl(var(--foreground))]">{{ effectivePathSummary.staticVal || '未设' }}</code>
                    </span>
                    <span>
                      STRM 扫描
                      <code class="rounded bg-[hsl(var(--muted))] px-1 py-0.5 text-[hsl(var(--foreground))]">{{ effectivePathSummary.strmVal || '未设' }}</code>
                    </span>
                    <span v-if="effectivePathSummary.outputSubdir">
                      本地输出子目录
                      <code class="rounded bg-sky-500/15 px-1 py-0.5 text-sky-700 dark:text-sky-300">/{{ effectivePathSummary.outputSubdir }}/</code>
                    </span>
                  </div>
                  <button
                    v-if="customAdvancedPathSync.hasPathOverride && !customAdvancedPathSync.hasMismatch"
                    type="button"
                    class="inline-flex shrink-0 items-center gap-1 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-0.5 text-xs text-[hsl(var(--foreground))] transition-colors hover:bg-[hsl(var(--muted))] cursor-pointer"
                    title="清空下方手动硬编码的自定义路径，改为自动跟随上方两个默认目录"
                    @click="syncDefaultDirsToAdvancedPaths"
                  >
                    <Sparkles class="h-3 w-3 text-[hsl(var(--primary))]" />
                    改为自动跟随上方
                  </button>
                </div>
              </div>
            </div>

            <!-- 高级自定义扫盘与 STRM 路径（紧贴默认业务目录正下方，默认折叠，留空自动沿用上方默认业务目录） -->
            <div
              v-if="advancedPathDriveFields.length"
              class="rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.15)] overflow-hidden"
            >
              <button
                type="button"
                class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left transition-colors hover:bg-[hsl(var(--muted)/.3)] cursor-pointer"
                @click="advancedPathsOpen = !advancedPathsOpen"
              >
                <div class="flex min-w-0 items-center gap-2">
                  <ChevronDown v-if="advancedPathsOpen" class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <ChevronRight v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2 text-sm font-semibold text-[hsl(var(--foreground))]">
                      <span>高级：自定义扫盘与 STRM 路径</span>
                      <span
                        v-if="hasCustomAdvancedPaths"
                        class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] font-medium text-sky-700 dark:text-sky-300"
                      >
                        已自定义
                      </span>
                      <span
                        v-else
                        class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                      >
                        自动推导中
                      </span>
                    </div>
                    <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                      多根目录或特殊目录隔离时才需展开填写；留空将自动沿用上方「默认业务目录」。
                    </p>
                  </div>
                </div>
              </button>

              <div v-if="advancedPathsOpen" class="space-y-4 border-t border-[hsl(var(--border)/0.7)] px-4 py-4">
                <div class="rounded-lg border border-sky-500/30 bg-sky-500/5 px-3.5 py-3 text-xs leading-relaxed text-[hsl(var(--muted-foreground))] space-y-1.5">
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="font-semibold text-[hsl(var(--foreground))]">
                      💡 扫描与 STRM 路径说明（以下全部填「云盘内路径」，不是本地 NAS 目录）
                    </div>
                    <div class="flex flex-wrap items-center gap-1.5">
                      <button
                        v-if="hasCustomAdvancedPaths"
                        type="button"
                        class="inline-flex items-center gap-1 rounded-md border border-emerald-500/40 bg-emerald-500/12 px-2 py-1 text-xs font-medium text-emerald-700 transition-colors hover:bg-emerald-500/20 dark:text-emerald-300 cursor-pointer"
                        @click="clearAdvancedPathsToAuto"
                      >
                        <Sparkles class="h-3 w-3" />
                        清空并自动跟随上方（推荐）
                      </button>
                      <button
                        type="button"
                        class="inline-flex items-center gap-1 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-1 text-xs text-[hsl(var(--muted-foreground))] transition-colors hover:text-[hsl(var(--foreground))] cursor-pointer"
                        title="将上方默认目录复制到下方自定义框，适合需要再手动追加多根目录的场景"
                        @click="applyDefaultDirsToAdvancedPaths"
                      >
                        复制上方目录用于多根微调
                      </button>
                    </div>
                  </div>
                  <div>• <b class="text-[hsl(var(--foreground))]">缓存路径（动态）</b>：定时扫盘的云盘变动目录（如 <code>/转存目录</code>），留空自动沿用上方「默认转存目录」；不要把几十 T 大库放这里。</div>
                  <div>• <b class="text-[hsl(var(--foreground))]">静态缓存路径</b>：已整理归档的云盘大库（如 <code>/媒体库</code>），仅首扫一次并支持断点续扫，留空自动沿用上方「默认媒体库根目录」。</div>
                  <div>• <b class="text-[hsl(var(--foreground))]">STRM 扫描路径</b>：需要扫描生成 <code>.strm</code> 的云盘目录（如 <code>/媒体库</code> 或 <code>/video</code>）；留空按「默认媒体库根目录 → 静态缓存路径 → 动态缓存路径」自动推导。</div>
                  <div>• <b class="text-[hsl(var(--foreground))]">STRM 输出子目录（可选）</b>：仅影响本地 NAS 落盘位置（相对 <code>StrmRootDir</code>，如填 <code>video</code> 或 <code>123/video</code>）；当云盘只扫 <code>/video</code> 又不想让内容直接平铺到 <code>/strm</code> 根目录时填写，不影响网盘直链路径。</div>
                  <div>• <b class="text-[hsl(var(--foreground))]">本地根目录说明</b>：生成的 <code>.strm</code> 默认写入 NAS 容器 <code>/strm</code>（在「设置 → 播放与 302」的 <code>StrmRootDir</code> 修改）。</div>
                </div>

                <div v-for="field in advancedPathDriveFields" :key="field.key" class="space-y-1.5">
                  <label class="flex items-center justify-between text-xs font-medium text-[hsl(var(--foreground))]">
                    <span>{{ field.label || field.key }}</span>
                    <a
                      href="/docs#drive-paths"
                      target="_blank"
                      rel="noopener noreferrer"
                      title="查看路径配置说明（新页面打开）"
                      class="inline-flex items-center gap-0.5 text-xs font-normal text-[hsl(var(--primary))] hover:underline"
                    >
                      <BookOpen class="h-3 w-3" />
                      路径说明
                    </a>
                  </label>

                  <div v-if="isMultiRootPathField(field.key)" class="space-y-1">
                    <textarea
                      v-model="state.configData[field.key]"
                      :placeholder="advancedPathPlaceholder(field.key, field.placeholder)"
                      rows="2"
                      class="flex w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-3 py-2 font-mono text-xs text-[hsl(var(--foreground))] ring-offset-[hsl(var(--background))] placeholder:text-[hsl(var(--muted-foreground))] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[hsl(var(--ring))] focus-visible:ring-offset-2 disabled:cursor-not-allowed disabled:opacity-50 resize-y"
                    />
                  </div>
                  <Input
                    v-else
                    v-model="state.configData[field.key]"
                    :placeholder="advancedPathPlaceholder(field.key, field.placeholder)"
                    class="h-9 text-xs font-mono"
                  />
                  <div
                    v-if="field.key === 'strm_output_subdir' && suggestedOutputSubdir"
                    class="flex flex-wrap items-center gap-2 pt-0.5"
                  >
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 rounded-md border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-xs font-medium text-sky-700 transition-colors hover:bg-sky-500/20 dark:text-sky-300 cursor-pointer"
                      @click="fillOutputSubdirFromScanPath"
                    >
                      <Sparkles class="h-3 w-3" />
                      一键复用扫描目录名：{{ suggestedOutputSubdir }}
                    </button>
                    <span class="text-xs text-[hsl(var(--muted-foreground))]">
                      落盘示例：<code class="rounded bg-[hsl(var(--muted))] px-1">/strm/{{ state.configData.strm_output_subdir || suggestedOutputSubdir }}/电影/...</code>
                    </span>
                  </div>
                  <p v-if="field.description" class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                    {{ field.description }}
                  </p>
                </div>
              </div>
            </div>
            </template>
            </div>

            <!-- Batch UX-3: 进阶选项（优先级 · 302 权重 · 容量预警 · 启用状态，默认折叠） -->
            <div class="order-3 rounded-xl border border-[hsl(var(--border))] bg-[hsl(var(--muted)/.15)] overflow-hidden">
              <button
                type="button"
                data-testid="advanced-options-toggle"
                class="flex w-full items-center justify-between gap-2 px-4 py-3 text-left transition-colors hover:bg-[hsl(var(--muted)/.3)] cursor-pointer"
                @click="advancedOptionsOpen = !advancedOptionsOpen"
              >
                <div class="flex min-w-0 items-center gap-2">
                  <ChevronDown v-if="advancedOptionsOpen" class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <ChevronRight v-else class="h-4 w-4 shrink-0 text-[hsl(var(--muted-foreground))]" />
                  <div class="min-w-0">
                    <div class="flex flex-wrap items-center gap-2 text-xs font-medium text-[hsl(var(--foreground))]">
                      <span>③ 角色与高级选项（主/子号分流 · 优先级 · 播放权重 · 状态开关）</span>
                      <span
                        v-if="state.account_role === 'sub_player'"
                        class="rounded-full bg-amber-500/15 px-2 py-0.5 text-[10px] font-medium text-amber-700 dark:text-amber-300"
                      >
                        已选：播放分流子号
                      </span>
                      <span
                        v-else-if="state.account_role === 'cas_backup'"
                        class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                      >
                        已选：纯秒传灾备盘
                      </span>
                      <span
                        v-else-if="hasCustomAdvancedOptions"
                        class="rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] font-medium text-sky-700 dark:text-sky-300"
                      >
                        已自定义
                      </span>
                      <span
                        v-else
                        class="rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-medium text-emerald-700 dark:text-emerald-300"
                      >
                        默认推荐
                      </span>
                    </div>
                    <p class="mt-0.5 text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
                      需要调整主/子号分流、播放权重、限流或独立出口代理时再展开。
                    </p>
                  </div>
                </div>
              </button>

              <div v-if="advancedOptionsOpen" class="space-y-4 border-t border-[hsl(var(--border)/0.7)] px-4 py-4">
                <div class="grid gap-4 sm:grid-cols-3">
                  <div class="space-y-1.5">
                    <label class="text-xs font-medium text-[hsl(var(--foreground))]">转存与主备顺序（越小越先，10 &gt; 100）</label>
                    <Input
                      v-model="state.priority"
                      type="number"
                      min="1"
                      max="999"
                      placeholder="100"
                      class="h-9 text-sm"
                    />
                    <p class="text-[11px] leading-relaxed text-[hsl(var(--muted-foreground))]">
                      管追剧选号与固定主备顺序，默认账号恒排最前。
                    </p>
                  </div>

                  <div class="space-y-1.5">
                    <label class="text-xs font-medium text-[hsl(var(--foreground))]">302 播放分流权重（越大越多，填 0 = 不主动播）</label>
                    <Input
                      v-model="state.dl2_weight"
                      type="number"
                      min="0"
                      max="100"
                      placeholder="100"
                      :disabled="isMasterStorageOnly"
                      class="h-9 text-sm"
                    />
                    <p
                      class="text-[11px] leading-relaxed"
                      :class="isMasterStorageOnly ? 'text-amber-600 dark:text-amber-300 font-medium' : 'text-[hsl(var(--muted-foreground))]'"
                    >
                      {{
                        isMasterStorageOnly
                          ? '已硬锁主号零播放，无需调权重'
                          : '管加权/智能分流占比；填 0 仅在其余号故障时兜底。'
                      }}
                    </p>
                  </div>

                  <div class="space-y-1.5">
                    <label class="text-xs font-medium text-[hsl(var(--foreground))]">容量预警阈值 (%)</label>
                    <Input
                      v-model="state.capacity_warning_threshold"
                      type="number"
                      min="1"
                      max="100"
                      placeholder="85"
                      class="h-9 text-sm"
                    />
                  </div>
                </div>

                <!-- 怎么填？两项区别与 3 个典型配法案例（默认折叠，按需展开，不占常规视图空间） -->
                <div class="rounded-lg border border-amber-500/30 bg-amber-500/5 text-xs overflow-hidden">
                  <button
                    type="button"
                    data-testid="weight-guide-toggle"
                    class="flex w-full items-center justify-between gap-2 px-3 py-2 text-left font-medium text-[hsl(var(--foreground))] hover:bg-amber-500/10 transition-colors cursor-pointer"
                    @click="weightGuideOpen = !weightGuideOpen"
                  >
                    <span class="flex items-center gap-1.5">
                      <ChevronDown v-if="weightGuideOpen" class="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" />
                      <ChevronRight v-else class="h-3.5 w-3.5 text-amber-600 dark:text-amber-400" />
                      怎么填？两项区别与 3 个典型配法案例
                    </span>
                    <span class="text-[11px] font-normal text-[hsl(var(--muted-foreground))]">
                      {{ weightGuideOpen ? '收起示例' : '展开示例' }}
                    </span>
                  </button>
                  <div
                    v-if="weightGuideOpen"
                    class="border-t border-amber-500/20 px-3.5 py-2.5 leading-relaxed text-[hsl(var(--muted-foreground))] space-y-2"
                  >
                    <p>
                      <b class="text-[hsl(var(--foreground))]">一句话速记：</b>左框「越小越优先」管存片/排队顺序；右框「越大越吃流量」管播放分流占比，两者方向相反！
                    </p>
                    <ul class="space-y-1.5 list-disc pl-4">
                      <li>
                        <b class="text-[hsl(var(--foreground))]">案例 1 · 主号只存片、子号扛播放（123 / 115 防风控推荐）</b>：主号选「主库号 + 仅存片、禁播主号」（或右框填 <code>0</code>）、左框填 <code>10</code>（优先存片）；两个子号选「播放子号」、右框都填 <code>100</code>（五五分流播放，主号 0 播放流量）。
                      </li>
                      <li>
                        <b class="text-[hsl(var(--foreground))]">案例 2 · 两个独立盘按比例分担播放（大号流量多、小号流量少）</b>：主力号左框填 <code>10</code>（优先转存）、右框填 <code>100</code>；辅助号左框填 <code>50</code>、右框填 <code>50</code> → 播放时按 <code>2:1</code> 自动分流。
                      </li>
                      <li>
                        <b class="text-[hsl(var(--foreground))]">案例 3 · 单盘用户或平时不折腾</b>：两框保持默认 <code>100 / 100</code> 即可，无需改动；多盘若想让某账号<b>平时完全不播、仅在主盘限速/故障时顶上</b>，把该账号右框填 <code>0</code> 即可。
                      </li>
                    </ul>
                  </div>
                </div>

                <div
                  v-if="!isFirstAccountCreate"
                  class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.45)] p-3 space-y-3"
                >
                  <div class="flex flex-wrap items-center justify-between gap-2">
                    <div class="text-xs font-medium text-[hsl(var(--foreground))]">
                      账号角色定位（主力存片 / 播放子号 / 纯秒传灾备盘）
                    </div>
                    <span class="rounded-full bg-[hsl(var(--primary)/0.12)] px-2 py-0.5 text-[10px] font-medium text-[hsl(var(--primary))]">
                      子号与灾备盘均不建 STRM、禁被追剧选中
                    </span>
                  </div>
                  <div class="grid gap-2 sm:grid-cols-2">
                    <button
                      v-for="roleOpt in accountRoleOptions"
                      :key="roleOpt.value"
                      type="button"
                      :data-testid="`role-opt-${roleOpt.value}`"
                      class="rounded-lg border px-2.5 py-2 text-left transition-colors cursor-pointer"
                      :class="
                        state.account_role === roleOpt.value
                          ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)]'
                          : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.4)]'
                      "
                      @click="selectAccountRole(roleOpt.value as DriveAccountRole)"
                    >
                      <div class="text-xs font-semibold text-[hsl(var(--foreground))]">{{ roleOpt.label }}</div>
                      <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ roleOpt.desc }}</div>
                    </button>
                  </div>

                  <div
                    v-if="
                      isEditing &&
                      (state.account_role === 'sub_player' || state.account_role === 'cas_backup') &&
                      String(props.editAccount?.account_role || 'standalone') !== state.account_role
                    "
                    class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-500/40 bg-amber-500/10 px-3 py-2 text-[11px] leading-relaxed text-amber-800 dark:text-amber-200"
                  >
                    <span v-if="state.account_role === 'cas_backup'">
                      将既有账号切换为「纯秒传灾备盘」后，系统已自动清空业务目录与自定义扫盘路径，并退出追剧选号与 STRM 生成。保存后建议执行一次<strong>孤儿 STRM 对账清理</strong>，避免旧 STRM 残留。
                    </span>
                    <span v-else>将既有账号切换为「播放子号」后，该号将退出 STRM 生成与默认转存池。保存后建议执行一次<strong>孤儿 STRM 对账清理</strong>，避免旧 STRM 残留。</span>
                    <button
                      type="button"
                      class="shrink-0 rounded-md border border-amber-500/50 bg-amber-500/15 px-2 py-0.5 text-[11px] font-medium hover:bg-amber-500/25 cursor-pointer"
                      @click="goStrmOrphanReconcile"
                    >
                      前往孤儿 STRM 对账清理 →
                    </button>
                  </div>

                  <div v-if="state.account_role === 'master'" class="space-y-1.5">
                    <label class="text-xs font-medium text-[hsl(var(--foreground))]">主号播放保护策略</label>
                    <div class="grid gap-2 sm:grid-cols-3">
                      <button
                        v-for="polOpt in [
                          { value: 'master_fallback_only', label: '子号优先、主号兜底', desc: '默认推荐：子号全挂时才回退主号' },
                          { value: 'master_storage_only', label: '仅存片、禁播主号', desc: '严格零播放流量，子号全挂返 503' },
                          { value: 'master_active', label: '主子并行分流', desc: '主号按权重参与分流池' },
                        ]"
                        :key="polOpt.value"
                        type="button"
                        class="rounded-lg border px-2.5 py-2 text-left transition-colors cursor-pointer"
                        :class="
                          state.master_playback_policy === polOpt.value
                            ? 'border-[hsl(var(--primary))] bg-[hsl(var(--primary)/0.1)]'
                            : 'border-[hsl(var(--border))] bg-[hsl(var(--card))] hover:bg-[hsl(var(--muted)/0.4)]'
                        "
                        @click="state.master_playback_policy = polOpt.value as MasterPlaybackPolicy"
                      >
                        <div class="text-[11px] font-semibold text-[hsl(var(--foreground))]">{{ polOpt.label }}</div>
                        <div class="mt-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">{{ polOpt.desc }}</div>
                      </button>
                    </div>
                  </div>

                  <div v-if="state.account_role === 'sub_player'" class="grid gap-3 sm:grid-cols-2">
                    <div class="space-y-1">
                      <label class="text-xs text-[hsl(var(--muted-foreground))]">绑定同网盘主库号</label>
                      <select
                        v-model="state.master_account_id"
                        class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                      >
                        <option value="">请选择同网盘主库号 (Master)...</option>
                        <option
                          v-for="cand in (props.accounts || []).filter(
                            (a) =>
                              String(a.drive_type || '').toLowerCase() === String(state.drive_type || '').toLowerCase() &&
                              String(a.account_role || 'standalone') === 'master' &&
                              a.id !== props.editAccount?.id,
                          )"
                          :key="cand.id"
                          :value="String(cand.id)"
                        >
                          {{ cand.name }} (#{{ cand.id }})
                        </option>
                      </select>
                    </div>
                    <div class="space-y-1">
                      <label class="text-xs text-[hsl(var(--muted-foreground))]">副本物化策略</label>
                      <select
                        v-model="state.offload_mode"
                        class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                      >
                        <option value="auto">自动按盘最优（推荐）</option>
                        <option value="post_ingest_mirror">入库后低频分批镜像（115 推荐）</option>
                        <option value="jit">播放时按需单文件 JIT 物化</option>
                        <option value="mirror_only">仅复用已有副本（阿里云盘推荐）</option>
                      </select>
                    </div>
                    <div class="space-y-1">
                      <label class="text-xs text-[hsl(var(--muted-foreground))]">副本隔离目录（不可为 /）</label>
                      <Input
                        v-model="state.replica_cache_dir"
                        placeholder="/_cloudautostrm_play_cache"
                        class="h-8 font-mono text-xs"
                      />
                    </div>
                    <div class="space-y-1">
                      <label class="text-xs text-[hsl(var(--muted-foreground))]">副本空间上限 (GB，0=不限，超限安全 LRU 自净)</label>
                      <Input
                        v-model="state.replica_quota_gb"
                        type="number"
                        min="0"
                        max="1000000"
                        placeholder="200（0=不限）"
                        class="h-8 text-xs"
                      />
                    </div>
                  </div>

                  <div
                    v-if="String(state.drive_type || '').toLowerCase() === 'cloud189'"
                    class="grid gap-2 border-t border-[hsl(var(--border)/0.6)] pt-2.5 sm:grid-cols-2"
                  >
                    <div class="space-y-1">
                      <label class="text-xs text-[hsl(var(--muted-foreground))]">天翼 189 存储空间隔离</label>
                      <select
                        v-model="state.storage_space"
                        class="h-8 w-full rounded-md border border-[hsl(var(--input))] bg-[hsl(var(--background))] px-2 text-xs text-[hsl(var(--foreground))]"
                      >
                        <option value="personal">个人云空间（默认）</option>
                        <option value="family">家庭云零拷贝空间（需同 family_id）</option>
                      </select>
                    </div>
                    <p class="self-end text-[11px] leading-snug text-[hsl(var(--muted-foreground))]">
                      显式切换为「家庭云」后，主号与同家庭组子号共享文件 ID 零拷贝直通，严格隔离个人云根目录。
                    </p>
                  </div>
                </div>

                <div class="flex flex-wrap gap-4">
                  <label class="flex items-center gap-2 text-sm text-[hsl(var(--foreground))] cursor-pointer">
                    <input
                      type="checkbox"
                      v-model="state.enabled"
                      class="h-4 w-4 rounded border-[hsl(var(--input))] accent-[hsl(var(--primary))]"
                    />
                    启用账号
                  </label>
                  <label class="flex items-center gap-2 text-sm text-[hsl(var(--foreground))] cursor-pointer">
                    <input
                      type="checkbox"
                      v-model="state.is_default"
                      class="h-4 w-4 rounded border-[hsl(var(--input))] accent-[hsl(var(--primary))]"
                    />
                    设为同网盘默认
                  </label>
                </div>

                <!-- 极客调优二级折叠（限流 · 独立出口代理 · 大库扫盘速率，默认折叠，常规用户零干扰） -->
                <div class="rounded-lg border border-[hsl(var(--border)/0.7)] bg-[hsl(var(--background)/0.45)] overflow-hidden">
                  <button
                    type="button"
                    data-testid="geek-tuning-toggle"
                    class="flex w-full items-center justify-between gap-2 px-3 py-2.5 text-left transition-colors hover:bg-[hsl(var(--muted)/0.3)] cursor-pointer"
                    @click="geekTuningOpen = !geekTuningOpen"
                  >
                    <div class="flex min-w-0 items-center gap-1.5">
                      <ChevronDown v-if="geekTuningOpen" class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
                      <ChevronRight v-else class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
                      <span class="text-xs font-medium text-[hsl(var(--foreground))]">
                        极客调优（QPS 限流 · 独立出口代理 · 扫盘速率与并发）
                      </span>
                    </div>
                    <span
                      class="shrink-0 rounded-full px-2 py-0.5 text-[10px] font-medium"
                      :class="
                        hasCustomGeekTuning
                          ? 'bg-sky-500/15 text-sky-700 dark:text-sky-300'
                          : 'bg-[hsl(var(--muted))] text-[hsl(var(--muted-foreground))]'
                      "
                    >
                      {{ hasCustomGeekTuning ? '已自定义' : '默认自动' }}
                    </span>
                  </button>

                  <div v-if="geekTuningOpen" class="space-y-3 border-t border-[hsl(var(--border)/0.6)] p-3">
                    <div class="space-y-2.5">
                      <div class="flex flex-wrap items-center justify-between gap-2">
                        <div class="text-xs font-medium text-[hsl(var(--foreground))]">
                          302 并发池、配额与独立出口代理
                        </div>
                        <span class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
                          留空均按默认放行 / 直连
                        </span>
                      </div>
                      <div class="grid gap-3 sm:grid-cols-3">
                        <div class="space-y-1">
                          <label class="text-xs text-[hsl(var(--muted-foreground))]">账号分组标签</label>
                          <Input
                            v-model="state.account_group"
                            placeholder="如：115主力池 / 123电影库"
                            maxlength="48"
                            class="h-8 text-xs"
                          />
                        </div>
                        <div class="space-y-1">
                          <label class="text-xs text-[hsl(var(--muted-foreground))]">播放 QPS 软上限（0/空=不限）</label>
                          <Input
                            v-model="state.dl2_max_qps"
                            type="number"
                            step="0.5"
                            min="0"
                            max="50"
                            placeholder="如：3（超限优先分流备号）"
                            class="h-8 text-xs"
                          />
                        </div>
                        <div class="space-y-1">
                          <label class="text-xs text-[hsl(var(--muted-foreground))]">每日 302 取链上限（0/空=不限）</label>
                          <Input
                            v-model="state.dl2_daily_redirect_limit"
                            type="number"
                            step="10"
                            min="0"
                            max="1000000"
                            placeholder="如：200（123防超流量）"
                            class="h-8 text-xs"
                          />
                        </div>
                      </div>
                      <div class="space-y-1">
                        <div class="flex items-center justify-between gap-2">
                          <label class="text-xs text-[hsl(var(--muted-foreground))]">
                            单账号独立出口代理（多号分 IP 防连坐，留空直连）
                          </label>
                          <button
                            v-if="state.existing_proxy_masked && !state.clear_proxy"
                            type="button"
                            class="text-[11px] text-rose-500 hover:underline cursor-pointer"
                            @click="state.clear_proxy = true; state.proxy_url = ''"
                          >
                            清除已绑代理
                          </button>
                        </div>
                        <Input
                          v-model="state.proxy_url"
                          :disabled="state.clear_proxy"
                          placeholder="socks5h://user:pass@ip:port 或 http://ip:port（留空保留原值/直连）"
                          class="h-8 font-mono text-xs"
                        />
                        <p v-if="state.clear_proxy" class="text-[11px] text-amber-600 dark:text-amber-300">
                          保存后将清除该账号独立代理并恢复直连（
                          <button type="button" class="underline cursor-pointer" @click="state.clear_proxy = false">撤销</button>
                          ）
                        </p>
                        <p v-else-if="state.existing_proxy_masked" class="text-[11px] text-emerald-600 dark:text-emerald-400">
                          当前已绑定代理：<span class="font-mono">{{ state.existing_proxy_masked }}</span>（留空不改）
                        </p>
                      </div>
                    </div>

                    <div class="space-y-2.5 border-t border-[hsl(var(--border)/0.6)] pt-3">
                      <div class="flex flex-wrap items-center justify-between gap-2">
                        <div class="text-xs font-medium text-[hsl(var(--foreground))]">
                          大库扫盘速率与并发（按网盘独立适配）
                        </div>
                        <button
                          v-if="String(state.scan_rps ?? '').trim() || String(state.scan_concurrency ?? '').trim()"
                          type="button"
                          class="text-[11px] text-amber-600 dark:text-amber-300 hover:underline cursor-pointer"
                          @click="state.scan_rps = ''; state.scan_concurrency = ''"
                        >
                          恢复本盘推荐
                        </button>
                      </div>
                      <p v-if="activeDriveScanProfile" class="text-[11px] text-[hsl(var(--muted-foreground))]">
                        {{ activeDriveScanProfile.display_name }}默认推荐：<b>{{ activeDriveScanProfile.default_rps }} req/s</b> ·
                        <b>{{ activeDriveScanProfile.default_concurrency }} 并发</b>（{{ activeDriveScanProfile.strategy_note }}）
                      </p>
                      <div class="grid gap-3 sm:grid-cols-2">
                        <div class="space-y-1">
                          <label class="text-xs text-[hsl(var(--muted-foreground))]">
                            扫盘速率 req/s（留空用本盘推荐{{ activeDriveScanProfile ? ` ${activeDriveScanProfile.default_rps}` : '' }}）
                          </label>
                          <Input
                            v-model="state.scan_rps"
                            type="number"
                            step="0.1"
                            :min="activeDriveScanProfile?.min_rps ?? 0.1"
                            :max="activeDriveScanProfile?.max_rps ?? 6"
                            :placeholder="activeDriveScanProfile ? `推荐 ${activeDriveScanProfile.default_rps}（${activeDriveScanProfile.min_rps}–${activeDriveScanProfile.max_rps}）` : '留空自动'"
                            class="h-8 text-xs"
                          />
                        </div>
                        <div class="space-y-1">
                          <label class="text-xs text-[hsl(var(--muted-foreground))]">
                            单账号扫盘并发数（留空用本盘推荐{{ activeDriveScanProfile ? ` ${activeDriveScanProfile.default_concurrency}` : '' }}）
                          </label>
                          <Input
                            v-model="state.scan_concurrency"
                            type="number"
                            step="1"
                            min="1"
                            :max="activeDriveScanProfile?.max_concurrency ?? 4"
                            :placeholder="activeDriveScanProfile ? `推荐 ${activeDriveScanProfile.default_concurrency}（1–${activeDriveScanProfile.max_concurrency}）` : '留空自动'"
                            class="h-8 text-xs"
                          />
                        </div>
                      </div>
                    </div>
                  </div>
                </div>
              </div>
            </div>
            </div>

          </div>

          <!-- Footer -->
          <div class="flex items-center justify-end gap-3 border-t border-[hsl(var(--border))] px-5 py-4">
            <Button variant="outline" size="sm" @click="handleClose">取消</Button>
            <Button
              v-if="isEditing || state.step === 'config'"
              size="sm"
              :disabled="submitting || !state.name.trim() || !state.drive_type"
              @click="handleSubmit"
            >
              {{ submitting ? '保存中...' : '保存' }}
            </Button>
          </div>
  </BaseModal>

  <!-- v2.41.3: 账号默认目录可视化点选弹窗（严格限定在当前账号内） -->
  <BaseModal
    :open="dirPicker.open"
    hide-header
    width="max-w-lg"
    z-class="z-[90]"
    content-class="max-h-[82dvh]"
    @close="closeDirPicker"
  >
        <div class="flex items-center justify-between border-b border-[hsl(var(--border))] px-4 py-3">
          <div class="flex items-center gap-2 min-w-0">
            <FolderOpen class="h-4 w-4 shrink-0 text-[hsl(var(--primary))]" />
            <h4 class="truncate text-sm font-semibold text-[hsl(var(--foreground))]">
              选择{{ dirPicker.targetField === 'default_transfer_dir' ? '默认转存目录' : '默认媒体库根目录' }}
            </h4>
            <span v-if="dirPicker.mode === 'preview' || dirPicker.sourceKey" class="rounded-full bg-[hsl(var(--muted))] px-2 py-0.5 text-[10px] text-[hsl(var(--muted-foreground))]">
              {{ dirPicker.mode === 'preview' ? '实时预览' : (dirPicker.fromCache ? '缓存 0 风控' : '实时') }}
            </span>
          </div>
          <div class="flex items-center gap-1">
            <Button
              v-if="dirPicker.mode === 'preview' || dirPicker.sourceKey"
              type="button"
              size="sm"
              variant="outline"
              data-testid="dir-picker-mkdir-toggle"
              class="h-7 px-2 text-xs"
              :disabled="dirPicker.loading || dirPicker.mkdirSubmitting"
              title="在当前目录下新建文件夹"
              @click="dirPicker.mkdirOpen = !dirPicker.mkdirOpen; if (dirPicker.mkdirOpen && !dirPicker.mkdirName) dirPicker.mkdirName = dirPicker.targetField === 'default_transfer_dir' ? '转存目录' : '媒体库'"
            >
              <FolderPlus class="mr-1 h-3.5 w-3.5" />
              新建文件夹
            </Button>
            <Button
              v-if="dirPicker.mode === 'preview' || dirPicker.sourceKey"
              type="button"
              size="sm"
              variant="ghost"
              class="h-7 px-2 text-xs"
              :disabled="dirPicker.loading"
              @click="loadDirPickerPath(dirPicker.currentPath, true)"
            >
              <RefreshCw class="h-3.5 w-3.5" :class="{ 'animate-spin': dirPicker.loading }" />
            </Button>
            <Button type="button" size="sm" variant="ghost" class="h-7 w-7 p-0" @click="closeDirPicker">
              <X class="h-4 w-4" />
            </Button>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-1 border-b border-[hsl(var(--border))] bg-[hsl(var(--muted)/.25)] px-4 py-2 text-xs">
          <template v-for="(bc, idx) in dirPickerBreadcrumbs" :key="bc.path">
            <ChevronRight v-if="idx > 0" class="h-3 w-3 text-[hsl(var(--muted-foreground))]" />
            <button
              type="button"
              class="rounded px-1.5 py-0.5 hover:bg-[hsl(var(--accent))] cursor-pointer"
              :class="idx === dirPickerBreadcrumbs.length - 1 ? 'font-semibold text-[hsl(var(--foreground))]' : 'text-[hsl(var(--muted-foreground))]'"
              @click="loadDirPickerPath(bc.path, false)"
            >
              {{ bc.name }}
            </button>
          </template>
        </div>

        <div
          v-if="dirPicker.mkdirOpen"
          data-testid="dir-picker-mkdir-bar"
          class="flex flex-wrap items-center gap-2 border-b border-[hsl(var(--border))] bg-[hsl(var(--primary)/0.06)] px-4 py-2.5"
        >
          <Input
            v-model="dirPicker.mkdirName"
            placeholder="输入文件夹名，如：转存目录 或 媒体库"
            class="h-8 flex-1 min-w-[160px] text-xs font-mono"
            :disabled="dirPicker.mkdirSubmitting"
            @keyup.enter="submitDirPickerMkdir"
          />
          <Button
            type="button"
            size="sm"
            class="h-8 px-2.5 text-xs"
            :disabled="dirPicker.mkdirSubmitting || !dirPicker.mkdirName.trim()"
            @click="submitDirPickerMkdir"
          >
            {{ dirPicker.mkdirSubmitting ? '创建中...' : (dirPicker.mode === 'saved' ? '创建' : '填入路径') }}
          </Button>
          <Button
            type="button"
            size="sm"
            variant="ghost"
            class="h-8 px-2 text-xs"
            :disabled="dirPicker.mkdirSubmitting"
            @click="dirPicker.mkdirOpen = false; dirPicker.mkdirName = ''"
          >
            取消
          </Button>
        </div>

        <div class="flex-1 overflow-y-auto px-4 py-3 space-y-1.5">
          <div v-if="dirPicker.fatalError" class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-rose-500/35 bg-rose-500/10 px-3 py-2 text-xs text-rose-700 dark:text-rose-300">
            <span>{{ dirPicker.fatalError }}</span>
            <button
              v-if="/登录|过期|失效|存储源|启用|Cookie|校验|凭据|代理/i.test(dirPicker.fatalError)"
              type="button"
              class="shrink-0 rounded-md border border-rose-500/40 bg-rose-500/15 px-2 py-0.5 text-[11px] font-semibold hover:bg-rose-500/25 cursor-pointer"
              @click="closeDirPicker"
            >
              返回重新扫码/填凭据
            </button>
          </div>
          <div v-else-if="dirPicker.fallbackNotice" class="rounded-lg border border-amber-500/35 bg-amber-500/10 px-3 py-2 text-xs text-amber-700 dark:text-amber-300">
            {{ dirPicker.fallbackNotice }}
          </div>
          <div v-if="dirPicker.loading" class="flex items-center justify-center py-8 text-xs text-[hsl(var(--muted-foreground))]">
            <Loader2 class="mr-2 h-4 w-4 animate-spin" />
            读取目录中…
          </div>
          <div v-else-if="!dirPicker.fatalError && !dirPicker.items.length" class="py-8 text-center text-xs text-[hsl(var(--muted-foreground))]">
            当前目录下暂无子文件夹，可直接点下方「使用当前目录」
          </div>
          <div
            v-for="item in dirPicker.items"
            :key="item.path"
            class="flex items-center justify-between gap-2 rounded-lg border border-transparent px-3 py-2 text-xs hover:border-[hsl(var(--border))] hover:bg-[hsl(var(--muted)/.45)]"
          >
            <button
              type="button"
              class="flex min-w-0 flex-1 items-center gap-2 text-left cursor-pointer"
              @click="loadDirPickerPath(item.path, false)"
            >
              <Folder class="h-4 w-4 shrink-0 text-amber-500" />
              <span class="truncate font-medium text-[hsl(var(--foreground))]">{{ item.name }}</span>
              <ChevronRight class="h-3.5 w-3.5 shrink-0 text-[hsl(var(--muted-foreground))]" />
            </button>
            <button
              type="button"
              class="shrink-0 rounded-md border border-[hsl(var(--border))] bg-[hsl(var(--background))] px-2 py-0.5 text-[11px] font-medium text-[hsl(var(--foreground))] hover:bg-[hsl(var(--primary))] hover:text-[hsl(var(--primary-foreground))] cursor-pointer"
              @click="confirmDirPicker(item.path)"
            >
              选用
            </button>
          </div>
          <div v-if="dirPicker.truncated" class="pt-1 text-center text-[11px] text-[hsl(var(--muted-foreground))]">
            当前目录子项较多，仅展示前 500 项；可点击子目录逐层进入或手动微调路径
          </div>
        </div>

        <div class="flex items-center justify-between gap-2 border-t border-[hsl(var(--border))] px-4 py-3">
          <span class="truncate font-mono text-xs text-[hsl(var(--muted-foreground))]">{{ dirPicker.currentPath }}</span>
          <div class="flex items-center gap-2 shrink-0">
            <Button type="button" size="sm" variant="outline" @click="closeDirPicker">取消</Button>
            <Button
              type="button"
              size="sm"
              :disabled="dirPicker.loading || Boolean(dirPicker.fatalError) || (dirPicker.mode === 'saved' && !dirPicker.sourceKey)"
              @click="confirmDirPicker(dirPicker.currentPath)"
            >
              使用当前目录
            </Button>
          </div>
        </div>
  </BaseModal>

  <!-- Batch UX-5: 表单脏态防误关确认框（居中毛玻璃弹窗） -->
  <BaseModal
    :open="dirtyConfirmOpen"
    title="放弃未保存的改动？"
    size="sm"
    z-class="z-[95]"
    @close="dirtyConfirmOpen = false"
  >
    <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
      当前网盘账号配置有未保存的修改，直接关闭将丢失本次填写内容。
    </p>
    <template #footer>
      <Button type="button" size="sm" variant="outline" @click="dirtyConfirmOpen = false">继续编辑</Button>
      <Button type="button" size="sm" variant="destructive" @click="forceClose">放弃并关闭</Button>
    </template>
  </BaseModal>

  <!-- 纯秒传灾备盘切回主力盘时未填业务目录提醒 -->
  <BaseModal
    :open="missingDirsConfirmOpen"
    title="尚未填写默认业务目录"
    size="sm"
    z-class="z-[95]"
    @close="missingDirsConfirmOpen = false"
  >
    <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
      你已将该账号从「纯秒传灾备盘」切换为常规存片盘，但「默认转存目录」与「默认媒体库根目录」均为空。留空保存后仍可用于追剧或 302，但暂不会参与 STRM 扫盘与生成。
    </p>
    <template #footer>
      <Button type="button" size="sm" variant="outline" @click="focusBusinessDirsFromReminder">去填写目录</Button>
      <Button type="button" size="sm" @click="handleSubmit(true)">暂不填写，仍然保存</Button>
    </template>
  </BaseModal>

  <!-- 默认转存目录与默认媒体库根目录嵌套/相同防呆确认 -->
  <BaseModal
    :open="overlapDirsConfirmOpen"
    title="建议分开设置转存目录与媒体库"
    size="sm"
    z-class="z-[95]"
    @close="overlapDirsConfirmOpen = false"
  >
    <p class="text-xs leading-relaxed text-[hsl(var(--muted-foreground))]">
      {{ businessDirOverlapIssue?.detail || '默认转存目录与默认媒体库根目录存在重叠或嵌套，容易导致重复扫盘或整理冲突。' }}
    </p>
    <template #footer>
      <Button type="button" size="sm" variant="outline" @click="focusBusinessDirsFromReminder">返回修改</Button>
      <Button type="button" size="sm" variant="outline" @click="applyRecommendedFlatBusinessDirs">一键改为同级目录</Button>
      <Button type="button" size="sm" @click="handleSubmit(true)">仍然保存</Button>
    </template>
  </BaseModal>
</template>

<style scoped>
.dialog-pop-enter-active,
.dialog-pop-leave-active {
  transition: opacity 0.18s ease;
}
.dialog-pop-enter-active > div:last-child,
.dialog-pop-leave-active > div:last-child {
  transition: transform 0.2s cubic-bezier(0.16, 1, 0.3, 1), opacity 0.18s ease;
}
.dialog-pop-enter-from,
.dialog-pop-leave-to {
  opacity: 0;
}
.dialog-pop-enter-from > div:last-child,
.dialog-pop-leave-to > div:last-child {
  transform: translateY(10px) scale(0.97);
  opacity: 0;
}
</style>
