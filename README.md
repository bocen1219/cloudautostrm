# cloudautostrm · Hermes 自用修复版（个人 Fork）

> **这是一个个人自用的第三方 Fork，不是官方版本。**
> 基于 [hufangchao123/cloudautostrm](https://github.com/hufangchao123/cloudautostrm) 的 `v3.2.6` 源码整理，所有改动只服务于我个人家庭媒体库的使用场景，按原样公开供参考，不提供任何商业支持或可用性承诺。

---

## 一、关于这个仓库

- **上游原作者**：[hufangchao123/cloudautostrm](https://github.com/hufangchao123/cloudautostrm)
- **官方主页 / Wiki**：<https://www.hfchfc.top/>
- **官方交流群**：<https://t.me/cloudautostrm>
- **官方完整镜像**：`ghcr.io/hufangchao123/cloudautostrm:latest`（含官方编译核心引擎，开箱即用）

本仓库保留上游 `v3.2.6` 的开源控制面源码与前端，只叠加了若干**本地 hotfix 与预览性能优化**，用于修复自己使用中遇到的问题。所有改动均已在 fork 的 `main` 分支上以独立提交记录，方便审查、回退或向原作者反馈。

### 致原作者

特别感谢 **hufangchao123** 以及上游历史项目的所有贡献者：cloudautostrm 的功能完整度、跨网盘适配和对家庭影音场景的理解都非常出色，本 fork 的全部工作只是站在原作者的肩膀上做了一点自用修补。也感谢 `ORIGIN.md` 中记录的历史开源起点（`android-zyb/zyb-cloud-auto-save-x @ 8e3ce1c` → `OzoO0/cloud-auto-save-x`）。

### 如何支持原作者

如果你也喜欢这个项目，请优先通过官方渠道支持原作者，而不是只使用本 fork：

1. 给官方仓库 [hufangchao123/cloudautostrm](https://github.com/hufangchao123/cloudautostrm) 点 **Star**，关注官方更新与 Release。
2. 日常部署优先拉取官方完整镜像 `ghcr.io/hufangchao123/cloudautostrm:latest`，让原作者获得应有关注与反馈。
3. 遇到通用问题、功能建议或 Bug，优先在官方仓库提交 **Issue / PR**，或到官方 Wiki / Telegram 交流群反馈。
4. 如果官方主页或仓库提供了赞助、捐赠或赞赏渠道，请以官方公布的渠道为准进行支持。
5. 向身边使用家庭影音 / NAS 的朋友推荐官方项目，并保留原作者与 AGPL 许可声明。

---

## 二、开源协议与版权说明

- 本仓库源码遵循 **GNU Affero General Public License v3.0（AGPL-3.0）**，完整许可文本见 [`LICENSE`](./LICENSE)。
- 上游历史起点与归属说明见 [`ORIGIN.md`](./ORIGIN.md)（早期来源于 `android-zyb/zyb-cloud-auto-save-x`，上游为 `OzoO0/cloud-auto-save-x`，同样采用 AGPL-3.0）。
- 仓库根目录的 `Dockerfile` 是**纯开源控制面构建文件**，不包含官方编译版核心引擎（`.so`）；直接用它构建出的镜像在播放相关端点（`/dl2/*`、`/dav/*`、`/api/dl2/*`）会返回 `503 CORE_ENGINE_UNAVAILABLE`。官方完整镜像内含的独立编译核心引擎由官方发布，不在本仓库源码范围内。
- 本 fork 基于官方完整镜像在本地打补丁并自行构建自用镜像（例如 `cloudautostrm:v3.2.6-hermes-20261222b`），**该自用镜像不对外发布，也不替代官方镜像**。
- 按照 AGPL-3.0 的要求：分发本 fork 的修改版本时，请保留本仓库的版权与许可声明，并公开对应的修改源码（本仓库即对应源码）。本项目仅供个人技术学习与家庭个人媒体库整理研究使用，严禁商业盈利或侵权用途。

---

## 三、本 fork 的改动清单

以下提交均已推送到 [`bocen1219/cloudautostrm`](https://github.com/bocen1219/cloudautostrm) 的 `main` 分支，按时间从早到晚排列：

### 1. 同步任务删源后刷新源端 STRM / Emby — `264867e`
文件：`backend/app/extensions/runtime/sync_executor_dl302.py`

- **问题**：同步任务勾选 `delete_source_after_sync` 后，只刷新了目标账号的 lsdir / STRM / Emby，源账号仅失效了缓存但未触发重新生成 STRM 与媒体库刷新，导致 Emby 残留指向已删除 `.strm` 的旧条目，播放时报 404。
- **修复**：删源成功后新增 `_trigger_post_delete_source_refresh()`，对源账号做定向 lsdir 刷新并把变更目录送入 `PostIngestPipeline`（触发 `want_strm + want_media_refresh`），清理源库旧 STRM 与 Emby 条目；同时补充了 `_enqueue_post_sync_ingest` 的可选参数兼容原有行为。
- 该问题已向上游提交 Bug 报告：[hufangchao123/cloudautostrm#23](https://github.com/hufangchao123/cloudautostrm/issues/23)。

### 2. Emby 删除条目遇到已清空父目录 404 — `810de79`
文件：`backend/app/services/media_post/emby_sync.py`

- **问题**：STRM 空目录清理可能先删掉 `.strm` 所在父目录，随后 `DELETE /Items/{id}` 报 `Could not find a part of the path`，旧逻辑将其当作已删除而吞掉，留下残留条目。
- **修复**：在调用 `plugin.delete_items_by_paths` 前，严格限制在 `strm_root_dir` 沙箱内临时补回缺失的父目录，删除完成后在 `finally` 中按逆序 `rmdir` 清理临时目录。

### 3. TMDB 季集匹配增强 — `d89fe4f`
文件：`backend/app/services/monitor_organize/tmdb_season_matcher.py`

- **问题**：发布组副标题与 TMDB 标题不一致时，综艺单集（例如 `2026.12.13 第10期下`）评分容易低于 `needs_confirm` 阈值，导致保留原名、未能映射到 `S04E20`。
- **修复**：在日期精确一致、期号一致、分部一致（正片 / 上 / 下）、包含正片关键词且 `season > 0` 时额外加 `0.10` 置信分，提高正确季集映射率。

### 4. 追剧自动换链补全缺失集 — `a1020eb`
文件：`backend/app/services/drama_share_autoupdate.py`

- **问题**：115 单集分享自动换链时直接选择最高集（`latest_primary=True`），且在 `E22 → E24` 场景容易跳过中间缺失的 `E23`，导致中间集漏存。
- **修复**：115 单集主链改为优先下一缺失集（`latest_primary=False`）；主链确定后按 `preview_suggestions` 标题解析 `SxxExx`，把 `baseline < se < primary` 且尚未入库的集补进 `pending_episode_share_queue`，修复上游 issue #20 描述的跳集漏存问题。

### 5. 预览性能优化（通用缓存层）— `7783238`（2026-12-21 已回退，见第 11 节）
文件：`backend/app/services/preview_share_fastpath.py`（新增）、`backend/app/services/task_share_preview.py`

- 新增预览分享快速通道模块：
  - 支持适配器在本地构造预览 `stoken` 时跳过只为校验链接而调用的 `get_stoken`。
  - 分享目录详情做 **60 秒短 TTL 缓存**（仅限预览服务，不影响正式转存 / 追剧执行链路；同时限制缓存条目数并清理过期项）。
- 目标目录 `savepath` 优先复用 `drive_account_lsdir_cache`：
  - 用缓存中目标路径行直接拿 `fid`，免去每次预览都新建目标适配器、`init()` 调 `getUser`、再走 3 次 `ls_dir` 路径定位。
  - 子项缓存若在 **7 天**内则直接作为目录列表用于判重 / 重命名；过期则仍用缓存 `fid` 走一次实时 `ls_dir` 兜底。
- 失败兜底：无缓存路径或无缓存子项时保持原有实时请求逻辑；分享详情接口返回业务错误且无列表时抛出明确错误。

### 6. 移动（139）预览提速 — `48ec5e0`
文件：`backend/app/extensions/adapters/cloud139_adapter.py`

- 新增 `build_preview_stoken()`：139 分享的 `stoken` 本身是 `{"linkID": ..., "passwd": ...}` 的本地 JSON，可直接构造；预览链路不再为校验链接额外发一次 `getOutLinkInfoV6` 请求（`get_detail` 仍会校验并返回错误）。

### 7. 115 预览提速 — `8e2d539`（2026-12-21 已回退，见第 11 节）
文件：`backend/app/extensions/adapters/cloud115_adapter.py`

- 新增 `build_preview_stoken()`：115 的 `stoken` 固定为 `share_code:receive_code`，预览可直接构造，跳过 `get_stoken` 的两次请求（分享页 + snap）。
- 为 115 分享页 `/s/{share_code}` 的 session cookie 增加 **180 秒 TTL 缓存**：同一分享的多次 `get_stoken` / 逐层 `get_detail` 不再重复打开分享页（115 账号适配器有 0.7~1.0 秒/请求的账号级节流，少一次请求就省近一秒）。

### 预览优化实测（只读探针，2026-12-17）

| 场景 | 修改前 | 修改后（冷启动） | 修改后（命中详情缓存） |
| --- | --- | --- | --- |
| 移动（139）分享预览，带目标目录 | 约 4.5s（7 个 HTTP 请求） | 约 2.7s（仅 1 个分享请求 + 目录走缓存） | 约 0.4s |
| 115 分享预览，带目标目录 | 约 7.8s（9 个 HTTP 请求） | 约 0.9s（分享页 cookie + 1 个 snap 请求） | 约 0.07s |
| 夸克对照（优化前） | 约 1.4s | 未改动 | — |

> 说明：139 分享详情接口本身延迟约 1.7s，属于上游接口固有耗时；其余可优化的重复请求已在本 fork 中消掉。移动 / 115 的预览链路均保留错误校验，失效链接仍会返回明确错误。

### 8. Emby 幽灵条目自动清理（同步删源后封面黑）— `645a8cc` / `9d6ab5d`

- **问题**：追剧任务（夸克账号）每更一集会在 `/strm/夸克/...` 生成临时 STRM 目录，触发 Emby 局部刷新 / 新作品扫库并建出夸克版 Series；随后「夸克 → 移动」同步任务按 `delete_source_after_sync` 删源、临时 STRM 目录被清理，Emby 一侧只按 `.strm` 路径删掉了 Episode，留下空壳 Series；它的封面/背景图仍指向已删的 sidecar（`poster.jpg`），客户端请求图片 404 → 封面变黑。
- **修复**：`emby_sync.delete_emby_dead_items_for_dirs()` + `refresh_dirty_dirs_enabled` 调用：每次 STRM 变动目录局部刷新后，对映射到 Emby 的目录检查本地是否仍存在（`path_prefix` → `strm_root_dir` 换算），若已消失则按 `Path` 精确查询 Emby 的 `Series` / `Movie` 并 `DELETE /Items/{id}`；刷新日志 detail 新增 `emby_dead_cleaned`，消息中增加「清理失效条目 N 项」。
- 只清理磁盘上已不存在的路径，不影响 115 / 移动 正常库；同步删源完成后幽灵条目自动消失，不再需要手动「刷新元数据」。

### 9. 联动追剧流程尊重 CAS 自动化开关 — `a0c9311`
文件：`backend/app/services/drama_linked_pipeline.py`

- **问题**：`run_cas_strm_stage()` 在 `cas_automation_config.enabled=false` 时反而进入 `else` 分支，直接调用 `submit_dl302_cas_task_delta()`。只要 `.cas` 根目录（`CASRootDir`）有值，追剧/联动同步完成后就会自动生成 `.cas` 并触发跨盘秒传备源（实测生成了 29 个 `cas_backup` 副本），相当于「CAS 自动化」关闭开关无效。
- **修复**：未配置 `CASRootDir`，或 `enabled` / `event_trigger_enabled` 任一为 false 时直接 `SKIP`；只有两者都开启才投递 CAS 自动化防抖队列（仍按 `target_account_ids` 限定备源目标）。关闭开关后联动流程只做 STRM 重建，不再自动提交 CAS 任务或产生备源副本。

### 10. 同步任务「执行日志」弹窗移动端布局修复 — `f86ca6b`
文件：`frontend/src/components/business/sync/SyncLogDialog.vue`

- **问题**：弹窗内容区固定 `h-[85dvh]`，但标题、统计卡、进度条、实时传输卡、汇总条和页脚都未设 `shrink-0`，Tab 内容区 `flex-1` 缺少 `min-h-0`；在手机矮屏上内容区被 flex 压成 0 高，文件明细列表和原始日志完全看不到（Tab 和筛选胶囊还在，但下方无空间）。
- **修复**：顶部各区加 `shrink-0`，Tab 内容区改 `min-h-0 flex-1` 并让文件/日志区内部滚动；移动端统计卡改 4 列紧凑布局、筛选胶囊单行横向滚动、弹窗高度 90dvh（`sm:` 及以上仍 85dvh），实时传输文件名在手机上完整换行显示；桌面布局不变。自用镜像 `cloudautostrm:v3.2.6-hermes-20261221`。

### 11. 移除搜索结果缓存与预览缓存（仅保留 139 预览 stoken 优化）— `6479216`

- **问题**：CASX 搜索建议命中 300 秒内存缓存后直接返回旧结果（`命中缓存 HH:MM`），新加的链接搜不到；预览层也缓存了分享详情 60 秒、目标目录 `lsdir` 7 天、115 分享页 cookie 180 秒，目录和链接更新不及时。
- **修复**：删除 `resource_search.py` 的 `_SUGGESTIONS_CACHE` 读写，每次实时聚合（保留熔断和失效链接过滤）；回退 `7783238` 的分享详情缓存与目标目录缓存复用；回退 `8e2d539` 的 115 分享页 cookie 缓存和 115 本地 stoken；`preview_share_fastpath.py` 仅保留无缓存的 `preview_share_stoken()`。保留 `48ec5e0` 的 139 `build_preview_stoken`：只在本地拼 stoken 跳过 `get_stoken` 预校验，不缓存任何数据。
- **配套 NAS 配置**（不在本仓库）：PanSou 容器设 `CACHE_ENABLED=false`（原默认开启、`CACHE_TTL=60` 分钟也会让搜索变旧）；`qqsearch_middle.py` 的 `CACHE_TTL` 改 0。自用镜像 `cloudautostrm:v3.2.6-hermes-20261221`，备份 `/vol1/docker/backup-hermes-20261221-cache-qq/`。

### 12. 修复高画质策略改成「直接存不等待」后仍一直挂起 — `367877a`

- **问题**：任务把高画质策略改成 `fast` / `关闭`（或任何非等待模式）后，`quality_state.pending_episodes` 里的旧挂起记录不会清理；列表接口仍无条件计数，卡片一直显示「等待高画质 N 集」，「立刻转存」重跑也清不掉（已入库会在 `skip_existing` 提前返回，不存在的集没有候选就一直挂着，直到 72h TTL）。
- **修复**：`drama_quality_policy.py` 新增 `quality_wait_active` / `wait_policy_pending_cleanup`，判定逻辑在非等待模式与已入库分支清掉 pending（同时重置缺画质提示）；`tasks.update_task` 保存 `extra` 时若新策略非等待则立即清空挂起记录；`task_drama_ops.build_drama_progress_summary` 只在等待模式统计 `pending_wait_count`；`flush_pending_quality_wait` 执行前先清掉失效 pending。自用镜像 `cloudautostrm:v3.2.6-hermes-20261222`，备份 `/vol1/docker/backup-hermes-20261222-quality-pending/`。

### 13. 自动修复封禁链接尊重「自动搜源 / 自动换链」开关 — `592b321`

- **问题**：任务关闭 `auto_search.enabled` / `auto_update_115_shareurl` 后，追剧定时批次末尾的「封禁修复」和运行结束后的自动修复仍会外搜并替换失效链接（`repair_banned_drama_tasks` 不看任务开关，对 115 还显式 `respect_toggle=False`），与 UI「取消勾选即彻底锁死不外搜」不符；实测 12-22 16:07 任务 32「新聊斋」的 139 链接被自动换成同盘搜到的另一条。
- **修复**：`drama_share_repair` 新增 `_auto_repair_allowed()` 与 `respect_toggle` 参数；定时调度封禁修复、运行后自动修复、orchestrator 统一入口传 `respect_toggle=True`，对关闭自动搜源/自动换链的任务跳过（未开启 `dynamic_search_each_run` 且 `auto_search.enabled=false`，或缺省时 `auto_update_115_shareurl=false`；旧任务缺字段仍按原行为）；手动「修复封禁」入口默认 `False` 仍可人工触发。自用镜像 `cloudautostrm:v3.2.6-hermes-20261222b`，备份 `/vol1/docker/backup-hermes-20261222b-auto-repair/`。

---

## 四、使用与部署（自用说明）

本 fork 不发布 GHCR 镜像，自用部署方式与官方一致，仅额外说明本地补丁镜像：

1. 日常使用请优先拉取官方完整镜像：`ghcr.io/hufangchao123/cloudautostrm:latest`。
2. 需要本 fork 的修复时，可基于官方完整镜像注入上述补丁文件后重新提交为本地镜像（例如 `cloudautostrm:v3.2.6-hermes-20261222b`），再在 `.env` 中设置 `CLOUDAUTOSTRM_IMAGE` 指向该本地镜像。
3. 升级上游版本前建议先保留旧镜像与 `data/` 目录；若上游已合入同类修复，可优先使用上游版本并删除本 fork 的对应补丁。
4. 本 fork 未修改数据库结构与 Alembic 迁移；如遇上游版本升级导致接口变化，请以上游官方文档为准。

---

## 五、仓库结构与上游文档

- `backend/`：FastAPI 控制面后端、适配器、任务执行与预览服务源码。
- `frontend/`：Vue 3 + Tailwind CSS 管理控制台源码。
- `docs/`：上游功能文档、协议文档与配图（本 fork 未改动）。
- `LICENSE`：GNU Affero General Public License v3.0 完整文本。
- `ORIGIN.md`：上游历史来源与开源归属说明。
- `CHANGELOG.md`：上游版本变更日志（本 fork 的改动见上文“本 fork 的改动清单”）。

上游完整文档请直接阅读官方仓库与 Wiki：

- 官方仓库：<https://github.com/hufangchao123/cloudautostrm>
- 官方主页 / Wiki：<https://www.hfchfc.top/>
- 官方交流群：<https://t.me/cloudautostrm>

---

## 六、免责声明

本仓库是个人自用的非官方修改版本，与原作者 hufangchao123 无关；如因使用本 fork 导致数据丢失、媒体库异常或账号风控，请自行评估并承担风险。再次感谢原作者和所有上游贡献者的开源工作，请大家支持官方项目。
