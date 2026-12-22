"""v2.66.0: 追剧任务总编排器 (`DramaTaskExecutor` + `DramaRunOrchestrator`)。

职责：
1. `DramaTaskExecutor`：组合 5 个 `<800L` 职责 Mixin，将 `execute()` 拆为 4 个清晰阶段，
   修复 `transferred_history_json` 写入时机（重命名落地后写入最终名与规范 `(season, ep)`），
   支持 `IngestOwnership` 重命名移交与 `delete_then_resave` `StorageMutationEvent` 发射；
2. `DramaRunOrchestrator`：统一接管 6 个追剧执行入口（`run_single`/`run_all`/`stream_run_single`/
   `stream_run_all`/`scheduled_run`/`run_once`），统一 `keep_runtime_tree=True`、后置联动与
   `drama_share_repair` 合并入 `drama_share_autoupdate` 的统一修复调度。
"""

from __future__ import annotations

import logging
import os
import re
import time
from typing import Any, Callable

from natsort import natsorted
from treelib import Tree

from app.core.errors import bad_request
from app.core.settings import settings
from app.extensions.runtime.drama_orchestrator.common import (
    DramaExecutorCoreMixin,
    DramaPlanItem,
    SkipTask,
    _ARCHIVE_EXTS,
    _get_fid,
    _get_name,
    _is_dir,
    _normalize_name,
    evaluate_drama_schedule_skip_reason,
)
from app.extensions.runtime.drama_orchestrator.post_hooks import DramaPostHooksMixin
from app.extensions.runtime.drama_orchestrator.rename_stage import DramaRenameStageMixin
from app.extensions.runtime.drama_orchestrator.share_plan import DramaSharePlanMixin
from app.extensions.runtime.drama_orchestrator.transfer_runner import DramaTransferRunnerMixin
from app.extensions.runtime.retry_utils import RetryResult, summarize_payload

logger = logging.getLogger(__name__)


