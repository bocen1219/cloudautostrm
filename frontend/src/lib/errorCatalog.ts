/**
 * T14 / v3.1.0: 前端错误目录缓存。
 * - 自动合并后端响应的 `code` 与 `/api/errors/catalog` 静态目录提示；
 * - 脱敏排障摘要统一由 `@/lib/troubleshootingSnapshot` 构造（严禁采集用户名、完整 UA、未脱敏 URL 或动态后端 detail）。
 */

export interface ErrorCatalogEntry {
  message: string
  hint: string
  retryable: boolean
  doc?: string | null
}

const LOCAL_FALLBACK_CATALOG: Record<string, ErrorCatalogEntry> = {
  DB_BUSY: {
    message: '系统正在整理或刷新数据库，请稍后重试',
    hint: '后台长任务正在写库，通常数秒后恢复。',
    retryable: true,
    doc: 'ops/db-busy',
  },
  DRIVE_ACCOUNT_INACTIVE: {
    message: '网盘账号不可用或登录态已失效',
    hint: '请前往「设置 → 网盘账号」重新探测或更新 Cookie。',
    retryable: false,
    doc: 'drives/account-inactive',
  },
  TASK_DUPLICATE_SHAREURL: {
    message: '已存在相同分享链接的转存任务',
    hint: '请编辑现有任务，或使用「克隆任务」创建独立副本。',
    retryable: false,
    doc: 'tasks/duplicate-shareurl',
  },
  REGEX_UNSAFE: {
    message: '正则表达式存在高危回溯风险（ReDoS）',
    hint: '请精简嵌套量词并保持正则长度在允许范围内。',
    retryable: false,
    doc: 'security/regex-guard',
  },
  SYNC_NETDISK_OUTSIDE_BASE: {
    message: '目录路径超出了账号同步根目录边界',
    hint: '请仅在账号配置的同步根目录内浏览或调整根目录设置。',
    retryable: false,
  },
  MONITOR_TASK_ALREADY_RUNNING: {
    message: '该监控整理任务正在运行中',
    hint: '请等待当前批次完成后再试。',
    retryable: true,
  },
}

let remoteCatalog: Record<string, ErrorCatalogEntry> = {}
let loadPromise: Promise<void> | null = null

export function ensureErrorCatalogLoaded(): void {
  if (loadPromise || typeof fetch === 'undefined') return
  loadPromise = fetch('/api/errors/catalog', { credentials: 'same-origin' })
    .then((r) => (r.ok ? r.json() : null))
    .then((data) => {
      if (data && typeof data === 'object' && data.items && typeof data.items === 'object') {
        remoteCatalog = data.items as Record<string, ErrorCatalogEntry>
      }
    })
    .catch(() => {
      // 网络异常时静默保留本地兜底目录
    })
}

export function resolveCatalogEntry(code?: string | null): ErrorCatalogEntry | null {
  const key = String(code || '').trim().toUpperCase()
  if (!key) return null
  return remoteCatalog[key] || LOCAL_FALLBACK_CATALOG[key] || null
}
