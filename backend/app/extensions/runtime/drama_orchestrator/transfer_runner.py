"""v2.66.0: 追剧网盘适配器重试包装、目录列举/创建、容错转存与子目录递归同步。"""

from __future__ import annotations

import inspect
import logging
import os
import posixpath
import re
import time
from typing import Any, Callable, TypeVar

from natsort import natsorted
from treelib import Tree

from app.core.settings import settings
from app.extensions.runtime.drama_orchestrator.common import (
    DramaPlanItem,
    _get_fid,
    _get_fid_token,
    _get_name,
    _has_file_extension,
    _is_archive_name,
    _is_dir,
    _is_video_name,
    _normalize_name,
    _validate_code_status,
)
from app.extensions.runtime.retry_utils import RetryResult, retry_call, summarize_payload
from app.services.media_parser import extract_existing_dest_episodes

logger = logging.getLogger(__name__)
T = TypeVar("T")


class DramaTransferRunnerMixin:
    def _retry(
        self,
        *,
        action: str,
        fn: Callable[[], T],
        validate: Callable[[T], RetryResult] | None = None,
    ) -> T:
        return retry_call(
            action=action,
            fn=fn,
            validate=validate,
            attempts=int(getattr(settings, "drama_runtime_retry_max_attempts", 3) or 3),
            backoff_seconds=float(getattr(settings, "drama_runtime_retry_backoff_seconds", 1.0) or 1.0),
            max_backoff_seconds=float(getattr(settings, "drama_runtime_retry_max_backoff_seconds", 8.0) or 8.0),
            jitter_ratio=float(getattr(settings, "drama_runtime_retry_jitter_ratio", 0.2) or 0.2),
            emit=self._line,
            log=logger,
        )

    def _ls_dir(self, pdir_fid: str) -> dict[str, Any]:
        listing = self._retry(
            action="ls_dir",
            fn=lambda: self.adapter.ls_dir(pdir_fid, max_items=0) or {},
            validate=lambda r: _validate_code_status("ls_dir", r),
        )
        self._record_risk_files_from_payload(listing)
        return listing

    def _mkdir(self, savepath: str) -> dict[str, Any]:
        return self._retry(
            action="mkdir",
            fn=lambda: self.adapter.mkdir(savepath),
            validate=lambda r: _validate_code_status("mkdir", r),
        )

    def _query_task(self, job_id: str) -> dict[str, Any]:
        return self._retry(
            action="query_task",
            fn=lambda: self.adapter.query_task(str(job_id)) or {},
            validate=lambda r: _validate_code_status("query_task", r),
        )

    def _try_get_dir_fid(self, dir_path: str) -> str | None:
        fids = self._retry(action="get_fids", fn=lambda: self.adapter.get_fids([dir_path]) or [])
        for item in fids:
            if (item.get("file_path") or item.get("path")) == dir_path and item.get("fid"):
                return str(item["fid"])
        if fids and fids[0].get("fid"):
            return str(fids[0]["fid"])
        return None

    def _ensure_dest_dir_fid(self, savepath: str) -> str:
        existing = self._try_get_dir_fid(savepath)
        if existing:
            return existing
        response = self._mkdir(savepath)
        if not response:
            raise RuntimeError("创建目录失败")
        created = self._try_get_dir_fid(savepath)
        if created:
            return created
        raise RuntimeError("创建目录失败")

    def _create_dest_subdir_fid(self, relative_path: str) -> str | None:
        """在保存目录下创建（或获取）子目录 fid，用于首次转存时按规则过滤子目录内容"""
        savepath = str(self.task_data.get("savepath") or "").rstrip("/")
        relative = self._normalize_relative_dir(relative_path)
        raw_path = f"/{savepath}/{relative}" if relative else f"/{savepath}"
        full_path = re.sub(r"/{2,}", "/", raw_path).rstrip("/") or "/"
        try:
            return self._ensure_dest_dir_fid(full_path)
        except Exception as exc:
            self._line(f"FAIL: 创建目录失败 {full_path} err={str(exc).strip() or type(exc).__name__}")
            return None

    def _list_dest_names(self, dest_fid: str, ignore_extension: bool) -> set[str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        names: set[str] = set()
        for raw in raw_items:
            if _is_dir(raw):
                continue
            name = _get_name(raw)
            if not name:
                continue
            names.add(_normalize_name(name, ignore_extension))
        return names

    def _fetch_share_items(self, *, pwd_id: str, stoken: str, pdir_fid: str) -> list[dict[str, Any]]:
        def _validate(detail: dict[str, Any]) -> RetryResult:
            if not isinstance(detail, dict):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail invalid response: {summarize_payload(detail)}")
            status = detail.get("status")
            if status is not None and status not in (200, "200"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail status={status} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            code = detail.get("code")
            if code is not None and code not in (0, "0"):
                return RetryResult(value=detail, ok=False, error_message=f"get_detail code={code} message={detail.get('message') or ''} resp={summarize_payload(detail)}")
            data = detail.get("data")
            if not isinstance(data, dict) or data.get("list") is None:
                return RetryResult(value=detail, ok=False, error_message=f"get_detail missing list: {summarize_payload(detail)}")
            return RetryResult(value=detail, ok=True)

        detail = self._retry(action="get_detail", fn=lambda: self.adapter.get_detail(pwd_id, stoken, pdir_fid or ""), validate=_validate)
        self._record_risk_files_from_payload(detail)
        return (((detail or {}).get("data") or {}).get("list")) or []

    def _list_dest_dir_map(self, dest_fid: str) -> dict[str, str]:
        listing = self._ls_dir(dest_fid)
        raw_items = (((listing or {}).get("data") or {}).get("list")) or []
        result: dict[str, str] = {}
        for raw in raw_items:
            if not _is_dir(raw):
                continue
            name = _get_name(raw)
            fid = _get_fid(raw)
            if name and fid:
                result[name] = fid
        return result

    def _save_items(
        self,
        *,
        pwd_id: str,
        stoken: str,
        to_pdir_fid: str,
        items: list[dict[str, Any]],
        target_names: dict[str, str] | None = None,
    ) -> list[str]:
        plan: list[DramaPlanItem] = []
        all_dirs = True
        for raw in items:
            fid = str(_get_fid(raw)).strip()
            token = _get_fid_token(raw)
            name = _get_name(raw)
            if not _is_dir(raw):
                all_dirs = False
            if not fid:
                continue
            if not token:
                raise RuntimeError("分享列表缺少 fid_token，无法转存")
            target_name = str((target_names or {}).get(fid) or name)
            plan.append(
                DramaPlanItem(
                    fid=fid,
                    fid_token=str(token),
                    origin_name=str(name),
                    target_name=target_name,
                )
            )
        if not plan:
            return []
        saved_fids = self._save_with_saved_fids(
            pwd_id=pwd_id,
            stoken=stoken,
            dest_root_fid=to_pdir_fid,
            plan=plan,
            allow_empty_result=all_dirs,
        )
        self._remember_saved_history(saved_fids=saved_fids, plan=plan)
        return saved_fids

    def _save_items_tolerant(
        self,
        *,
        pwd_id: str,
        stoken: str,
        to_pdir_fid: str,
        items: list[dict[str, Any]],
        context: str,
        target_names: dict[str, str] | None = None,
    ) -> bool:
        """子目录同步中的容错转存：单项失败记日志并计数，不中断整个任务。"""
        self._last_saved_fids: list[str] = []
        try:
            self._last_saved_fids = (
                self._save_items(
                    pwd_id=pwd_id,
                    stoken=stoken,
                    to_pdir_fid=to_pdir_fid,
                    items=items,
                    target_names=target_names,
                )
                or []
            )
            return True
        except Exception as exc:
            self._subdir_sync_failures += 1
            self._line(f"FAIL: 转存失败 {context} err={str(exc).strip() or type(exc).__name__}")
            return False

    def _call_save_file(
        self,
        *,
        fid_list: list[str],
        fid_token_list: list[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: list[str],
    ) -> dict[str, Any]:
        try:
            params = inspect.signature(self.adapter.save_file).parameters
            if "file_names" in params:
                return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=file_names)
        except Exception as exc:
            logger.debug("drama_executor inspect save_file signature skipped: %s", exc)
        try:
            return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken, file_names=file_names)
        except TypeError:
            return self.adapter.save_file(fid_list, fid_token_list, to_pdir_fid, pwd_id, stoken)

    def _extract_saved_fids(
        self,
        *,
        save_file_return: dict[str, Any] | None,
        query_task_return: dict[str, Any] | None,
    ) -> tuple[list[str], str]:
        def _normalize_saved_fids(values: Any) -> list[str]:
            if not isinstance(values, list):
                return []
            return [str(x).strip() for x in values]

        data = (save_file_return or {}).get("data") or {}
        if data.get("_sync") and data.get("save_as_top_fids") is not None:
            fids = _normalize_saved_fids(data.get("save_as_top_fids"))
            return fids, "save_file.data.save_as_top_fids"

        drive_type = str(getattr(self.adapter, "DRIVE_TYPE", "") or "")
        qdata = (query_task_return or {}).get("data") or {}
        save_as = (qdata.get("save_as") or {}) if isinstance(qdata, dict) else {}
        if drive_type == "uc":
            if save_as.get("save_as_select_top_fids") is not None:
                fids = _normalize_saved_fids(save_as.get("save_as_select_top_fids"))
                return fids, "query_task.data.save_as.save_as_select_top_fids"
        if save_as.get("save_as_top_fids") is not None:
            fids = _normalize_saved_fids(save_as.get("save_as_top_fids"))
            return fids, "query_task.data.save_as.save_as_top_fids"
        return [], "missing"

    def _recover_saved_fids_from_dir(
        self,
        *,
        dest_fid: str,
        file_names: list[str],
    ) -> tuple[list[str], str]:
        align = getattr(self.adapter, "align_saved_fids_from_dir", None)
        if not callable(align) or not file_names:
            return [], "missing"
        try:
            aligned = align(
                str(dest_fid),
                file_names,
                before_items={},
                max_items=1000,
                timeout_seconds=8,
                interval_seconds=0.5,
                accept_partial_best=True,
            )
        except Exception:
            return [], "missing"
        if not isinstance(aligned, list):
            return [], "missing"
        return [str(x).strip() for x in aligned], "adapter.align_saved_fids_from_dir"

    def _save_with_saved_fids(
        self,
        *,
        pwd_id: str,
        stoken: str,
        dest_root_fid: str,
        plan: list[DramaPlanItem],
        allow_empty_result: bool = False,
    ) -> list[str]:
        fid_list = [item.fid for item in plan]
        fid_token_list = [item.fid_token or "" for item in plan]
        file_names = [item.origin_name for item in plan]
        if any(not token for token in fid_token_list):
            raise RuntimeError("分享列表缺少 fid_token，无法转存")

        drive_type = str(getattr(self.adapter, "DRIVE_TYPE", "") or "")
        actual_save_fid = str(dest_root_fid)
        share_folder_fid = None
        if drive_type == "uc" and hasattr(self.adapter, "get_or_create_share_folder") and hasattr(self.adapter, "move_files_to_target"):
            share_folder_fid = self.adapter.get_or_create_share_folder()
            if share_folder_fid:
                actual_save_fid = str(share_folder_fid)
                self._line("使用中转目录: 来自：分享")
            else:
                self._line("获取中转目录失败，直接转存到目标目录")

        saved_fids: list[str] = []
        err_msg: str | None = None
        quota_hit = False
        idx = 0
        while idx < len(fid_list):
            batch_start = idx
            batch_fids = fid_list[idx : idx + 100]
            batch_tokens = fid_token_list[idx : idx + 100]
            batch_names = file_names[idx : idx + 100]
            idx += 100

            save_ret = self._call_save_file(
                fid_list=batch_fids,
                fid_token_list=batch_tokens,
                to_pdir_fid=actual_save_fid,
                pwd_id=str(pwd_id),
                stoken=str(stoken),
                file_names=batch_names,
            ) or {}
            save_code = save_ret.get("code")
            if save_code is not None and str(save_code).strip() == "410004":
                # Q2: 410004 文件已存在，按静默成功处理
                self._line("提示: 夸克返回 410004（文件已存在），按已存在静默继续")
                recovered, _ = self._recover_saved_fids_from_dir(dest_fid=actual_save_fid, file_names=batch_names)
                saved_fids.extend(recovered or ["" for _ in batch_names])
                continue
            if (save_code not in (0, "0", None)) or (save_ret.get("status") not in (200, "200", None)):
                err_msg = str(save_ret.get("message") or "转存失败")
                if self._is_quota_or_space_error(save_ret, err_msg):
                    quota_hit = True
                    self.partial_reason = "quota_exhausted"
                    self.partial_message = err_msg
                    for rem in plan[batch_start:]:
                        label = str(rem.target_name or rem.origin_name or "").strip()
                        if label and label not in self.missing_episodes:
                            self.missing_episodes.append(label)
                    self._line(
                        f"WARN: 命中空间/配额限制（reason=quota_exhausted）：{err_msg}，"
                        f"停止重试并保留已转存文件，未转存 {len(plan) - batch_start} 项"
                    )
                break

            qret = None
            is_sync_save = bool((save_ret.get("data") or {}).get("_sync") or save_ret.get("_sync"))
            job_id = str(
                (save_ret.get("data") or {}).get("task_id")
                or (save_ret.get("data") or {}).get("taskId")
                or save_ret.get("task_id")
                or save_ret.get("taskId")
                or ""
            ).strip()
            if job_id and not is_sync_save:
                self._line(f"转存任务 id: {job_id}")
                qret = self._query_task(str(job_id))
                status = ((qret.get("data") or {}).get("status"))
                if status not in (2, "2", None):
                    err_msg = str((qret.get("data") or {}).get("message") or qret.get("message") or "转存任务失败")
                    if self._is_quota_or_space_error(qret, err_msg):
                        quota_hit = True
                        self.partial_reason = "quota_exhausted"
                        self.partial_message = err_msg
                        for rem in plan[batch_start:]:
                            label = str(rem.target_name or rem.origin_name or "").strip()
                            if label and label not in self.missing_episodes:
                                self.missing_episodes.append(label)
                        self._line(
                            f"WARN: 转存任务命中空间/配额限制（reason=quota_exhausted）：{err_msg}，"
                            f"停止重试并保留已转存文件，未转存 {len(plan) - batch_start} 项"
                        )
                    break

            batch_saved, source = self._extract_saved_fids(save_file_return=save_ret, query_task_return=qret)
            matched_saved = sum(1 for fid in batch_saved if str(fid or "").strip())
            if matched_saved < len(batch_names):
                recovered, recovered_source = self._recover_saved_fids_from_dir(dest_fid=actual_save_fid, file_names=batch_names)
                recovered_matched = sum(1 for fid in recovered if str(fid or "").strip())
                if recovered_matched > matched_saved:
                    batch_saved = recovered
                    source = recovered_source
                    matched_saved = recovered_matched
            if batch_saved:
                self._line(f"saved_fids: {matched_saved}/{len(batch_saved)}（来源={source}）")
            else:
                self._line(f"saved_fids: 0（来源={source}）")
            saved_fids.extend(batch_saved)

        if err_msg and not quota_hit:
            raise RuntimeError(err_msg)
        matched_total = sum(1 for fid in saved_fids if str(fid or "").strip())
        if matched_total <= 0:
            if quota_hit:
                return []
            if allow_empty_result:
                self._line("提示: 转存任务完成但未返回转存后 fid 列表，当前按目录转存兜底继续")
                return []
            raise RuntimeError("转存任务完成但未返回转存后 fid 列表")

        if share_folder_fid and drive_type == "uc":
            self._set_stage("move_files")
            self._section("移动到目标目录")
            move_fids = [fid for fid in saved_fids if str(fid or "").strip()]
            self._line(f"移动文件数: {len(move_fids)}")
            move_ret = self.adapter.move_files_to_target(move_fids, str(dest_root_fid)) or {}
            if move_ret.get("code") not in (0, "0", None):
                raise RuntimeError(str(move_ret.get("message") or "移动失败"))

        if len(saved_fids) != len(plan):
            self._line(f"提示: saved_fids={len(saved_fids)} 与计划数={len(plan)} 不一致，将仅对齐前 {min(len(saved_fids), len(plan))} 项")
        elif matched_total != len(plan):
            self._line(f"提示: 已识别转存结果 {matched_total}/{len(plan)}，未识别项将跳过按 fid 后处理")
        self.transfer_count += matched_total
        return saved_fids

    def _sync_share_dir(
        self,
        *,
        pwd_id: str,
        stoken: str,
        share_dir_fid: str,
        share_dir_name: str,
        dest_dir_fid: str | None,
        dest_dir_name: str,
        ignore_extension: bool,
        tree: Tree,
        parent_node: str,
        depth: int,
        dest_relative_path: str,
        file_pattern: re.Pattern[str] | None = None,
        subdir_pattern: re.Pattern[str] | None = None,
        dir_label: str | None = None,
        dir_node_id: str | None = None,
        bypass_library_dedup: bool = False,
        share_relative_path: str = "",
    ) -> None:
        if depth > 3:
            return
        cur_share_rel = str(share_relative_path or share_dir_name or "").strip("/")
        clean_share_title = str(getattr(self, "_share_title", "") or "").replace("\\", "/").replace("/", " ").strip()
        if clean_share_title:
            if not cur_share_rel:
                effective_share_parent = clean_share_title
            else:
                first_seg = cur_share_rel.split("/", 1)[0].strip()
                effective_share_parent = (
                    cur_share_rel
                    if first_seg.lower() == clean_share_title.lower()
                    else f"{clean_share_title}/{cur_share_rel}"
                )
        else:
            effective_share_parent = cur_share_rel
        share_ctx_hint = str(self.task_data.get("taskname") or "")
        # R2-132: 防止子目录全失败/网络卡死导致任务挂住 >10 分钟不落执行记录
        deadline_mono = getattr(self, "_run_deadline_mono", None)
        if deadline_mono is not None and time.monotonic() > float(deadline_mono):
            raise RuntimeError("子目录转存超时（已达单次执行上限），已提前中止并记录执行结果")
        if self._subdir_sync_failures >= 10 and self.transfer_count == 0:
            raise RuntimeError(f"子目录转存连续失败 {self._subdir_sync_failures} 项且 0 成功，已触发熔断中止")
        from app.services.library_episode_dedup import is_transfer_junk

        allow_archives = self._allow_archives_for_task()
        share_items = self._fetch_share_items(pwd_id=pwd_id, stoken=stoken, pdir_fid=share_dir_fid)
        dest_dir_map = self._list_dest_dir_map(dest_dir_fid) if dest_dir_fid else {}
        dest_file_names = self._list_dest_names(dest_dir_fid, ignore_extension) if dest_dir_fid else set()
        rename_cfg = self._build_subdir_rename_config()
        sibling_video_names, subdir_summary = self._build_dir_parse_summary(share_items, effective_share_parent)

        cur_dest_fid = dest_dir_fid
        cur_node_id = parent_node
        dir_node_attached = dir_node_id is None

        def _ensure_dir_node() -> str:
            nonlocal cur_node_id, dir_node_attached
            if not dir_node_attached and dir_node_id is not None:
                if not tree.contains(dir_node_id):
                    tree.create_node(dir_label or f"📁{dest_dir_name}", dir_node_id, parent=parent_node)
                cur_node_id = dir_node_id
                dir_node_attached = True
            return cur_node_id

        sorted_items = natsorted(share_items, key=lambda x: _get_name(x))
        dir_raws, staged_files = self._sync_share_dir_stage_items(
            sorted_items=sorted_items,
            share_dir_name=share_dir_name,
            effective_share_parent=effective_share_parent,
            share_ctx_hint=share_ctx_hint,
            dest_file_names=dest_file_names,
            ignore_extension=ignore_extension,
            allow_archives=allow_archives,
            file_pattern=file_pattern,
            rename_cfg=rename_cfg,
            sibling_video_names=sibling_video_names,
            subdir_summary=subdir_summary,
            bypass_library_dedup=bypass_library_dedup,
        )
        selected_files = self._select_best_quality_entries(
            staged_files,
            label_fn=lambda e: f"{share_dir_name}/{e['name']}",
        )
        cur_dest_fid = self._sync_share_dir_commit_files(
            selected_files=selected_files,
            pwd_id=pwd_id,
            stoken=stoken,
            share_dir_name=share_dir_name,
            effective_share_parent=effective_share_parent,
            share_ctx_hint=share_ctx_hint,
            cur_dest_fid=cur_dest_fid,
            dest_dir_name=dest_dir_name,
            dest_relative_path=dest_relative_path,
            dest_file_names=dest_file_names,
            ignore_extension=ignore_extension,
            tree=tree,
            ensure_dir_node=_ensure_dir_node,
        )

        for raw in dir_raws:
            name = _get_name(raw)
            fid = _get_fid(raw)
            if subdir_pattern and not subdir_pattern.search(name):
                self._line(f"跳过: 子目录未命中 update_subdir {share_dir_name}/{name}")
                continue
            existing_dest_fid = dest_dir_map.get(name)
            child_relative = self._join_relative_dir(dest_relative_path, name)
            child_node_id = f"dir-{'exist' if existing_dest_fid else 'new'}-{dest_dir_name}-{fid}"
            self._sync_share_dir(
                pwd_id=pwd_id,
                stoken=stoken,
                share_dir_fid=fid,
                share_dir_name=name,
                dest_dir_fid=existing_dest_fid,
                dest_dir_name=name,
                ignore_extension=ignore_extension,
                tree=tree,
                parent_node=cur_node_id if dir_node_attached else parent_node,
                depth=depth + 1,
                dest_relative_path=child_relative,
                file_pattern=file_pattern,
                subdir_pattern=subdir_pattern,
                dir_label=f"📁{name}",
                dir_node_id=child_node_id,
                bypass_library_dedup=bypass_library_dedup,
                share_relative_path=self._join_relative_dir(cur_share_rel, name),
            )


    def _sync_share_dir_commit_files(
        self,
        *,
        selected_files: list[dict[str, Any]],
        pwd_id: str,
        stoken: str,
        share_dir_name: str,
        effective_share_parent: str,
        share_ctx_hint: str,
        cur_dest_fid: str | None,
        dest_dir_name: str,
        dest_relative_path: str,
        dest_file_names: set[str],
        ignore_extension: bool,
        tree: Tree,
        ensure_dir_node: Any,
    ) -> str | None:
        handoff_rename = bool(self.task_data.get("_ingest_handoff_rename"))
        for entry in selected_files:
            raw = entry["raw"]
            name = entry["name"]
            fid = entry["fid"]
            target_name = entry["target_name"]
            q_decision = entry["q_decision"]
            is_upgrade_replace = bool(
                q_decision is not None
                and q_decision.action == "upgrade_replace"
                and q_decision.replace_target is not None
            )
            if _normalize_name(name, ignore_extension) in dest_file_names or (
                not is_upgrade_replace and _normalize_name(target_name, ignore_extension) in dest_file_names
            ):
                continue
            if not self._commit_quality_decision(
                q_decision,
                origin_name=name,
                file_size=raw.get("size"),
                context_label=f"{share_dir_name}/{name}",
                parent_path=effective_share_parent,
                context_hint=share_ctx_hint,
            ):
                continue
            if self.partial_reason == "quota_exhausted":
                label = str(target_name or name or "").strip()
                if label and label not in self.missing_episodes:
                    self.missing_episodes.append(label)
                continue
            if not cur_dest_fid:
                cur_dest_fid = self._create_dest_subdir_fid(dest_relative_path)
                if not cur_dest_fid:
                    self._subdir_sync_failures += 1
                    self._line(f"FAIL: 目标子目录创建失败，跳过转存 {share_dir_name}/{name}")
                    continue
            self._mark_changed_dir(dest_relative_path)
            if not self._save_items_tolerant(
                pwd_id=pwd_id,
                stoken=stoken,
                to_pdir_fid=cur_dest_fid,
                items=[raw],
                context=f"{share_dir_name}/{name}",
                target_names={fid: target_name},
            ):
                continue
            if self.partial_reason == "quota_exhausted":
                continue
            if q_decision is not None and q_decision.ep_key:
                self._record_quality_saved_episode(
                    q_decision.ep_key,
                    was_fallback=(q_decision.action == "save_wait_fallback"),
                )
            saved_fid = str(self._last_saved_fids[0] or "").strip() if getattr(self, "_last_saved_fids", None) else ""
            final_name = name
            deferred_collision = bool(
                is_upgrade_replace
                and target_name != name
                and self._would_collide_with_replace_target(
                    target_name=target_name,
                    dest_relative_path=dest_relative_path,
                    replace_target=q_decision.replace_target,
                )
            )
            if not handoff_rename and not deferred_collision and target_name != name and saved_fid:
                if self._rename_one(fid=saved_fid, origin=name, target=target_name):
                    if self._last_renamed_fid:
                        saved_fid = self._last_renamed_fid
                    final_name = target_name
                    self._line(f"重命名: {name} → {target_name}")
            if is_upgrade_replace and saved_fid:
                new_file_size = int(self._coerce_quality_file_size(raw.get("size")) or 0)
                old_deleted, saved_fid = self._handle_post_save_upgrade_replace(
                    saved_fid=saved_fid,
                    final_name=final_name,
                    dest_relative_path=dest_relative_path,
                    ep_key=str(q_decision.ep_key or ""),
                    new_quality_label=str(q_decision.quality.label if q_decision.quality else "unknown"),
                    replace_target=q_decision.replace_target,
                    planned_target_name=target_name,
                    file_size=new_file_size,
                )
                if not handoff_rename and deferred_collision and old_deleted and saved_fid:
                    if self._rename_one(fid=saved_fid, origin=name, target=target_name):
                        if self._last_renamed_fid:
                            saved_fid = self._last_renamed_fid
                        final_name = target_name
                        self._line(f"重命名: {name} → {target_name}")
                        self._finalize_pending_upgrade_strm_sync(
                            final_fid=saved_fid,
                            final_name=final_name,
                            dest_relative_path=dest_relative_path,
                            file_size=new_file_size,
                        )
                    else:
                        self._cleanup_upgrade_strm_after_rename_failure()
                elif old_deleted and saved_fid:
                    self._finalize_pending_upgrade_strm_sync(
                        final_fid=saved_fid,
                        final_name=final_name,
                        dest_relative_path=dest_relative_path,
                        file_size=new_file_size,
                    )
            # v2.66.0: 重命名落地后回写最终文件名与规范 (season, ep) 至 transferred_history
            self._record_final_history_entry(
                origin_name=name,
                final_name=final_name,
                fid=saved_fid,
                relative_dir=dest_relative_path,
            )
            dest_file_names.add(_normalize_name(final_name, ignore_extension))
            self._line(f"转存: {share_dir_name}/{name}" + (f" → {final_name}" if final_name != name else ""))
            target_parent = ensure_dir_node()
            node_data = {
                "fid": saved_fid,
                "pdir_fid": str(cur_dest_fid or ""),
                "file_name": name,
                "file_name_re": final_name,
                "is_dir": False,
                "relative_dir": dest_relative_path,
            }
            tree.create_node(
                f"{name} -> {final_name}",
                f"file-{dest_dir_name or 'root'}-{fid}",
                parent=target_parent,
                data=node_data,
            )
        return cur_dest_fid
