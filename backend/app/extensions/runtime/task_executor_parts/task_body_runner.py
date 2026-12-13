"""v2.66.0: TaskExecutor 主执行流、账号容灾重试、后置插件/快照/进度索引与异常收尾。"""

from __future__ import annotations

import json
import logging
import re
import traceback
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.drama_executor import SkipTask
from app.extensions.runtime.execution_log import ExecutionLog
from app.extensions.runtime.plugin_hooks import PluginHookRunner, plugin_key_from_definition
from app.extensions.runtime.plugin_loader import sync_plugin_definitions
from app.extensions.runtime.plugin_registry import PluginRegistry
from app.extensions.runtime.task_executor_parts.drama_links_runner import SHARE_LINK_STAGES
from app.extensions.runtime.task_executor_parts.history_and_state import (
    ExecutionPayload,
    _plugin_meta_value,
    _truncate,
)
from app.models.drive_account import DriveAccount
from app.models.task import Task
from app.models.task_execution import TaskExecution
from app.services import audit
from app.services.drama_share_autoupdate import is_115_auto_update_task, resolve_drama_shareurl_update

logger = logging.getLogger(__name__)


def _te_mod():
    from app.extensions.runtime import task_executor

    return task_executor


class TaskBodyRunnerMixin:
    def _run_transfer_with_adapter_core(
        self,
        *,
        active_adapter: Any,
        task: Task,
        task_data: dict[str, Any],
        log: ExecutionLog,
        persist_execution: bool,
        quality_now_utc: datetime,
    ) -> tuple[str, Any]:
        if not getattr(active_adapter, 'is_active', False):
            active_adapter.init()
        active_acc_name = str(
            getattr(active_adapter, "account_name", None)
            or task_data.get("account_name")
            or ""
        ).strip()
        active_drive_type = str(getattr(active_adapter, "DRIVE_TYPE", "") or "").strip().lower()
        if active_drive_type == "189":
            active_drive_type = "cloud189"
        if not active_drive_type:
            raw_share = str(task_data.get("shareurl") or "").strip()
            if raw_share:
                detected_dt = str(AdapterRegistry.detect_drive_type(raw_share) or "").strip().lower()
                active_drive_type = "cloud189" if detected_dt == "189" else detected_dt
        active_acc_id: int | None = None

        def _resolve_runtime_account(db: Session) -> tuple[int | None, str, str]:
            from app.services.drive_accounts import account_sort_key

            if active_acc_name:
                if active_drive_type:
                    row = db.execute(
                        select(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type).where(
                            DriveAccount.name == active_acc_name,
                            DriveAccount.drive_type == active_drive_type,
                        )
                    ).first()
                    if row is not None:
                        return int(row[0]), str(row[1] or active_acc_name).strip(), str(row[2] or active_drive_type).strip().lower()
                row = db.execute(
                    select(DriveAccount.id, DriveAccount.name, DriveAccount.drive_type).where(
                        DriveAccount.name == active_acc_name
                    )
                ).first()
                if row is not None:
                    return int(row[0]), str(row[1] or active_acc_name).strip(), str(row[2] or active_drive_type).strip().lower()
            if active_drive_type:
                candidates = (
                    db.execute(
                        select(DriveAccount).where(
                            DriveAccount.drive_type == active_drive_type,
                            DriveAccount.enabled.is_(True),
                        )
                    )
                    .scalars()
                    .all()
                )
                if candidates:
                    candidates.sort(key=account_sort_key)
                    chosen = candidates[0]
                    return (
                        int(chosen.id),
                        str(chosen.name or active_acc_name).strip(),
                        str(chosen.drive_type or active_drive_type).strip().lower(),
                    )
            return None, active_acc_name, active_drive_type

        try:
            active_acc_id, active_acc_name, active_drive_type = self._read_with_session(_resolve_runtime_account)
        except Exception as acc_id_exc:
            logger.debug("task_executor resolve runtime account id skipped acc=%s: %s", active_acc_name, acc_id_exc)
        task_data["_runtime_account_id"] = active_acc_id
        task_data["_runtime_account_name"] = active_acc_name
        task_data["_runtime_drive_type"] = active_drive_type
        log.line(f"OK: 账户 '{getattr(active_adapter, 'nickname', '')}' ({getattr(active_adapter, 'DRIVE_TYPE', '')}) 已就绪")
        # R2-20: 无论 task_type 为 drama 还是 generic（兼容旧任务与 API/脚本建任务），
        # 均走真实转存链路，不再落入仅做 get_detail() 建树的空转分支。
        tt_norm = str(task_data.get("task_type") or "drama").strip().lower()
        if tt_norm in ("drama", "generic", ""):
            log.set_stage("execute_drama" if tt_norm == "drama" else "execute_generic")
            log.section("转存任务")
            res_tree = self._execute_drama_all_links(
                task=task,
                task_data=task_data,
                adapter=active_adapter,
                log=log,
                persist_execution=persist_execution,
            )
            self._persist_transferred_history(task=task, tree=res_tree)
            self._sync_drama_progress_index_from_tree(task=task, tree=res_tree, account_id=active_acc_id)
            if persist_execution:
                self._persist_quality_state(task=task, tree=res_tree, now_utc=quality_now_utc)
        else:
            log.set_stage("execute_generic")
            log.section("转存任务")
            res_tree = self._execute_with_adapter(active_adapter, task_data)
        return tt_norm, res_tree

    def _run_post_transfer_plugins_and_snapshot(
        self,
        *,
        task: Task,
        task_id: int,
        task_data: dict[str, Any],
        task_type_norm: str,
        tree: Any,
        adapter: Any,
        account_manager: Any,
        plugins: list[Any],
        is_drama_task: bool,
        should_defer_plugins: bool,
        should_run_drama_plugins: bool,
        defer_plugins: bool,
        keep_runtime_tree: bool,
        persist_execution: bool,
        selected_account_name: str,
        log: ExecutionLog,
    ) -> tuple[bool, int | None]:
        snapshot_row_id: int | None = None
        has_new_files = True
        default_adapter = account_manager.get_default_adapter() if account_manager is not None else None
        if task_type_norm in ("drama", "generic", ""):
            transfer_count = None
            if hasattr(tree, "_transfer_count"):
                try:
                    transfer_count = int(getattr(tree, "_transfer_count") or 0)
                except Exception as exc:
                    logger.debug("read tree._transfer_count fallback: %s", exc)
                    transfer_count = 0
            if transfer_count is None:
                try:
                    transfer_count = int(getattr(tree, "size", lambda: 0)() > 1)
                except Exception as exc:
                    logger.debug("read tree.size fallback: %s", exc)
                    transfer_count = 0
            has_new_files = bool(transfer_count)
        if keep_runtime_tree:
            setattr(task, "_runtime_tree", tree)
        setattr(task, "_runtime_task_data", task_data)
        setattr(task, "_runtime_adapter", adapter)
        setattr(task, "_runtime_has_new_files", has_new_files)

        task_data, plugins = self._run_post_transfer_unarchive_and_plugins(
            task_id=task_id,
            task_data=task_data,
            tree=tree,
            adapter=adapter,
            default_adapter=default_adapter,
            plugins=plugins,
            is_drama_task=is_drama_task,
            should_run_drama_plugins=should_run_drama_plugins,
            defer_plugins=defer_plugins,
            has_new_files=has_new_files,
            log=log,
        )
        if str(task_data.get("task_type") or "") == "drama" and self._read_with_session(
            lambda db: is_115_auto_update_task(db, db.get(Task, task_id), respect_toggle=True) if db.get(Task, task_id) is not None else False
        ):
            log.set_stage("shareurl_autoupdate_after")
            log.section("自动换链")
            try:
                update_result = self._write_with_session(
                    lambda db: resolve_drama_shareurl_update(db, db.get(Task, task_id), respect_toggle=True)
                    if db.get(Task, task_id) is not None
                    else {"updated": False, "checked": False, "reason": "任务不存在"}
                )
                if bool(update_result.get("updated")):
                    season = update_result.get("season")
                    episode = update_result.get("episode")
                    se = ""
                    if season is not None and episode is not None:
                        se = f" S{int(season):02d}E{int(episode):02d}"
                    log.line(
                        "OK: 自动换链成功"
                        f"{se} old={str(update_result.get('old_shareurl') or '').strip()}"
                        f" new={str(update_result.get('new_shareurl') or '').strip()}"
                    )
                elif bool(update_result.get("checked")):
                    reason = str(update_result.get("reason") or "未找到更高集数链接")
                    detail = update_result.get("reason_detail")
                    if isinstance(detail, dict) and detail:
                        log.line(f"跳过: {reason}")
                    else:
                        log.line(f"跳过: {reason}")
                else:
                    log.line(f"跳过: {str(update_result.get('reason') or '当前任务不满足自动换链条件')}")
            except Exception as exc:
                logger.warning(
                    "任务执行后自动换链失败 task_id=%s task_uid=%s err=%s",
                    task_id,
                    str(getattr(task, "task_uid", "") or ""),
                    str(exc),
                )
                log.line(f"WARN: 自动换链失败 err={str(exc).strip() or type(exc).__name__}")
        if persist_execution and task_id > 0:
            try:
                snapshot_row_id = self._capture_snapshot_outside_main_session(
                    task=task,
                    task_data=task_data,
                    adapter=adapter,
                    log=log,
                )
            except Exception:
                snapshot_row_id = None
        if has_new_files:
            try:
                self._trigger_targeted_lsdir_refresh(
                    task=task,
                    task_data=task_data,
                    adapter=adapter,
                    tree=tree,
                    log=log,
                )
            except Exception as exc:
                logger.warning(
                    "任务执行后触发 ls_dir 缓存增量刷新失败 task_id=%s task_uid=%s err=%s",
                    task_id,
                    str(getattr(task, "task_uid", "") or ""),
                    str(exc),
                )
                log.line(f"WARN: ls_dir 缓存增量刷新触发失败 err={str(exc).strip() or type(exc).__name__}")
        return has_new_files, snapshot_row_id

    def _run_post_transfer_unarchive_and_plugins(
        self,
        *,
        task_id: int,
        task_data: dict[str, Any],
        tree: Any,
        adapter: Any,
        default_adapter: Any,
        plugins: list[Any],
        is_drama_task: bool,
        should_run_drama_plugins: bool,
        defer_plugins: bool,
        has_new_files: bool,
        log: ExecutionLog,
    ) -> tuple[dict[str, Any], list[Any]]:
        addition_cfg = task_data.get("addition") if isinstance(task_data.get("addition"), dict) else {}
        unarchive_cfg = addition_cfg.get("auto_unarchive") if isinstance(addition_cfg.get("auto_unarchive"), dict) else {}
        extra_cfg = task_data.get("extra") if isinstance(task_data.get("extra"), dict) else {}
        if has_new_files and (bool(unarchive_cfg.get("enable")) or bool(extra_cfg.get("auto_unzip"))):
            log.set_stage("auto_unarchive")
            log.section("自动云解压")
            try:
                from app.extensions.plugins.auto_unarchive import Auto_unarchive

                unarchiver = Auto_unarchive(global_enable=False, max_concurrent=3)
                task_data = unarchiver.run(task_data, account=adapter, tree=tree, emit_line=log.line) or task_data
            except Exception as unarchive_exc:
                logger.warning("任务自动云解压失败 task_id=%s err=%s", task_id, unarchive_exc)
                log.line(f"WARN: 自动云解压失败 err={str(unarchive_exc).strip() or type(unarchive_exc).__name__}")

        if defer_plugins:
            return task_data, plugins
        if is_drama_task and should_run_drama_plugins:
            if not has_new_files:
                log.set_stage("plugin_run")
                log.section("插件执行")
                log.line("跳过: 本次无新增文件")
                return task_data, plugins
            log.set_stage("load_plugins")
            plugins = self._write_with_session(lambda db: PluginRegistry(db).load_active_plugins())
        elif is_drama_task:
            return task_data, plugins

        log.set_stage("plugin_run")
        log.section("插件执行")
        if not plugins:
            log.line("无可执行插件")
        else:
            for item in plugins:
                definition = item.get("definition")
                instance = item.get("instance")
                key = plugin_key_from_definition(definition)
                if not bool(getattr(instance, "is_active", False)):
                    if is_drama_task:
                        log.line(f"SKIP: {key}（is_active=false）")
                    continue
                if not hasattr(instance, "run"):
                    log.line(f"SKIP: {key}（缺少 run）")
                    continue
                log.line(f"RUN: {key}")
        task_data = PluginHookRunner.run(plugins, task_data, adapter, tree, emit_line=log.line)
        log.set_stage("plugin_task_after")
        log.section("插件收尾")
        log.line("说明: task_after 为可选钩子，缺少 task_after 不影响插件在“插件执行(run)”阶段运行。")
        for item in plugins or []:
            definition = item.get("definition")
            instance = item.get("instance")
            key = plugin_key_from_definition(definition)
            if not bool(getattr(instance, "is_active", False)):
                if is_drama_task:
                    log.line(f"SKIP: {key}（is_active=false）")
                continue
            if not hasattr(instance, "task_after"):
                log.line(f"INFO: {key}（无 task_after）")
                continue
            log.line(f"RUN: {key}（task_after）")
        PluginHookRunner.task_after(plugins, [task_data], default_adapter or adapter, emit_line=log.line)
        return task_data, plugins



    def _run_transfer_with_account_failover(
        self,
        *,
        task: Task,
        task_data: dict[str, Any],
        adapter: Any,
        selected_account_name: str,
        account_manager: Any,
        log: ExecutionLog,
        persist_execution: bool,
        quality_now_utc: datetime,
    ) -> tuple[str, Any, Any, str]:
        from app.services import account_selector

        try:
            with account_selector.acquire_inflight(selected_account_name):
                task_type_norm, tree = self._run_transfer_with_adapter_core(
                    active_adapter=adapter,
                    task=task,
                    task_data=task_data,
                    log=log,
                    persist_execution=persist_execution,
                    quality_now_utc=quality_now_utc,
                )
            account_selector.record_outcome(selected_account_name, ok=True)
            return task_type_norm, tree, adapter, selected_account_name
        except Exception as first_exc:
            err_kind = account_selector.is_account_level_error(first_exc)
            if not err_kind or isinstance(first_exc, SkipTask):
                raise
            account_selector.record_outcome(selected_account_name, ok=False, error_kind=err_kind)
            backup_adapter = None
            try:
                backup_adapter = account_manager.get_adapter_for_task(
                    task_data,
                    exclude={selected_account_name} if selected_account_name else None,
                )
            except TypeError:
                backup_adapter = None
            backup_name = str(getattr(backup_adapter, "account_name", None) or getattr(backup_adapter, "nickname", "") or "").strip() if backup_adapter is not None else ""
            if backup_adapter is None or (backup_name and backup_name == selected_account_name):
                raise
            log.line(f"FAILOVER: 账号 '{selected_account_name}' 出现账号级异常（{err_kind}），自动切换备用账号 '{backup_name}' 重试一次")
            adapter = backup_adapter
            selected_account_name = backup_name
            try:
                with account_selector.acquire_inflight(selected_account_name):
                    task_type_norm, tree = self._run_transfer_with_adapter_core(
                        active_adapter=adapter,
                        task=task,
                        task_data=task_data,
                        log=log,
                        persist_execution=persist_execution,
                        quality_now_utc=quality_now_utc,
                    )
                account_selector.record_outcome(selected_account_name, ok=True)
                return task_type_norm, tree, adapter, selected_account_name
            except Exception as second_exc:
                err_kind2 = account_selector.is_account_level_error(second_exc)
                if err_kind2 and not isinstance(second_exc, SkipTask):
                    account_selector.record_outcome(selected_account_name, ok=False, error_kind=err_kind2)
                raise

    def _run_task_body(
        self,
        task: Task,
        *,
        account_manager: Any = None,
        init_account_for_task: bool = True,
        log: ExecutionLog | None = None,
        persist_execution: bool = True,
        defer_plugins: bool = False,
        allow_drama_plugins: bool = False,
        keep_runtime_tree: bool = False,
        repair_banned_after: bool = False,
        force_bypass_quality_wait: bool = False, quality_now_utc: datetime | None = None, bypass_runweek: bool = False,
        audit_enabled: bool = True,
        audit_actor: object | None = None,
        audit_source: str = audit.SOURCE_AUTO,
        audit_ip: str | None = None,
    ) -> TaskExecution:
        log = log or ExecutionLog()
        log.set_stage("init")
        log.section("程序开始")
        log.line(f"执行时间: {log.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
        log.line(f"任务名称: {task.taskname}")
        log.line(f"分享链接: {task.shareurl}")
        log.line(f"保存路径: {task.savepath}")
        log.line("")

        if not defer_plugins:
            try:
                self._write_with_session(sync_plugin_definitions)
            except Exception as exc:
                logger.warning("同步插件定义失败，将继续使用数据库已有插件配置: %s", exc)
        external_manager = account_manager is not None
        if account_manager is None:
            if self.db is not None:
                account_manager = _te_mod().DatabaseAccountManager(self.db)
            else:
                account_manager = self._read_with_session(
                    lambda db: _te_mod().DatabaseAccountManager(db)
                )
        quality_now_utc = quality_now_utc or datetime.now(timezone.utc)
        task_data, extra_cfg, preloaded_quality_policy, preloaded_tmdb_genres = self._prepare_task_data_and_rules(
            task=task,
            log=log,
            quality_now_utc=quality_now_utc,
        )
        _zero_backfilled, early_exec = self._prepare_task_tmdb_and_ownership(
            task=task,
            task_data=task_data,
            extra_cfg=extra_cfg,
            preloaded_quality_policy=preloaded_quality_policy,
            preloaded_tmdb_genres=preloaded_tmdb_genres,
            account_manager=account_manager,
            init_account_for_task=init_account_for_task,
            log=log,
            persist_execution=persist_execution,
            keep_runtime_tree=keep_runtime_tree,
            quality_now_utc=quality_now_utc, force_bypass_quality_wait=force_bypass_quality_wait, bypass_runweek=bypass_runweek,
        )
        if early_exec is not None:
            return early_exec

        adapter, plugins, is_drama_task, should_defer_plugins, should_run_drama_plugins, started_at, no_adapter_exec = (
            self._prepare_plugins_and_adapter(
                task=task,
                task_data=task_data,
                account_manager=account_manager,
                external_manager=external_manager,
                defer_plugins=defer_plugins,
                allow_drama_plugins=allow_drama_plugins,
                log=log,
                persist_execution=persist_execution,
            )
        )
        if no_adapter_exec is not None:
            return no_adapter_exec

        from app.services import account_selector

        task_id = int(getattr(task, "id", 0) or 0)
        snapshot_row_id: int | None = None
        selected_account_name = str(getattr(adapter, "account_name", None) or getattr(adapter, "nickname", "") or "").strip()
        try:
            if getattr(task, "shareurl_ban", None):
                log.set_stage("shareurl_ban")
                log.section("任务封禁")
                log.line(f"跳过: {str(getattr(task, 'shareurl_ban', '') or '').strip()}")
                raise SkipTask(f"分享链接异常已封禁：{str(getattr(task, 'shareurl_ban', '') or '').strip()}")
            log.set_stage("validate_account")
            log.section("验证账户")
            task_type_norm, tree, adapter, selected_account_name = self._run_transfer_with_account_failover(
                task=task,
                task_data=task_data,
                adapter=adapter,
                selected_account_name=selected_account_name,
                account_manager=account_manager,
                log=log,
                persist_execution=persist_execution,
                quality_now_utc=quality_now_utc,
            )
            has_new_files, snapshot_row_id = self._run_post_transfer_plugins_and_snapshot(
                task=task,
                task_id=task_id,
                task_data=task_data,
                task_type_norm=task_type_norm,
                tree=tree,
                adapter=adapter,
                account_manager=account_manager,
                plugins=plugins,
                is_drama_task=is_drama_task,
                should_defer_plugins=should_defer_plugins,
                should_run_drama_plugins=should_run_drama_plugins,
                defer_plugins=defer_plugins,
                keep_runtime_tree=keep_runtime_tree,
                persist_execution=persist_execution,
                selected_account_name=selected_account_name,
                log=log,
            )
            payload = self._build_success_summary_and_status(
                task=task,
                task_id=task_id,
                tree=tree,
                adapter=adapter,
                plugins=plugins,
                has_new_files=has_new_files,
                log=log,
            )
        except Exception as exc:
            payload = self._handle_task_body_exception(
                exc=exc,
                task=task,
                task_id=task_id,
                task_data=task_data,
                adapter=adapter,
                plugins=plugins,
                persist_execution=persist_execution,
                log=log,
                repair_banned_after=repair_banned_after,
                audit_enabled=audit_enabled,
                audit_actor=audit_actor,
                audit_source=audit_source,
                audit_ip=audit_ip,
            )
        execution = TaskExecution(
            task_id=task_id,
            status=payload.status,
            started_at=started_at,
            finished_at=datetime.now(timezone.utc).replace(tzinfo=None),
            tree_summary=payload.tree_summary,
            message=payload.message,
            stage=payload.stage,
            run_log=payload.run_log,
            adapter_snapshot=json.dumps(payload.adapter_snapshot, ensure_ascii=False),
            plugins_snapshot=json.dumps(payload.plugins_snapshot, ensure_ascii=False),
        )
        if not persist_execution:
            execution.id = 0
            setattr(execution, "_has_new_files", bool(getattr(task, "_runtime_has_new_files", False)))
            if keep_runtime_tree:
                setattr(execution, "_runtime_tree", getattr(task, "_runtime_tree", None))
            setattr(execution, "_runtime_task_data", getattr(task, "_runtime_task_data", None))
            setattr(execution, "_runtime_adapter", getattr(task, "_runtime_adapter", None))
            self._attach_link_runtime_meta(execution, task)
            return execution
        runtime_tree = getattr(task, "_runtime_tree", None)
        transferred_entries = getattr(runtime_tree, "_transferred_history_entries", None) if runtime_tree is not None else None
        self._persist_execution_detached(
            execution,
            transferred_entries=transferred_entries if isinstance(transferred_entries, list) else None,
        )
        setattr(execution, "_snapshot_row_id", snapshot_row_id)
        setattr(execution, "_has_new_files", bool(getattr(task, "_runtime_has_new_files", False)))
        if keep_runtime_tree:
            setattr(execution, "_runtime_tree", getattr(task, "_runtime_tree", None))
        setattr(execution, "_runtime_task_data", getattr(task, "_runtime_task_data", None))
        setattr(execution, "_runtime_adapter", getattr(task, "_runtime_adapter", None))
        self._attach_link_runtime_meta(execution, task)
        return execution