class DramaTaskExecutor(
    DramaExecutorCoreMixin,
    DramaPostHooksMixin,
    DramaTransferRunnerMixin,
    DramaSharePlanMixin,
    DramaRenameStageMixin,
):
    def execute(self) -> Tree:
        ctx = self._execute_prepare_share_context()
        tree = Tree()
        tree.create_node(str(self.task_data.get("taskname") or ""), "root")

        compiled_subdir, unwrap_single_wrapper, mode = self._execute_resolve_subdir_strategy(ctx)
        self._set_stage("plan_transfer")
        self._section("生成转存计划")
        plan = self._plan_transfer(share_files=self._iter_files(ctx["root_files"]), dest_file_list=ctx["dest_file_list"])
        self._line(f"待转存文件数: {len(plan)}")
        if plan:
            ctx["dest_root_fid"] = self._execute_root_plan_and_rename(ctx=ctx, plan=plan, tree=tree)
        if compiled_subdir:
            self._execute_sync_subdirs(
                ctx=ctx,
                tree=tree,
                compiled_subdir=compiled_subdir,
                unwrap_single_wrapper=unwrap_single_wrapper,
                mode=mode,
            )
        return self._execute_finalize_tree(tree=tree, had_root_plan=bool(plan))

    def _execute_prepare_share_context(self) -> dict[str, Any]:
        self._set_stage("validate_schedule")
        self._section("验证调度条件")
        if bool(self.task_data.get("schedule_prechecked")):
            self._line("已通过前置调度检查")
        else:
            skip_reason = evaluate_drama_schedule_skip_reason(self.task_data, line=self._line)
            if skip_reason:
                raise SkipTask(skip_reason)

        self._set_stage("share_parse")
        self._section("解析分享链接")
        pwd_id, passcode, extracted_pdir_fid, _ = self.adapter.extract_url(self.task_data.get("shareurl") or "")
        if not pwd_id:
            raise bad_request("TASK_SHAREURL_INVALID", "无法解析分享链接")
        self._line(f"pwd_id: {pwd_id}")
        self._line(f"pdir_fid: {extracted_pdir_fid or ''}")

        self._set_stage("get_stoken")
        self._section("获取分享 token")
        perm_keywords = ("失效", "不存在", "无权限", "提取码", "封禁", "已取消", "删除", "违规", "404", "403")
        permanent_stoken_error: list[str] = []

        def _validate_stoken(resp: dict[str, Any]) -> RetryResult:
            st = ((resp or {}).get("data") or {}).get("stoken")
            if st:
                return RetryResult(value=resp, ok=True)
            msg = str((resp or {}).get("message") or "获取分享 token 失败")
            st_code = (resp or {}).get("status")
            if st_code in (400, 403, 404, "400", "403", "404") or any(kw in msg for kw in perm_keywords):
                permanent_stoken_error.append(msg)
                return RetryResult(value=resp, ok=True)
            return RetryResult(value=resp, ok=False, error_message=f"{msg} resp={summarize_payload(resp)}")

        token_response = self._retry(action="get_stoken", fn=lambda: self.adapter.get_stoken(pwd_id, passcode or ""), validate=_validate_stoken)
        if permanent_stoken_error:
            raise RuntimeError(permanent_stoken_error[0])
        stoken = ((token_response or {}).get("data") or {}).get("stoken")
        if not stoken:
            raise RuntimeError(str((token_response or {}).get("message") or "获取分享 token 失败"))
        self._share_title = str(((token_response or {}).get("data") or {}).get("title") or "").strip()
        self._line("OK: stoken 获取成功")
        self._run_deadline_mono = time.monotonic() + float(getattr(settings, "drama_task_max_run_seconds", 300.0) or 300.0)

        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        self._set_stage("ensure_dest_dir")
        self._section("准备保存目录")
        self._line(f"保存路径: {savepath}")
        normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
        if hasattr(self.adapter, "savepath_fid") and isinstance(getattr(self.adapter, "savepath_fid"), dict):
            self.adapter.savepath_fid.clear()
            self.adapter.savepath_fid["/"] = "0"
        dest_root_fid = self._try_get_dir_fid(savepath)
        if dest_root_fid:
            self._line(f"目标目录 fid: {dest_root_fid}")
            self._cache_adapter_savepath_fid(savepath, normalized_savepath, str(dest_root_fid))
        else:
            self._line("目标目录尚不存在，将在实际有文件转存时按需创建")

        ignore_extension = bool(self.task_data.get("ignore_extension"))
        dest_listing = self._ls_dir(dest_root_fid) if dest_root_fid else {}
        dest_file_list = (((dest_listing or {}).get("data") or {}).get("list")) or []
        dest_dir_map: dict[str, str] = {}
        for raw in dest_file_list:
            name = _get_name(raw)
            if name and _is_dir(raw):
                fid = _get_fid(raw)
                if fid:
                    dest_dir_map[name] = fid

        self._set_stage("fetch_share_items")
        self._section("读取分享列表")
        share_items = self._fetch_share_items(pwd_id=str(pwd_id), stoken=str(stoken), pdir_fid=str(extracted_pdir_fid or ""))
        self._line(f"分享列表项数: {len(share_items)}")
        return {
            "pwd_id": str(pwd_id),
            "stoken": str(stoken),
            "savepath": savepath,
            "dest_root_fid": dest_root_fid,
            "ignore_extension": ignore_extension,
            "dest_file_list": dest_file_list,
            "dest_dir_map": dest_dir_map,
            "share_items": share_items,
            "root_files": [raw for raw in share_items if not _is_dir(raw)],
            "root_dirs": [raw for raw in share_items if _is_dir(raw)],
        }

    def _cache_adapter_savepath_fid(self, savepath: str, normalized_savepath: str, dest_root_fid: str) -> None:
        try:
            if not hasattr(self.adapter, "savepath_fid") or not isinstance(getattr(self.adapter, "savepath_fid"), dict):
                setattr(self.adapter, "savepath_fid", {"/": "0"})
            self.adapter.savepath_fid[normalized_savepath] = dest_root_fid
            if str(savepath).strip() and savepath != normalized_savepath:
                self.adapter.savepath_fid[str(savepath)] = dest_root_fid
        except Exception as exc:
            logger.debug("写回 savepath_fid 缓存失败: %s", exc)

    def _execute_resolve_subdir_strategy(self, ctx: dict[str, Any]) -> tuple[Any, bool, str]:
        from app.core.net_safety import safe_compile_regex

        update_subdir = (self.task_data.get("update_subdir") or "").strip()
        extra = self.task_data.get("extra") or {}
        mode = str((extra.get("update_subdir_resave_mode") or "none")).strip()
        compiled_subdir = safe_compile_regex(update_subdir, max_length=512) if update_subdir else None

        media_exts = {
            ".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv", ".flv",
            ".rmvb", ".rm", ".webm", ".mpg", ".mpeg", ".iso", ".m4v", ".strm",
        }
        if self._allow_archives_for_task():
            media_exts = media_exts | _ARCHIVE_EXTS
        has_root_media = any(os.path.splitext(_get_name(raw))[1].lower() in media_exts for raw in ctx["root_files"])
        selected_fids = self._selected_fid_set()
        unwrap_single_wrapper = False
        root_dirs = ctx["root_dirs"]
        savepath = ctx["savepath"]
        if selected_fids is None and compiled_subdir is None and root_dirs and not has_root_media:
            compiled_subdir = re.compile(r".*")
            if len(root_dirs) == 1:
                from app.services.monitor_organize.identify_normalizers import should_unwrap_single_wrapper_dir

                unwrap_single_wrapper = should_unwrap_single_wrapper_dir(_get_name(root_dirs[0]), savepath=savepath)
            if unwrap_single_wrapper:
                self._line(f"提示: 分享根目录无媒体文件且仅含单壳子目录「{_get_name(root_dirs[0])}」，自动递归转存子目录（脱壳直存至 {savepath or '/'}）")
            else:
                self._line(f"提示: 分享根目录无媒体文件且包含 {len(root_dirs)} 个子目录（未配置 update_subdir），自动递归转存子目录")
        if selected_fids is not None:
            compiled_subdir = None
        return compiled_subdir, unwrap_single_wrapper, mode

    def _execute_root_plan_and_rename(
        self,
        *,
        ctx: dict[str, Any],
        plan: list[DramaPlanItem],
        tree: Tree,
    ) -> str:
        savepath = ctx["savepath"]
        dest_root_fid = ctx["dest_root_fid"]
        if not dest_root_fid:
            dest_root_fid = self._ensure_dest_dir_fid(savepath)
            self._line(f"已创建目标目录 fid: {dest_root_fid}")
            normalized_savepath = re.sub(r"/{2,}", "/", f"/{savepath}")
            self._cache_adapter_savepath_fid(savepath, normalized_savepath, str(dest_root_fid))
        self._line_file_details([(item.origin_name, item.target_name) for item in plan])
        self._mark_changed_dir("")
        self._set_stage("save_file")
        self._section("执行转存")
        saved_fids = self._save_with_saved_fids(
            pwd_id=ctx["pwd_id"],
            stoken=ctx["stoken"],
            dest_root_fid=dest_root_fid,
            plan=plan,
        )
        handoff_rename = bool(self.task_data.get("_ingest_handoff_rename"))
        limit = min(len(plan), len(saved_fids))
        normal_fids: list[str] = []
        normal_plan: list[DramaPlanItem] = []
        deferred_indices: set[int] = set()
        self._renamed_fids_map.clear()
        if not handoff_rename:
            self._set_stage("rename")
            self._section("重命名")
            for i in range(limit):
                item = plan[i]
                sfid = str(saved_fids[i] or "").strip()
                if (
                    item.replace_target is not None
                    and item.origin_name != item.target_name
                    and self._would_collide_with_replace_target(
                        target_name=item.target_name,
                        dest_relative_path="",
                        replace_target=item.replace_target,
                    )
                ):
                    deferred_indices.add(i)
                else:
                    normal_fids.append(sfid)
                    normal_plan.append(item)
            if normal_plan:
                self._rename_by_fids(saved_fids=normal_fids, plan=normal_plan, dest_root_fid=dest_root_fid)
        else:
            self._line("INFO: 保存目录归属活跃监控源（IngestOwnership），重命名与入库整理移交监控整理执行")

        for i in range(limit):
            item = plan[i]
            saved_fid = str(saved_fids[i] or "").strip()
            eff_fid = self._renamed_fids_map.get(saved_fid, saved_fid)
            final_name = item.origin_name if (handoff_rename or i in deferred_indices) else item.target_name
            if item.replace_target is not None and eff_fid:
                old_deleted, eff_fid = self._handle_post_save_upgrade_replace(
                    saved_fid=eff_fid,
                    final_name=final_name,
                    dest_relative_path="",
                    ep_key=str(item.ep_key or ""),
                    new_quality_label=str(item.quality_label or "unknown"),
                    replace_target=item.replace_target,
                    planned_target_name=item.target_name,
                    file_size=int(item.file_size or 0),
                )
                if not handoff_rename and i in deferred_indices and old_deleted and eff_fid:
                    if self._rename_one(fid=eff_fid, origin=item.origin_name, target=item.target_name):
                        if self._last_renamed_fid:
                            eff_fid = self._last_renamed_fid
                        final_name = item.target_name
                        self._line(f"重命名: {item.origin_name} → {item.target_name}")
                        self._finalize_pending_upgrade_strm_sync(
                            final_fid=eff_fid,
                            final_name=final_name,
                            dest_relative_path="",
                            file_size=int(item.file_size or 0),
                        )
                    else:
                        self._cleanup_upgrade_strm_after_rename_failure()
                elif old_deleted and eff_fid:
                    self._finalize_pending_upgrade_strm_sync(
                        final_fid=eff_fid,
                        final_name=final_name,
                        dest_relative_path="",
                        file_size=int(item.file_size or 0),
                    )
            # v2.66.0: 修复 transferred_history_json 写入时机——在重命名落地后写入最终文件名与规范 (season, ep)
            if saved_fid:
                self._record_final_history_entry(origin_name=item.origin_name, final_name=final_name, fid=eff_fid)
                if item.ep_key:
                    self._record_quality_saved_episode(item.ep_key, was_fallback=bool(item.quality_fallback))
            data = {
                "fid": eff_fid,
                "pdir_fid": str(dest_root_fid or ""),
                "file_name": item.origin_name,
                "file_name_re": final_name,
                "is_dir": False,
                "relative_dir": "",
            }
            tree.create_node(f"{i + 1}. {item.origin_name} -> {final_name}", f"item-{i + 1}", parent="root", data=data)
        return str(dest_root_fid)

    def _execute_sync_subdirs(
        self,
        *,
        ctx: dict[str, Any],
        tree: Tree,
        compiled_subdir: Any,
        unwrap_single_wrapper: bool,
        mode: str,
    ) -> None:
        self._set_stage("subdir_sync")
        self._section("子目录转存")
        subdir_file_pattern = self._compile_subdir_file_pattern()
        if subdir_file_pattern is not None:
            self._line(f"子目录内容过滤规则: {subdir_file_pattern.pattern}")
        delete_then_resave_paths: list[str] = []
        for raw in natsorted(ctx["share_items"], key=lambda x: _get_name(x)):
            if not _is_dir(raw):
                continue
            name = _get_name(raw)
            fid = _get_fid(raw)
            if not name or not fid or not compiled_subdir.search(name):
                continue
            if unwrap_single_wrapper:
                if mode == "delete_then_resave":
                    if not self._fetch_share_items(pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], pdir_fid=fid):
                        self._line(f"跳过重存: 分享子目录 {name} 为空或读取失败，已保留本地旧目录")
                        continue
                    delete_then_resave_paths.append(ctx["savepath"] or "/")
                self._sync_share_dir(
                    pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], share_dir_fid=fid, share_dir_name=name,
                    dest_dir_fid=ctx["dest_root_fid"], dest_dir_name="", ignore_extension=ctx["ignore_extension"],
                    tree=tree, parent_node="root", depth=0, dest_relative_path="",
                    file_pattern=subdir_file_pattern, subdir_pattern=re.compile(r".*"),
                    dir_label=None, dir_node_id=None, bypass_library_dedup=(mode == "delete_then_resave"),
                )
                continue
            if mode == "delete_then_resave":
                if not self._fetch_share_items(pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], pdir_fid=fid):
                    self._line(f"跳过重存: 分享子目录 {name} 为空或读取失败，已保留本地旧目录")
                    continue
                existing_dest_fid = ctx["dest_dir_map"].get(name)
                if existing_dest_fid:
                    self.adapter.delete([existing_dest_fid])
                delete_then_resave_paths.append(f"{ctx['savepath'].rstrip('/')}/{name}" if ctx["savepath"] else f"/{name}")
                self._sync_share_dir(
                    pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], share_dir_fid=fid, share_dir_name=name,
                    dest_dir_fid=None, dest_dir_name=name, ignore_extension=ctx["ignore_extension"],
                    tree=tree, parent_node="root", depth=0, dest_relative_path=name,
                    file_pattern=subdir_file_pattern, subdir_pattern=compiled_subdir,
                    dir_label=f"📁{name}（重存）", dir_node_id=f"dir-resave-{fid}", bypass_library_dedup=True,
                )
                continue
            existing_dest_fid = ctx["dest_dir_map"].get(name)
            self._sync_share_dir(
                pwd_id=ctx["pwd_id"], stoken=ctx["stoken"], share_dir_fid=fid, share_dir_name=name,
                dest_dir_fid=existing_dest_fid, dest_dir_name=name, ignore_extension=ctx["ignore_extension"],
                tree=tree, parent_node="root", depth=0, dest_relative_path=name,
                file_pattern=subdir_file_pattern, subdir_pattern=compiled_subdir,
                dir_label=f"📁{name}（检查）" if existing_dest_fid else f"📁{name}",
                dir_node_id=f"dir-{'sync' if existing_dest_fid else 'new'}-{fid}",
            )
        if delete_then_resave_paths:
            try:
                from app.services.storage_mutation_bus import emit_simple_mutation

                emit_simple_mutation(
                    source="drama:delete_then_resave",
                    ops=["delete", "create"],
                    paths=delete_then_resave_paths,
                    account_id=int(self.task_data.get("_runtime_account_id") or 0),
                    account_name=str(self.task_data.get("_runtime_account_name") or self.task_data.get("account_name") or ""),
                    drive_type=str(self.task_data.get("_runtime_drive_type") or ""),
                    write_through_done=False,
                    rebuild_strm=True,
                    refresh_media=True,
                )
            except Exception as bus_exc:
                logger.debug("drama delete_then_resave mutation bus emit skipped: %s", bus_exc)
        if self._subdir_sync_failures:
            self._line(f"提示: 子目录转存存在 {self._subdir_sync_failures} 项失败，已跳过，下次运行将自动重试")
            if self.transfer_count == 0 and tree.size() <= 1:
                raise RuntimeError(f"子目录转存全部失败（失败 {self._subdir_sync_failures} 项，详见日志）")

    def _execute_finalize_tree(self, *, tree: Tree, had_root_plan: bool) -> Tree:
        effective_waiting_eps = self.quality_waiting_ep_keys - self.quality_saved_ep_keys
        self.quality_waiting_count = len(effective_waiting_eps)
        if tree.size() <= 1:
            if self.partial_reason == "quota_exhausted":
                empty_msg = f"空间/配额不足（quota_exhausted）：{self.partial_message or '已停止后续转存'}"
            elif self.quality_waiting_count > 0:
                empty_msg = f"已挂起 {self.quality_waiting_count} 项等待高画质"
            elif had_root_plan:
                empty_msg = "落点目录不可写/未创建"
            else:
                empty_msg = "无可转存文件"
            tree.create_node(empty_msg, "empty", parent="root")
            self._line(empty_msg)
        else:
            self._section("转存结果")
            self._line(f"本次新增文件数: {self.transfer_count}")
            if self.saved_history_entries:
                self._line_file_details(
                    [(str(e.get("origin_name") or ""), str(e.get("target_name") or "")) for e in self.saved_history_entries]
                )
        if self.partial_reason == "quota_exhausted" and self.missing_episodes:
            self._line(f"未转存缺失项（missing_episodes={len(self.missing_episodes)}）: {', '.join(self.missing_episodes[:20])}")
        from app.services.drama_quality_policy import prune_quality_state

        pruned_q_state = prune_quality_state(
            self.quality_state,
            saved_ep_keys=self.quality_saved_ep_keys,
            now_utc=self.quality_now_utc,
        )
        for attr, val in (
            ("_changed_relative_dirs", sorted(self.changed_relative_dirs)),
            ("_transferred_history_entries", list(self.saved_history_entries)),
            ("_partial_reason", self.partial_reason),
            ("_partial_message", self.partial_message),
            ("_missing_episodes", list(self.missing_episodes)),
            ("_risk_file_count", int(self.risk_file_count)),
            ("_risk_file_names", list(self.risk_file_names)),
            ("_quality_state", pruned_q_state),
            ("_quality_state_dirty", bool(self.quality_state_dirty or self.quality_saved_ep_keys)),
            ("_quality_waiting_count", int(self.quality_waiting_count)),
            ("_quality_waiting_ep_keys", sorted(effective_waiting_eps)),
            ("_quality_saved_ep_keys", sorted(self.quality_saved_ep_keys)),
            ("_quality_upgrade_count", int(self.quality_upgrade_count)),
            ("_quality_upgraded_details", list(self.quality_upgraded_details)),
        ):
            setattr(tree, attr, val)
        self._set_stage("end")
        return tree


