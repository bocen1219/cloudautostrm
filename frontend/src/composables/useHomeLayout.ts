import { computed, reactive, watch } from 'vue'
import { useUiPreferences } from '@/composables/useUiPreferences'
import { useAuthStore } from '@/stores/auth'

export type HomeWidgetId = 'hero' | 'hot' | 'calendar' | 'activity' | 'storage'
export type HomeWidgetSize = 'S' | 'M' | 'L'
export type HomeCanvasWidth = 'compact' | 'wide' | 'ultra'

export interface HomeLayoutState {
  order: HomeWidgetId[]
  visible: Record<HomeWidgetId, boolean>
  sizes: Record<HomeWidgetId, HomeWidgetSize>
  splitRatio: number
  canvasWidth: HomeCanvasWidth
}

export const HOME_WIDGET_META: Record<
  HomeWidgetId,
  { name: string; desc: string; sizeLabels: Record<HomeWidgetSize, string> }
> = {
  hero: {
    name: '影院主视觉 Hero',
    desc: 'Spotlight 搜索 + 5 项 KPI 丝带 + 三卡舞台',
    sizeLabels: { S: '精简 S', M: '标准 M', L: '舒展 L' },
  },
  hot: {
    name: '正在热播海报墙',
    desc: '热门剧集 / 电影 / 动画一键追剧',
    sizeLabels: { S: '8列紧凑', M: '7列标准', L: '5列大海报' },
  },
  calendar: {
    name: '追剧日历',
    desc: '7 列横排周历与月视图排期',
    sizeLabels: { S: '紧凑 1条', M: '标准 2条', L: '舒展展开' },
  },
  activity: {
    name: '近期整理与入库',
    desc: '追剧转存与监控整理合并流（失败/待确认自动置顶，点击直达重整）',
    sizeLabels: { S: '3条', M: '5条', L: '8条' },
  },
  storage: {
    name: '存储空间分布',
    desc: '多网盘分色总条与单盘容量明细',
    sizeLabels: { S: '极简条', M: '2×2网格', L: '明细列表' },
  },
}

const STORAGE_KEY = 'cloudautostrm_home_layout_v1'
const ALL_WIDGETS: HomeWidgetId[] = ['hero', 'hot', 'calendar', 'activity', 'storage']

function createDefaultLayout(): HomeLayoutState {
  return {
    order: ['hero', 'hot', 'calendar', 'activity', 'storage'],
    visible: { hero: true, hot: true, calendar: true, activity: true, storage: true },
    sizes: { hero: 'M', hot: 'M', calendar: 'M', activity: 'M', storage: 'M' },
    splitRatio: 53,
    canvasWidth: 'wide',
  }
}

export function sanitizeHomeLayout(parsed: unknown): HomeLayoutState {
  const def = createDefaultLayout()
  if (!parsed || typeof parsed !== 'object') return def
  const rec = parsed as Record<string, any>

  const order: HomeWidgetId[] = []
  if (Array.isArray(rec.order)) {
    for (const id of rec.order) {
      if (ALL_WIDGETS.includes(id) && !order.includes(id)) order.push(id)
    }
  }
  for (const id of ALL_WIDGETS) {
    if (!order.includes(id)) order.push(id)
  }

  const visible = { ...def.visible }
  if (rec.visible && typeof rec.visible === 'object') {
    for (const id of ALL_WIDGETS) {
      if (typeof rec.visible[id] === 'boolean') visible[id] = rec.visible[id]
    }
  }

  const sizes = { ...def.sizes }
  if (rec.sizes && typeof rec.sizes === 'object') {
    for (const id of ALL_WIDGETS) {
      const s = rec.sizes[id]
      if (s === 'S' || s === 'M' || s === 'L') sizes[id] = s
    }
  }

  const ratio = Number(rec.splitRatio)
  const splitRatio = Number.isFinite(ratio) ? Math.max(30, Math.min(70, Math.round(ratio))) : def.splitRatio
  const cw = rec.canvasWidth
  const canvasWidth: HomeCanvasWidth = cw === 'compact' || cw === 'wide' || cw === 'ultra' ? cw : 'wide'

  return { order, visible, sizes, splitRatio, canvasWidth }
}

function loadSavedLayout(): HomeLayoutState {
  const def = createDefaultLayout()
  if (typeof window === 'undefined') return def
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY)
    if (!raw) return def
    return sanitizeHomeLayout(JSON.parse(raw))
  } catch {
    return def
  }
}

function writeLayoutLocalStorage(val: HomeLayoutState): void {
  if (typeof window === 'undefined') return
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(val))
  } catch {
    // ignore storage quota errors
  }
}

const layoutState = reactive<HomeLayoutState>(loadSavedLayout())
const editMode = reactive({ active: false })

let applyingRemote = false
let lastSyncedJson = JSON.stringify(layoutState)
let patchTimer: ReturnType<typeof setTimeout> | null = null
let pendingPatchPayload: HomeLayoutState | null = null
let remoteSyncWired = false
let lastObservedUserId: number | null | undefined = undefined
let remotePatchFn: ((patch: { home_layout: Record<string, any> }) => Promise<void>) | null = null

function cancelPendingPatch(): void {
  if (patchTimer) {
    clearTimeout(patchTimer)
    patchTimer = null
  }
  pendingPatchPayload = null
}

