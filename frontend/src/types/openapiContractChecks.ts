/**
 * TYPE-INV-1：前后端真类型同源编译期守卫（零运行时开销，`vue-tsc -b` 即裁决）。
 *
 * - `openapi.gen.ts` 由 `pnpm run gen:openapi` 从 `frontend/openapi.json` 自动生成，CI 断言零 Git diff；
 * - 本文件把高频易漂移的手写业务类型与 `components['schemas']` / `paths` 锁死：
 *   后端新增/删除/改名字段、改可空性或删路由时，手写类型未同步会直接编译失败；
 * - 后端未声明 `response_model` 的路由（响应为 `Record<string, unknown>`）只能锁死「路由 + 方法存在」，
 *   待后端补齐响应模型后再升格为字段级双向断言（渐进棘轮，禁止回退）；
 * - `v3.2.0` 起新增 API 模块应直接用 `ApiJsonResponse` / `ApiJsonBody` 从 `paths` 派生类型。
 */
import type { components, paths } from './openapi.gen'
import type { UserUiPreferences } from '@/composables/useUiPreferences'
import type { EdgeGatewayNode, EdgeNodeCreatePayload, EdgeNodeUpdatePayload } from './edgeGateway'
import type { Dl2PlaybackProbeIn } from '@/api/dl2Probe'

export type ApiSchemas = components['schemas']

type JsonContent<T> = T extends { content: { 'application/json': infer R } } ? R : never

/** 从 `paths` 派生 200 JSON 响应体类型。 */
export type ApiJsonResponse<P extends keyof paths, M extends keyof paths[P]> = paths[P][M] extends {
  responses: { 200: infer R }
}
  ? JsonContent<R>
  : never

/** 从 `paths` 派生 JSON 请求体类型。 */
export type ApiJsonBody<P extends keyof paths, M extends keyof paths[P]> = paths[P][M] extends {
  requestBody?: infer B
}
  ? JsonContent<NonNullable<B>>
  : never

/** `U` 必须可赋值给 `T`。 */
export type AssertAssignable<T, U extends T> = U extends T ? true : never
/** 两类型双向可赋值。 */
export type AssertMutual<T, U> = [T] extends [U] ? ([U] extends [T] ? true : never) : never
/** 两类型键集合严格相等（防字段新增/删除/改名漂移）。 */
export type AssertSameKeys<T, U> = [Exclude<keyof T, keyof U>, Exclude<keyof U, keyof T>] extends [never, never]
  ? true
  : { missing_in_handwritten: Exclude<keyof U, keyof T>; extra_in_handwritten: Exclude<keyof T, keyof U> }
/** 路由与方法必须真实存在于 OpenAPI。 */
export type AssertRoute<P extends keyof paths, M extends keyof paths[P]> = paths[P][M] extends undefined | never
  ? never
  : true

type Expect<T extends true> = T

// ---------------------------------------------------------------------------
// 1. UserUiPreferences ↔ /api/system-settings/ui-preferences（Pydantic 输出全字段带默认值 → Required）
// ---------------------------------------------------------------------------
type UiPrefsOut = Required<ApiSchemas['UserUiPreferencesOut']>
type UiPrefsChecks = [
  Expect<AssertMutual<UserUiPreferences, UiPrefsOut>>,
  Expect<AssertSameKeys<UserUiPreferences, UiPrefsOut>>,
  Expect<AssertAssignable<ApiSchemas['UserUiPreferencesOut'], ApiJsonResponse<'/api/system-settings/ui-preferences', 'get'>>>,
  Expect<AssertAssignable<ApiSchemas['UserUiPreferencesOut'], ApiJsonResponse<'/api/system-settings/ui-preferences', 'patch'>>>,
  Expect<AssertSameKeys<UserUiPreferences, ApiSchemas['UserUiPreferencesPatchIn']>>,
]