class DramaRunOrchestrator:
    """v2.66.0 统一追剧执行编排器：收口 6 个追剧执行入口并统一 `keep_runtime_tree=True`、后置联动与封禁链接修复。"""

    ENTRYPOINTS: tuple[str, ...] = (
        "run_single",
        "run_all",
        "stream_run_single",
        "stream_run_all",
        "scheduled_run",
        "run_once",
    )

    @staticmethod
    def run_task_unified(
        db: Any,
        task: Any,
        *,
        entrypoint: str = "run_single",
        keep_runtime_tree: bool = True,
        repair_banned_after: bool = True,
        **kwargs: Any,
    ) -> Any:
        from app.extensions.runtime.task_executor import TaskExecutor

        # 全部追剧入口（含“运行一次”/run_all/stream_run_all）统一强制 keep_runtime_tree=True 以支撑后置联动与进度回写
        eff_keep = True if str(getattr(task, "task_type", "") or "") == "drama" else bool(keep_runtime_tree)
        # 手动单任务显式点击（run_single / stream_run_single / run_once）放行 runweek 星期限制，自动定时调度仍严格遵守
        if "bypass_runweek" not in kwargs and str(entrypoint or "") in ("run_single", "stream_run_single", "run_once"):
            kwargs["bypass_runweek"] = True
        exe = TaskExecutor(db).run_task(
            task,
            keep_runtime_tree=eff_keep,
            repair_banned_after=repair_banned_after,
            **kwargs,
        )
        setattr(exe, "_orchestrator_entrypoint", str(entrypoint or "run_single"))
        return exe

    @staticmethod
    def repair_or_autoupdate_links(
        db: Any,
        *,
        task_ids: list[int] | None = None,
        actor: Any = None,
        source: str = "auto",
        respect_toggle: bool = True,
    ) -> dict[str, Any]:
        """合并 `drama_share_repair` 与 `drama_share_autoupdate` 的统一自动换链/修复入口。"""
        from app.services.drama_share_repair import repair_banned_drama_tasks

        return repair_banned_drama_tasks(
            db, task_ids=task_ids, audit_actor=actor, audit_source=source, respect_toggle=respect_toggle
        )