function flushPendingPatch(): void {
  if (patchTimer) {
    clearTimeout(patchTimer)
    patchTimer = null
  }
  if (!pendingPatchPayload || !remotePatchFn) return
  const payload = pendingPatchPayload
  pendingPatchPayload = null
  void remotePatchFn({ home_layout: payload })
}

function applyLayoutSilently(next: HomeLayoutState, persistLocal: boolean): void {
  cancelPendingPatch()
  applyingRemote = true
  try {
    layoutState.order = [...next.order]
    layoutState.visible = { ...next.visible }
    layoutState.sizes = { ...next.sizes }
    layoutState.splitRatio = next.splitRatio
    layoutState.canvasWidth = next.canvasWidth
    lastSyncedJson = JSON.stringify(layoutState)
    if (persistLocal) {
      writeLayoutLocalStorage(layoutState)
    }
  } finally {
    applyingRemote = false
  }
}

function scheduleRemotePatch(serialized: string): void {
  if (!remotePatchFn) return
  pendingPatchPayload = JSON.parse(serialized) as HomeLayoutState
  if (patchTimer) clearTimeout(patchTimer)
  patchTimer = setTimeout(() => {
    flushPendingPatch()
  }, 300)
}

watch(
  layoutState,
  (val) => {
    const serialized = JSON.stringify(val)
    if (applyingRemote || serialized === lastSyncedJson) {
      return
    }
    lastSyncedJson = serialized
    writeLayoutLocalStorage(val)
    scheduleRemotePatch(serialized)
  },
  { deep: true },
)

watch(
  () => editMode.active,
  (active, prev) => {
    if (prev && !active) {
      flushPendingPatch()
    }
  },
)

function ensureRemoteSyncWired(): void {
  if (remoteSyncWired) return
  remoteSyncWired = true
  const { prefs, syncedFromServer, patchPrefs } = useUiPreferences()
  const auth = useAuthStore()
  remotePatchFn = patchPrefs
  lastObservedUserId = auth.user?.id ?? null

  watch(
    () => auth.user?.id ?? null,
    (uid) => {
      if (uid === lastObservedUserId) return
      lastObservedUserId = uid
      applyLayoutSilently(createDefaultLayout(), false)
    },
  )

  watch(
    () => [syncedFromServer.value, prefs.home_layout] as const,
    ([synced, remote]) => {
      if (!synced || !remote || typeof remote !== 'object') return
      const sanitized = sanitizeHomeLayout(remote)
      const nextJson = JSON.stringify(sanitized)
      if (nextJson === lastSyncedJson) return
      applyLayoutSilently(sanitized, true)
    },
    { immediate: true, deep: true },
  )
}

export function resetHomeLayoutForTests(): void {
  cancelPendingPatch()
  remoteSyncWired = false
  remotePatchFn = null
  lastObservedUserId = undefined
  editMode.active = false
  applyLayoutSilently(createDefaultLayout(), false)
}

export function useHomeLayout() {
  ensureRemoteSyncWired()
  const isOpsPaired = computed(() => {
    const ia = layoutState.order.indexOf('activity')
    const is = layoutState.order.indexOf('storage')
    return Math.abs(ia - is) === 1 && layoutState.visible.activity && layoutState.visible.storage
  })

  const maxWidthClass = computed(() => {
    if (layoutState.canvasWidth === 'compact') return 'max-w-[1360px]'
    if (layoutState.canvasWidth === 'ultra') return 'max-w-[1680px]'
    return 'max-w-[1520px]'
  })

  function toggleVisible(id: HomeWidgetId, next?: boolean) {
    layoutState.visible[id] = typeof next === 'boolean' ? next : !layoutState.visible[id]
  }

  function setSize(id: HomeWidgetId, size: HomeWidgetSize) {
    layoutState.sizes[id] = size
  }

  function setSplitRatio(pct: number) {
    layoutState.splitRatio = Math.max(30, Math.min(70, Math.round(pct)))
  }

  function setCanvasWidth(w: HomeCanvasWidth) {
    layoutState.canvasWidth = w
  }

  function moveItem(id: HomeWidgetId, delta: -1 | 1) {
    const idx = layoutState.order.indexOf(id)
    const next = idx + delta
    if (idx < 0 || next < 0 || next >= layoutState.order.length) return
    const copy = [...layoutState.order]
    const [moved] = copy.splice(idx, 1)
    copy.splice(next, 0, moved)
    layoutState.order = copy
  }

  function reorderToIndex(fromIdx: number, toIdx: number) {
    if (fromIdx === toIdx || fromIdx < 0 || toIdx < 0) return
    if (fromIdx >= layoutState.order.length || toIdx >= layoutState.order.length) return
    const copy = [...layoutState.order]
    const [moved] = copy.splice(fromIdx, 1)
    copy.splice(toIdx, 0, moved)
    layoutState.order = copy
  }

  function resetLayout() {
    const def = createDefaultLayout()
    layoutState.order = def.order
    layoutState.visible = def.visible
    layoutState.sizes = def.sizes
    layoutState.splitRatio = def.splitRatio
    layoutState.canvasWidth = def.canvasWidth
  }

  return {
    layout: layoutState,
    editMode,
    isOpsPaired,
    maxWidthClass,
    toggleVisible,
    setSize,
    setSplitRatio,
    setCanvasWidth,
    moveItem,
    reorderToIndex,
    resetLayout,
  }
}