// ---------------------------------------------------------------------------
// 2. EdgeGatewayNode ↔ /api/dl2/edge/nodes（手写类型收窄 scope 枚举 → 键集合严格相等 + 手写可赋值后端）
// ---------------------------------------------------------------------------
type EdgeNodeOut = ApiSchemas['EdgeNodeOut']
type EdgeChecks = [
  Expect<AssertSameKeys<EdgeGatewayNode, EdgeNodeOut>>,
  // heartbeat_meta 后端为开放 dict，手写类型为具名字段接口（无索引签名），单独豁免
  Expect<AssertAssignable<Partial<EdgeNodeOut>, Omit<EdgeGatewayNode, 'heartbeat_meta'>>>,
  Expect<AssertAssignable<ApiSchemas['EdgeNodeListOut'], ApiJsonResponse<'/api/dl2/edge/nodes', 'get'>>>,
  Expect<AssertSameKeys<Pick<ApiSchemas['EdgeNodeListOut'], 'items' | 'total'>, ApiSchemas['EdgeNodeListOut']>>,
  Expect<AssertSameKeys<Required<EdgeNodeCreatePayload>, Required<ApiSchemas['EdgeNodeCreateIn']>>>,
  Expect<AssertAssignable<Partial<ApiSchemas['EdgeNodeCreateIn']>, EdgeNodeCreatePayload>>,
  Expect<AssertSameKeys<Required<EdgeNodeUpdatePayload>, Required<ApiSchemas['EdgeNodeUpdateIn']>>>,
  Expect<AssertAssignable<Partial<ApiSchemas['EdgeNodeUpdateIn']>, EdgeNodeUpdatePayload>>,
]

// ---------------------------------------------------------------------------
// 3. Dl2PlaybackProbeIn ↔ POST /api/dl2/probe（请求体字段级；响应体后端为 dict → 锁路由）
// ---------------------------------------------------------------------------
type ProbeChecks = [
  Expect<AssertSameKeys<Required<Dl2PlaybackProbeIn>, Required<ApiSchemas['Dl2PlaybackProbeIn']>>>,
  // 带默认值的请求体字段在生成类型中为必填，请求侧语义为可选 → Partial
  Expect<AssertAssignable<Partial<ApiJsonBody<'/api/dl2/probe', 'post'>>, Dl2PlaybackProbeIn>>,
  Expect<AssertRoute<'/api/dl2/probe', 'post'>>,
  Expect<AssertRoute<'/api/dl2/probe/sample-strm', 'get'>>,
]

// ---------------------------------------------------------------------------
// 4. 官方内建扩展模块 /api/extensions/builtin-modules（切换请求体字段级；列表响应后端为 dict → 锁路由）
// ---------------------------------------------------------------------------
type BuiltinChecks = [
  Expect<AssertRoute<'/api/extensions/builtin-modules', 'get'>>,
  Expect<AssertMutual<{ enabled: boolean }, ApiJsonBody<'/api/extensions/builtin-modules/{module_key}', 'patch'>>>,
]

// ---------------------------------------------------------------------------
// 5. AI 自动沉淀别名词典 /api/monitor-organize/learned-aliases（请求体字段级；快照响应后端为 dict → 锁路由）
// ---------------------------------------------------------------------------
type LearnedAliasChecks = [
  Expect<AssertRoute<'/api/monitor-organize/learned-aliases', 'get'>>,
  Expect<AssertRoute<'/api/monitor-organize/learned-aliases/{alias_id}/promote', 'post'>>,
  Expect<AssertRoute<'/api/monitor-organize/learned-aliases/{alias_id}', 'delete'>>,
  Expect<AssertMutual<{ auto_learn_enabled: boolean }, ApiJsonBody<'/api/monitor-organize/learned-aliases/settings', 'patch'>>>,
  Expect<AssertMutual<{ alias_key: string }, ApiJsonBody<'/api/monitor-organize/learned-aliases/unblock', 'post'>>>,
  Expect<AssertSameKeys<{ clear_blocked: boolean }, Required<ApiSchemas['LearnedAliasesClearIn']>>>,
]

// ---------------------------------------------------------------------------
// 6. 诊断总线 /api/diagnostics/status（后端 dict → 锁路由）
// ---------------------------------------------------------------------------
type DiagnosticsChecks = [Expect<AssertRoute<'/api/diagnostics/status', 'get'>>]

/** 聚合导出，避免 `noUnusedLocals` 误报，同时作为契约清单的单一入口。 */
export type OpenApiContractChecks = [
  UiPrefsChecks,
  EdgeChecks,
  ProbeChecks,
  BuiltinChecks,
  LearnedAliasChecks,
  DiagnosticsChecks,
]
