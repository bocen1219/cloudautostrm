"""v3.3.1 (WP-B.1 / P1-1): 整理中心 8 条长 I/O 路由真三段式短会话执行器（外网/网盘 I/O 期间 active_conns == 0）。"""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import posixpath
import re
import shutil
import time
from types import SimpleNamespace
from typing import Any

from sqlalchemy import delete, or_, select

from app.core.errors import ApiError, bad_request, not_found
from app.core.net_safety import humanize_adapter_error, validate_local_organize_path
from app.core.path_utils import escape_like
from app.db.session import SessionLocal
from app.models.drive_account import DriveAccount
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache
from app.models.execution_logs_v2 import TaskExecutionFile
from app.models.monitor_file_record import MonitorFileRecord
from app.models.monitor_organize_run import MonitorOrganizePlanItem
from app.models.operation_log import OperationLog
from app.models.strm_scrape import StrmScrapeItem
from app.services import (
    audit,
    core_client,
    delete_protection,
    drive_trash,
    file_manager,
    manual_organize_ops,
    manual_rollback_helper,
    media_sync_hooks,
    operation_logs,
    organize_records,
    tmdb_cache,
)
from app.extensions.runtime.drive_op import PRIORITY_INTERACTIVE, drive_op_priority
from app.services.account_write_coordinator import acquire_account_write, normalize_account_key
from app.services.lsdir_engine.profiles import get_drive_scan_profile
from app.services.media_parser.types import VIDEO_EXTS
from app.services.media_post import nfo as nfo_service
from app.services.monitor_organize import applier, identify, identify_words, learned_aliases
from app.services.storage_mutation_bus import emit_simple_mutation
from app.services.strm_scrape import scraper as strm_scraper

logger = logging.getLogger(__name__)


def _write_audit_short(
    *,
    actor_user_id: int | None,
    action: str,
    target_type: str,
    target_id: str,
    ip: str | None,
    user_agent: str | None,
    success: bool,
) -> None:
    with SessionLocal() as db:
        audit.write_audit_log(
            db,
            actor_user_id=actor_user_id,
            action=action,
            target_type=target_type,
            target_id=target_id[:120],
            ip=ip,
            user_agent=user_agent,
            success=success,
        )
        db.commit()


# ---------------------------------------------------------------------------
# 1. 文件搜索 / 建目录 / 重命名（三段式短会话）
# ---------------------------------------------------------------------------
def search_storage_files_short_session(
    *,
    source_key: str,
    path: str = "",
    q: str = "",
    case_sensitive: bool = False,
    cloud_live: bool = False,
) -> dict[str, Any]:
    """三段式短会话搜索：Phase 1 短读源与适配器并关会话 → 无 DB 跑云端直搜 → 失败时短读缓存回退。"""
    query = str(q or "").strip()
    if not query:
        return {"items": [], "mode": "empty", "cloud_search_supported": True, "message": ""}
    if not cloud_live:
        with SessionLocal() as db:
            return file_manager.search_storage_files(
                db, source_key=source_key, path=path, q=query, case_sensitive=case_sensitive, cloud_live=False
            )

    with SessionLocal() as db:
        src = file_manager._resolve_source(db, source_key)
        if src["storage_kind"] != "cloud":
            return file_manager.search_storage_files(
                db, source_key=source_key, path=path, q=query, case_sensitive=case_sensitive, cloud_live=False
            )
        acc = db.get(DriveAccount, int(src["account_id"]))
        if acc is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
        acc_id, acc_name, acc_dt = int(acc.id), str(acc.name or ""), str(acc.drive_type or "")
        adapter, _ = file_manager.resolve_write_adapter(db, acc_name, prefer_drive_type=acc_dt)
        prof = get_drive_scan_profile(acc_dt)

    # Phase 1.5: DB 已释放（active_conns == 0），安全校验冷却并调用网盘原生搜索
    if len(query.replace("*", "").replace("?", "")) < 2:
        raise bad_request("VALIDATION_ERROR", "云端实时搜索至少需要输入 2 个有效字符，避免触发网盘风控")
    search_cooldown_sec = max(2.0, float(prof.browse_search_cooldown_sec or file_manager._CLOUD_SEARCH_COOLDOWN_SEC))
    now_mono = time.monotonic()
    with file_manager._CLOUD_SEARCH_LOCK:
        last_t = file_manager._LAST_CLOUD_SEARCH_AT.get(acc_id, 0.0)
        if now_mono - last_t < search_cooldown_sec:
            wait_s = int(search_cooldown_sec - (now_mono - last_t)) + 1
            raise bad_request(
                "FILE_MANAGER_SEARCH_COOLDOWN",
                f"{prof.display_name}云端搜索冷却中，请 {wait_s} 秒后再试（本地缓存搜索无冷却）",
            )
        file_manager._LAST_CLOUD_SEARCH_AT[acc_id] = now_mono

    search_fn = getattr(adapter, "search_files", None) or getattr(adapter, "search", None)
    if callable(search_fn):
        try:
            with drive_op_priority(PRIORITY_INTERACTIVE):
                raw_resp = search_fn(query) or {}
            raw_list = (
                ((raw_resp.get("data") or {}).get("list") or [])
                if isinstance(raw_resp, dict)
                else (raw_resp if isinstance(raw_resp, list) else [])
            )
            live_hits = [
                {
                    "fid": file_manager._pick_fid(e),
                    "name": file_manager._pick_name(e),
                    "path": str(e.get("full_path") or e.get("path") or f"/{file_manager._pick_name(e)}"),
                    "is_dir": file_manager._bool_is_dir(e),
                    "size": file_manager._pick_size(e) or 0,
                    "updated_at": file_manager._to_utc_iso(file_manager._extract_entry_remote_dt(e)),
                    "from_cache": False,
                }
                for e in raw_list
                if isinstance(e, dict) and file_manager._pick_name(e)
            ]
            return {
                "items": live_hits[:200],
                "mode": "cloud_live",
                "cloud_search_supported": True,
                "message": f"云端单次原生搜索命中 {len(live_hits)} 项",
            }
        except Exception as exc:
            logger.warning("file_manager cloud live search fallback to cache acc=%s err=%s", acc_name, exc)

    # Phase 2: 原生搜不可用或失败时开短读会话回退本地目录缓存
    with SessionLocal() as db:
        res = file_manager.search_storage_files(
            db, source_key=source_key, path=path, q=query, case_sensitive=case_sensitive, cloud_live=False
        )
    res["cloud_search_supported"] = False
    res["message"] = f"当前网盘不支持原生云端搜，已从本地缓存检索命中 {len(res.get('items') or [])} 项（0 风控）"
    return res


def mkdir_in_storage_short_session(
    *,
    source_key: str,
    parent_path: str,
    name: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any]:
    """三段式短会话建目录：Phase 1 短读 → 释放 DB 执行网盘/本地建目录 → Phase 2 短写缓存与审计。"""
    clean_name = str(name or "").strip().strip("/\\")
    if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in (".", ".."):
        raise bad_request("VALIDATION_ERROR", "文件夹名称不合法")
    with SessionLocal() as db:
        src = file_manager._resolve_source(db, source_key)
        storage_kind = str(src["storage_kind"])
        if storage_kind == "local":
            root_path = str(src["root_path"])
            acc_id, acc_name, acc_dt, adapter = 0, "", "", None
        else:
            acc = db.get(DriveAccount, int(src["account_id"]))
            if acc is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
            acc_id, acc_name, acc_dt = int(acc.id), str(acc.name or ""), str(acc.drive_type or "")
            adapter, _ = file_manager.resolve_write_adapter(db, acc_name, prefer_drive_type=acc_dt)
            root_path = ""

    if storage_kind == "local":
        root = Path(root_path).resolve()
        parent = Path(parent_path or root_path).resolve()
        try:
            parent.relative_to(root)
        except ValueError as exc:
            raise bad_request("FILE_MANAGER_PATH_FORBIDDEN", "路径超出授权本地媒体目录") from exc
        new_dir = parent / clean_name
        with acquire_account_write("local", paths=[str(parent), str(new_dir)], owner="file_manager:mkdir", wait_seconds=5.0):
            new_dir.mkdir(parents=True, exist_ok=True)
        res = {"ok": True, "path": str(new_dir)}
        _write_audit_short(
            actor_user_id=actor_user_id, action="organize_hub.files.mkdir", target_type="storage",
            target_id=f"{source_key}:{res['path']}", ip=ip, user_agent=user_agent, success=True,
        )
        return res

    norm_parent = file_manager._norm_cloud_path(parent_path or "/")
    new_path = f"/{clean_name}" if norm_parent == "/" else f"{norm_parent}/{clean_name}"
    with acquire_account_write(normalize_account_key(acc_name), paths=[norm_parent, new_path], owner="file_manager:mkdir", wait_seconds=5.0):
        dir_fid = applier.ensure_dir_path(adapter, new_path, {})
        if not dir_fid:
            raise bad_request("VALIDATION_ERROR", f"云盘创建文件夹失败：{new_path}")
        with SessionLocal() as db:
            file_manager._write_through_mkdir_cache(
                db, account_id=acc_id, drive_type=acc_dt, parent_path=norm_parent,
                new_path=new_path, clean_name=clean_name, dir_fid=str(dir_fid),
            )
            audit.write_audit_log(
                db, actor_user_id=actor_user_id, action="organize_hub.files.mkdir",
                target_type="storage", target_id=f"{source_key}:{new_path}"[:120],
                ip=ip, user_agent=user_agent, success=True,
            )
            db.commit()
    emit_simple_mutation(source="file_manager:mkdir", ops=["create"], paths=[norm_parent, new_path], account_id=acc_id, account_name=acc_name, drive_type=acc_dt, write_through_done=True, rebuild_strm=False, refresh_media=False)
    return {"ok": True, "path": new_path, "fid": str(dir_fid)}


def rename_in_storage_short_session(
    *,
    source_key: str,
    path: str,
    fid: str = "",
    new_name: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any]:
    """三段式短会话重命名：Phase 1 短读 → 释放 DB 执行重命名并严检返回码 → Phase 2 短写缓存/审计 → 异步同步。"""
    clean_name = str(new_name or "").strip().strip("/\\")
    if not clean_name or "/" in clean_name or "\\" in clean_name or clean_name in (".", ".."):
        raise bad_request("VALIDATION_ERROR", "新名称不合法")
    with SessionLocal() as db:
        src = file_manager._resolve_source(db, source_key)
        storage_kind = str(src["storage_kind"])
        if storage_kind == "local":
            res = file_manager.rename_in_storage(db, source_key=source_key, path=path, fid=fid, new_name=clean_name, defer_media_sync=True)
            audit.write_audit_log(
                db, actor_user_id=actor_user_id, action="organize_hub.files.rename",
                target_type="storage", target_id=f"{source_key}:{path}"[:120], ip=ip, user_agent=user_agent, success=bool(res.get("ok")),
            )
            db.commit()
            return res
        acc = db.get(DriveAccount, int(src["account_id"]))
        if acc is None:
            raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "网盘账号不存在")
        acc_id, acc_name, acc_dt = int(acc.id), str(acc.name or ""), str(acc.drive_type or "")
        adapter, _ = file_manager.resolve_write_adapter(db, acc_name, prefer_drive_type=acc_dt)

    norm = file_manager._norm_cloud_path(path)
    parent = norm.rsplit("/", 1)[0] or "/"
    new_path = f"/{clean_name}" if parent == "/" else f"{parent}/{clean_name}"
    with acquire_account_write(normalize_account_key(acc_name), paths=[norm, new_path], owner="file_manager:rename", wait_seconds=5.0):
        eff_fid = fid or applier.resolve_fid_with_fallback(adapter, norm)
        if not eff_fid:
            with SessionLocal() as db:
                organize_records.invalidate_lsdir_cache_for_paths(db, account_id=acc_id, paths=[norm])
                db.commit()
                acc_fresh = db.get(DriveAccount, acc_id)
                if acc_fresh is not None:
                    from app.services.cache_freshness_coordinator import report_cache_miss_and_heal
                    report_cache_miss_and_heal(db, acc_fresh, parent)
            raise not_found("FILE_MANAGER_PATH_NOT_FOUND", "云端文件已不存在，已自动清理过期缓存")
        rename_resp = adapter.rename(eff_fid, clean_name)
        new_fid = file_manager._assert_cloud_rename_ok(rename_resp)
        with SessionLocal() as db:
            file_manager._write_through_rename_cache(
                db, account_id=acc_id, old_path=norm, new_path=new_path,
                new_name=clean_name, drive_type=acc_dt, new_fid=new_fid,
            )
            core_client.mark_media_replicas_orphaned(db, account_id=acc_id, rel_paths=[norm])
            audit.write_audit_log(
                db, actor_user_id=actor_user_id, action="organize_hub.files.rename",
                target_type="storage", target_id=f"{source_key}:{path}"[:120], ip=ip, user_agent=user_agent, success=True,
            )
            db.commit()

    emit_simple_mutation(source="file_manager:cloud_rename", ops=["rename"], paths=[parent, norm, new_path], account_id=acc_id, account_name=acc_name, drive_type=acc_dt, write_through_done=True, rebuild_strm=False, refresh_media=False)
    core_client.notify_cas_source_lifecycle_change(event="rename", account_id=acc_id, rel_paths=[norm], new_rel_path=new_path)
    media_sync_hooks.sync_after_storage_mutation(
        None, storage_kind="cloud", account_id=acc_id, touched_paths=[norm, new_path],
        trigger="file_manager.rename", rebuild_strm=True, refresh_media=True,
    )
    return {"ok": True, "path": new_path, "fid": new_fid or eff_fid}


# ---------------------------------------------------------------------------
# 2. 文件管理删除 & 整理记录三档删除（复用 delete_protection 三段式零连接引擎）
# ---------------------------------------------------------------------------
def execute_storage_delete_short_session(
    *,
    source_key: str,
    items: list[dict[str, Any]],
    mode: str,
    pause_related_tasks: bool,
    allow_permanent_delete: bool,
    actor_username: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any]:
    """三段式短会话文件管理删除：Phase 1 校验与装配 → 释放 DB 执行网盘/本地删 → Phase 2 短写缓存/STRM/审计。"""
    if mode not in ("record_only", "record_and_media", "thorough"):
        raise bad_request("VALIDATION_ERROR", f"不支持的删除档位：{mode}")
    if not items:
        raise bad_request("VALIDATION_ERROR", "请至少选择 1 个文件或目录")
    if mode == "record_only":
        with SessionLocal() as db:
            res = file_manager.execute_storage_delete(
                db, source_key=source_key, items=items, mode=mode, pause_related_tasks=pause_related_tasks,
                allow_permanent_delete=allow_permanent_delete, deleted_by=actor_username, defer_media_sync=True,
            )
            res.pop("_media_sync_payload", None)
            audit.write_audit_log(db, actor_user_id=actor_user_id, action=f"organize_hub.files.delete.{mode}", target_type="storage", target_id=f"{source_key}:{len(items)}"[:120], ip=ip, user_agent=user_agent, success=bool(res.get("ok")))
            db.commit()
        return res

    if len(items) > delete_protection.MAX_DELETE_BATCH:
        raise bad_request("DRIVE_TRASH_LIMIT_EXCEEDED", f"单次最多允许删除 {delete_protection.MAX_DELETE_BATCH} 项（当前 {len(items)} 项），请分批操作")
    pseudo_rows = [
        {"title": Path(str(it.get("name") or "")).stem, "target_name": str(it.get("name") or ""), "origin_name": str(it.get("name") or ""), "target_path": str(it.get("path") or ""), "origin_path": str(it.get("path") or ""), "is_dir": bool(it.get("is_dir")), "account_id": None, "tmdb_id": None, "source_kind": "file", "task_id": None}
        for it in items
    ]
    with SessionLocal() as db:
        src = file_manager._resolve_source(db, source_key)
        storage_kind = str(src["storage_kind"])
        acc_id = int(src["account_id"]) if src.get("account_id") else None
        for pr in pseudo_rows:
            pr["account_id"] = acc_id
        delete_protection.assert_no_protected_delete_conflicts(
            db, storage_kind=storage_kind, account_id=acc_id, account_name=str(src.get("account_name") or ""),
            paths=[str(it.get("path") or "").strip() for it in items if str(it.get("path") or "").strip()],
        )
        cloud_ctx = delete_protection.prepare_cloud_delete_account(db, account_id=acc_id, items=items, allow_permanent_delete=allow_permanent_delete) if (storage_kind == "cloud" and acc_id) else None
        local_root = str(src.get("root_path") or "")

    # Phase 1.5: 零 DB 连接执行本地/云盘删除
    deleted_local = 0
    errors: list[str] = []
    succeeded_local_rows: list[dict[str, Any]] = []
    cloud_io: dict[str, Any] | None = None
    if storage_kind == "local":
        root = Path(local_root).resolve()
        lock_paths = [str(it.get("path") or "").strip() for it in items if str(it.get("path") or "").strip()] or ["/"]
        with acquire_account_write("local", paths=lock_paths, owner=f"file_manager:delete_{mode}", wait_seconds=5.0):
            for idx_it, it in enumerate(items):
                p_raw = str(it.get("path") or "").strip()
                if not p_raw:
                    continue
                try:
                    raw_target = Path(p_raw)
                    raw_target.parent.resolve().relative_to(root)
                    if raw_target.is_symlink():
                        raw_target.unlink()
                    else:
                        target = raw_target.resolve()
                        target.relative_to(root)
                        if target == root:
                            raise ValueError("禁止删除授权根目录本身")
                        if target.is_dir():
                            shutil.rmtree(target)
                        elif target.exists():
                            target.unlink()
                        else:
                            continue
                    deleted_local += 1
                    succeeded_local_rows.append(pseudo_rows[idx_it])
                except Exception as exc:
                    errors.append(f"删除本地项失败 {p_raw}: {exc}")
    elif cloud_ctx is not None:
        cloud_io = delete_protection.run_cloud_delete_detached(cloud_ctx, deleted_by=actor_username, reason=f"文件管理删除({mode})")

    # Phase 2: 短写缓存、STRM、暂停追剧与审计
    deleted_cloud, deleted_strm, removed_sidecars, cache_evicted = 0, 0, 0, 0
    removed_dirs: list[str] = []
    instant_applied, instant_rebuild, media_refreshed = False, False, False
    paused_tasks: list[str] = []
    post_cloud_meta: dict[str, Any] | None = None
    with SessionLocal() as db:
        if cloud_ctx is not None and cloud_io is not None:
            cres = delete_protection.finalize_cloud_delete_db(db, ctx=cloud_ctx, io_res=cloud_io, mode=mode, trigger_prefix="file_manager")
            deleted_cloud = cres["trashed_count"]
            cache_evicted = cres["cache_evicted"]
            deleted_strm = cres["deleted_strm"]
            removed_sidecars = cres["removed_sidecars"]
            removed_dirs = cres["removed_dirs"]
            instant_applied = cres["instant_strm_applied"]
            instant_rebuild = cres["instant_needs_full_rebuild"]
            media_refreshed = cres["media_refresh_triggered"]
            errors.extend(cres["errors"])
            post_cloud_meta = cres
        if mode == "thorough":
            if storage_kind == "local" and succeeded_local_rows:
                loc_cnt, loc_errs = organize_records.cleanup_owned_strm_for_local_rows(db, succeeded_local_rows)
                deleted_strm += loc_cnt
                errors.extend(loc_errs)
            if pause_related_tasks:
                for task in organize_records.find_related_drama_tasks(db, pseudo_rows):
                    if task.enabled:
                        task.enabled = False
                        paused_tasks.append(str(task.taskname))
        operation_logs.write_operation_log(
            db, module="file_manager", action=f"delete_{mode}", status="partial" if errors else "success",
            trigger="manual", target_type=storage_kind, target_id=str(source_key), target_name=f"{len(items)} 项",
            summary=f"文件管理删除({mode})：云盘 {deleted_cloud}、本地 {deleted_local}、STRM {deleted_strm}、清缓存 {cache_evicted}、暂停追剧 {len(paused_tasks)}",
            detail={"errors": errors, "paused_tasks": paused_tasks},
        )
        audit.write_audit_log(
            db, actor_user_id=actor_user_id, action=f"organize_hub.files.delete.{mode}",
            target_type="storage", target_id=f"{source_key}:{len(items)}"[:120], ip=ip, user_agent=user_agent, success=len(errors) == 0,
        )
        db.commit()

    # Phase 3: 无 DB 后置事件与媒体刷新
    if post_cloud_meta and post_cloud_meta["succeeded_paths"]:
        from app.services.cache_freshness_coordinator import notify_mutation
        notify_mutation(post_cloud_meta["acc_snap"], [p.rsplit("/", 1)[0] or "/" for p in post_cloud_meta["succeeded_paths"]], write_through_done=bool(deleted_cloud > 0 and not errors), invalidate_adapter_cache=True, source=f"file_manager:delete_{mode}")
        core_client.notify_cas_source_lifecycle_change(event="delete", account_id=int(acc_id or 0), rel_paths=list(post_cloud_meta["succeeded_paths"]))
    if deleted_cloud > 0 or deleted_local > 0 or deleted_strm > 0:
        emit_simple_mutation(source="file_manager:delete", ops=["delete"], paths=[str(it.get("path") or "") for it in items[:64]], account_id=int(acc_id or 0), storage_kind=storage_kind, write_through_done=True, rebuild_strm=False, refresh_media=False)
        need_rebuild = (storage_kind == "cloud") and (not instant_applied or instant_rebuild)
        need_media = not media_refreshed
        if need_rebuild or need_media:
            media_sync_hooks.sync_after_storage_mutation(None, storage_kind=storage_kind, account_id=acc_id, touched_paths=[str(it.get("path") or "") for it in items], trigger=f"file_manager.delete_{mode}", rebuild_strm=need_rebuild, refresh_media=need_media)

    return {
        "ok": len(errors) == 0, "mode": mode, "deleted_records": 0,
        "deleted_cloud": deleted_cloud, "deleted_local": deleted_local, "deleted_strm": deleted_strm,
        "removed_sidecars": removed_sidecars, "removed_dirs": removed_dirs,
        "media_refresh_triggered": media_refreshed, "cache_evicted": cache_evicted,
        "paused_tasks": paused_tasks, "errors": errors,
    }


def execute_thorough_delete_short_session(
    *,
    record_ids: list[str],
    mode: str,
    pause_related_tasks: bool,
    allow_permanent_delete: bool,
    actor_username: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any]:
    """三段式短会话整理记录删除：Phase 1 精确反查与装配 → 释放 DB 删云盘/本地 → Phase 2 短写删记录与审计。"""
    if mode not in ("record_only", "record_and_media", "thorough"):
        raise bad_request("VALIDATION_ERROR", f"不支持的删除档位：{mode}")
    if mode == "record_only":
        with SessionLocal() as db:
            res = organize_records.execute_thorough_delete(
                db, record_ids=record_ids, mode=mode, pause_related_tasks=pause_related_tasks,
                allow_permanent_delete=allow_permanent_delete, deleted_by=actor_username, defer_media_sync=True,
            )
            res.pop("_media_sync_payload", None)
            audit.write_audit_log(db, actor_user_id=actor_user_id, action=f"organize_hub.records.delete.{mode}", target_type="organize_records", target_id=",".join(record_ids[:5])[:120], ip=ip, user_agent=user_agent, success=bool(res.get("ok")))
            db.commit()
        return res

    with SessionLocal() as db:
        rows = organize_records._resolve_records_by_ids(db, record_ids)
        if not rows:
            raise not_found("ORGANIZE_RECORD_NOT_FOUND", "未找到选中的整理记录")
        if len(rows) > delete_protection.MAX_DELETE_BATCH:
            raise bad_request("DRIVE_TRASH_LIMIT_EXCEEDED", f"单次最多允许删除 {delete_protection.MAX_DELETE_BATCH} 项（当前 {len(rows)} 项），请分批操作")
        by_account: dict[int, list[dict[str, Any]]] = {}
        local_targets: list[tuple[str, dict[str, Any]]] = []
        for r in rows:
            tp = str(r.get("target_path") or r.get("origin_path") or "").strip()
            if r["storage_kind"] == "cloud" and r.get("account_id"):
                by_account.setdefault(int(r["account_id"]), []).append({"path": tp, "fid": str(r.get("fid") or ""), "is_dir": False})
            elif r["storage_kind"] == "local" and tp:
                local_targets.append((tp, r))
        if local_targets:
            delete_protection.assert_no_protected_delete_conflicts(db, storage_kind="local", paths=[p for p, _ in local_targets])
        cloud_ctxs: dict[int, dict[str, Any]] = {}
        for aid, aitems in by_account.items():
            delete_protection.assert_no_protected_delete_conflicts(db, storage_kind="cloud", account_id=aid, paths=[x["path"] for x in aitems if x["path"]])
            cloud_ctxs[aid] = delete_protection.prepare_cloud_delete_account(db, account_id=aid, items=aitems, allow_permanent_delete=allow_permanent_delete)

    # Phase 1.5: 零 DB 连接删除本地与各账号云盘文件
    deleted_local = 0
    errors: list[str] = []
    succeeded_local_rows: list[dict[str, Any]] = []
    for target_p, local_r in local_targets:
        try:
            validate_local_organize_path(target_p, field_name="target_path")
            p_obj = Path(target_p)
            if p_obj.is_symlink() or p_obj.is_file():
                p_obj.unlink()
                deleted_local += 1
                succeeded_local_rows.append(local_r)
        except Exception as exc:
            errors.append(f"删除本地文件失败 {target_p}: {exc}")
    cloud_ios: dict[int, dict[str, Any]] = {}
    for aid, ctx in cloud_ctxs.items():
        cloud_ios[aid] = delete_protection.run_cloud_delete_detached(ctx, deleted_by=actor_username, reason=f"整理记录删除({mode})")

    # Phase 2: 短写清缓存、删记录、写日志与审计
    deleted_records, deleted_cloud, deleted_strm, cache_evicted = 0, 0, 0, 0
    instant_applied, instant_rebuild, media_refreshed = False, False, False
    paused_tasks: list[str] = []
    post_metas: list[dict[str, Any]] = []
    with SessionLocal() as db:
        for aid, ctx in cloud_ctxs.items():
            cres = delete_protection.finalize_cloud_delete_db(db, ctx=ctx, io_res=cloud_ios[aid], mode=mode, trigger_prefix="organize_records")
            deleted_cloud += cres["trashed_count"]
            cache_evicted += cres["cache_evicted"]
            deleted_strm += cres["deleted_strm"]
            instant_applied = instant_applied or cres["instant_strm_applied"]
            instant_rebuild = instant_rebuild or cres["instant_needs_full_rebuild"]
            media_refreshed = media_refreshed or cres["media_refresh_triggered"]
            errors.extend(cres["errors"])
            post_metas.append(cres)
        if mode == "thorough":
            if succeeded_local_rows:
                loc_cnt, loc_errs = organize_records.cleanup_owned_strm_for_local_rows(db, succeeded_local_rows)
                deleted_strm += loc_cnt
                errors.extend(loc_errs)
            if pause_related_tasks:
                for task in organize_records._find_related_drama_tasks(db, rows):
                    if task.enabled:
                        task.enabled = False
                        paused_tasks.append(str(task.taskname))
        plan_ids = [int(r["raw_id"]) for r in rows if r["source_kind"] == "monitor"]
        drama_file_ids = [int(r["raw_id"]) for r in rows if r["source_kind"] == "drama"]
        if plan_ids:
            deleted_records += int(db.execute(delete(MonitorOrganizePlanItem).where(MonitorOrganizePlanItem.id.in_(plan_ids))).rowcount or 0)
            by_src: dict[int | None, tuple[list[str], list[str]]] = {}
            for r in rows:
                if r["source_kind"] != "monitor":
                    continue
                sid = int(r["source_id"]) if r.get("source_id") is not None else None
                b_fids, b_dests = by_src.setdefault(sid, ([], []))
                if r.get("fid"):
                    b_fids.append(str(r["fid"]))
                if r.get("target_path"):
                    b_dests.append(str(r["target_path"]))
            for sid, (fids_s, dests_s) in by_src.items():
                if fids_s:
                    conds = [MonitorFileRecord.fid.in_(fids_s)] + ([MonitorFileRecord.source_id == sid] if sid is not None else [])
                    db.execute(delete(MonitorFileRecord).where(*conds))
                if dests_s and sid is not None:
                    db.execute(delete(MonitorFileRecord).where(MonitorFileRecord.source_id == sid, MonitorFileRecord.dest_path.in_(dests_s)))
        if drama_file_ids:
            deleted_records += int(db.execute(delete(TaskExecutionFile).where(TaskExecutionFile.id.in_(drama_file_ids))).rowcount or 0)
        operation_logs.write_operation_log(
            db, module="organize_records", action=f"delete_{mode}", status="partial" if errors else "success",
            trigger="manual", target_type="organize_records", target_id=",".join(record_ids[:5]), target_name=f"{len(rows)} 条记录",
            summary=f"三档删除({mode})：清记录 {deleted_records}、云盘 {deleted_cloud}、本地 {deleted_local}、STRM {deleted_strm}、暂停追剧 {len(paused_tasks)}",
            detail={"mode": mode, "deleted_records": deleted_records, "deleted_cloud": deleted_cloud, "deleted_local": deleted_local, "deleted_strm": deleted_strm, "cache_evicted": cache_evicted, "paused_tasks": paused_tasks, "errors": errors},
        )
        audit.write_audit_log(db, actor_user_id=actor_user_id, action=f"organize_hub.records.delete.{mode}", target_type="organize_records", target_id=",".join(record_ids[:5])[:120], ip=ip, user_agent=user_agent, success=len(errors) == 0)
        db.commit()

    from app.services.cache_freshness_coordinator import notify_mutation
    for pm in post_metas:
        if pm["succeeded_paths"]:
            notify_mutation(pm["acc_snap"], [p.rsplit("/", 1)[0] or "/" for p in pm["succeeded_paths"]], write_through_done=bool(pm["trashed_count"] > 0 and not pm["errors"]), invalidate_adapter_cache=True, source=f"organize_records:delete_{mode}")
            core_client.notify_cas_source_lifecycle_change(event="delete", account_id=int(pm["acc_snap"].id), rel_paths=list(pm["succeeded_paths"]))
    if deleted_cloud > 0 or deleted_local > 0 or deleted_strm > 0:
        cloud_acc_ids = list(cloud_ctxs.keys())
        need_rebuild = bool(cloud_acc_ids) and (not instant_applied or instant_rebuild)
        need_refresh = not media_refreshed
        if need_rebuild or need_refresh:
            touched = [str(r.get("target_path") or r.get("origin_path") or "") for r in rows]
            media_sync_hooks.sync_after_storage_mutation(None, storage_kind="cloud" if cloud_acc_ids else "local", account_id=cloud_acc_ids[0] if cloud_acc_ids else None, touched_paths=touched, trigger=f"organize_records.delete_{mode}", rebuild_strm=need_rebuild, refresh_media=need_refresh)
    return {
        "ok": len(errors) == 0, "mode": mode, "deleted_records": deleted_records, "deleted_cloud": deleted_cloud,
        "deleted_local": deleted_local, "deleted_strm": deleted_strm, "cache_evicted": cache_evicted,
        "paused_tasks": paused_tasks, "errors": errors,
    }


# ---------------------------------------------------------------------------
# 3. 手动整理 & 批次回滚（三段式短会话）
# ---------------------------------------------------------------------------
def _clean_empty_dirs_detached(
    *,
    adapter: Any,
    storage_kind: str,
    protected_roots: list[str],
    moved_src_dirs: list[str],
) -> list[str]:
    if not moved_src_dirs:
        return []
    is_local = storage_kind == "local"
    protected_set = set(protected_roots)
    by_root: dict[str, list[str]] = {}
    for raw_dir in moved_src_dirs:
        if is_local:
            try:
                cand = str(Path(raw_dir).resolve())
            except OSError as exc:
                logger.debug("clean_empty_dirs_detached resolve skipped path=%s err=%s", raw_dir, exc)
                continue
            if cand in protected_set:
                continue
            matched = [r for r in protected_roots if applier._path_inside(cand, r, local=True)]
            if not matched:
                continue
            by_root.setdefault(max(matched, key=lambda r: len(Path(r).parts)), []).append(cand)
        else:
            cand = "/" + str(raw_dir or "").replace("\\", "/").strip("/")
            if cand == "/" or cand in protected_set:
                continue
            matched = [r for r in protected_roots if applier._path_inside(cand, r, local=False)]
            if matched:
                by_root.setdefault(max(matched, key=lambda r: (r.count("/"), len(r))), []).append(cand)
            else:
                segs = [s for s in cand.strip("/").split("/") if s]
                if len(segs) >= 2:
                    by_root.setdefault(f"/{segs[0]}", []).append(cand)
    cleaned: list[str] = []
    for root_bound, dirs in by_root.items():
        cleaned.extend(applier.clean_empty_dirs(adapter, source_root=root_bound, dir_paths=dirs, local=is_local, clean_sidecar_only=(not is_local)))
    return cleaned


def _dispatch_manual_organize_plugins(
    *, results: list[dict[str, Any]], batch_id: int | None, storage_kind: str,
    account_name: str, target_root: str, succeeded: int, failed: int,
) -> dict[str, Any] | None:
    try:
        from app.services import plugin_triggers

        plug_items = [
            {
                "title": str(r.get("title") or ""), "media_type": str(r.get("media_type") or ""),
                "season": r.get("season"), "episode": r.get("episode"), "tmdb_id": r.get("tmdb_id"),
                "origin_path": str(r.get("origin_path") or r.get("source_path") or ""),
                "target_path": str(r.get("target_path") or r.get("dest_path") or ""),
                "source_path": str(r.get("origin_path") or r.get("source_path") or ""),
                "dest_path": str(r.get("target_path") or r.get("dest_path") or ""),
                "size": int(r.get("size") or 0),
            }
            for r in results if isinstance(r, dict) and r.get("status") == "success"
        ]
        plug_res = plugin_triggers.dispatch_organize_plugins({
            "event": "manual_organize_done", "batch_id": batch_id, "storage_kind": storage_kind,
            "account_name": account_name or "", "target_root": target_root,
            "applied_count": succeeded, "failed_count": failed, "items": plug_items[:100],
        })
        return plug_res if isinstance(plug_res, dict) and plug_res.get("ran") else None
    except Exception as plug_exc:
        logger.warning("手动整理后触发 organize 插件失败: %s", plug_exc)
        return None


def apply_manual_organize_short_session(
    *,
    payload: dict[str, Any],
    async_mode: bool,
    storage_kind: str,
    target_id: str,
    actor_username: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any]:
    """三段式短会话手动整理：async 直接入后台队列；同步模式在无 DB 连接状态下执行全部网盘/本地搬移。"""
    if async_mode:
        res = manual_organize_ops.submit_manual_organize_job(payload, actor=actor_username)
        _write_audit_short(actor_user_id=actor_user_id, action="organize_hub.manual_organize.apply_async", target_type=storage_kind, target_id=target_id, ip=ip, user_agent=user_agent, success=True)
        return res

    with SessionLocal() as db:
        plan_res = organize_records._compute_manual_organize_plan(db, payload)
        eff_sk = plan_res["storage_kind"]
        action = str(payload.get("action") or "auto").strip().lower()
        target_root = organize_records._norm_path(payload.get("target_root") or "")
        learned_aliases.persist_manual_organize_word_and_reconcile(db, payload, plan_res)
        resolved_acc_id: int | None = int(payload["account_id"]) if payload.get("account_id") else None
        resolved_acc_name = str(payload.get("account_name") or "").strip()
        acc_dt = ""
        adapter = None
        if eff_sk == "cloud":
            acc = db.get(DriveAccount, resolved_acc_id) if resolved_acc_id else None
            if acc is None and resolved_acc_name:
                acc = db.execute(select(DriveAccount).where(DriveAccount.name == resolved_acc_name)).scalars().first()
            if acc is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "未找到对应的云盘账号，无法执行云端手动整理")
            resolved_acc_id, resolved_acc_name, acc_dt = int(acc.id), str(acc.name or ""), str(acc.drive_type or "")
            adapter, _ = organize_records.resolve_write_adapter(db, resolved_acc_name, prefer_drive_type=acc_dt)
        protected_roots = organize_records._collect_cleanup_protected_roots(
            db, storage_kind=eff_sk, account_id=resolved_acc_id, account_name=resolved_acc_name,
            explicit_source_root=str(payload.get("source_root") or "").strip(), target_root=target_root,
        )

    # Phase 1.5: 零 DB 连接执行本地/云盘文件搬移、重命名、伴随字幕与空目录清理
    succeeded, skipped, failed, sidecars_moved = 0, 0, 0, 0
    results, moves_log, touched_cloud, touched_local, moved_src_dirs = [], [], [], [], []
    cloud_dir_cache: dict[str, str] = {}
    sidecar_cache: dict[str, list[dict[str, Any]]] = {}
    src_roots = list(dict.fromkeys(organize_records._norm_path(os.path.dirname(str(it.get("origin_path") or ""))) for it in plan_res["items"] if it.get("origin_path")))
    write_paths = [p for p in ([target_root] + src_roots) if p] or ["/"]
    with acquire_account_write(normalize_account_key(resolved_acc_name, is_local=(eff_sk != "cloud")), paths=write_paths, owner=f"manual_organize:{actor_username or 'user'}", wait_seconds=120.0):
        for item in plan_res["items"]:
            if item.get("excluded") or item.get("needs_confirm") or item["conflict"] or item["origin_path"] == item["target_path"]:
                skipped += 1
                msg_s = item.get("excluded_reason") or (f"待确认已保护跳过：{item.get('match_reason') or '置信度不足'}" if item.get("needs_confirm") else (item["conflict_reason"] if item["conflict"] else "目标与原路径一致，无需变更"))
                results.append({**item, "status": "skipped", "message": msg_s})
                continue
            if eff_sk == "local":
                try:
                    validate_local_organize_path(item["origin_path"], field_name="origin_path")
                    validate_local_organize_path(item["target_path"], field_name="target_path")
                    src_p, dst_p = Path(item["origin_path"]), Path(item["target_path"])
                    if not src_p.exists():
                        raise FileNotFoundError(f"源文件不存在：{src_p}")
                    dst_p.parent.mkdir(parents=True, exist_ok=True)
                    eff_act = "move" if action in ("auto", "move", "rename") else action
                    if eff_act == "hardlink":
                        os.link(src_p, dst_p)
                    elif eff_act == "symlink":
                        os.symlink(src_p, dst_p)
                    elif eff_act == "copy":
                        shutil.copy2(src_p, dst_p)
                    else:
                        shutil.move(str(src_p), str(dst_p))
                    sidecars_moved += sum(1 for o in applier.move_companion_sidecars_local(source_dir=str(src_p.parent), target_dir=str(dst_p.parent), video_origin_name=item["origin_name"], video_target_name=item["target_name"], eff_action=eff_act) if o.status == "applied")
                    if eff_act == "move" and str(src_p.parent) != str(dst_p.parent):
                        moved_src_dirs.append(str(src_p.parent))
                    touched_local.extend([item["origin_path"], item["target_path"]])
                    succeeded += 1
                    moves_log.append({"fid": "", "origin_path": item["origin_path"], "origin_name": item["origin_name"], "target_path": item["target_path"], "target_name": item["target_name"], "eff_action": eff_act})
                    results.append({**item, "status": "success", "message": f"本地整理成功（{eff_act}）"})
                except Exception as exc:
                    failed += 1
                    results.append({**item, "status": "failed", "message": str(exc)})
            else:
                try:
                    fid = item["fid"] or applier.resolve_fid_with_fallback(adapter, item["origin_path"])
                    if not fid:
                        raise ValueError(f"云盘找不到源文件：{item['origin_path']}")
                    origin_dir = item["origin_path"].rsplit("/", 1)[0] or "/"
                    need_move = action != "rename" and item["target_dir"] != origin_dir
                    if need_move and getattr(adapter, "supports_move", True) is False:
                        raise ValueError("该网盘不支持移动，请改用仅重命名或转存直落")
                    if need_move:
                        dst_dir_fid = applier.ensure_dir_path(adapter, item["target_dir"], cloud_dir_cache)
                        if not dst_dir_fid:
                            raise ValueError(f"云盘创建目标目录失败：{item['target_dir']}")
                        mresp = adapter.move_files([fid], dst_dir_fid)
                        if isinstance(mresp, dict) and mresp.get("code") not in (None, 0):
                            raise ValueError(f"云盘移动失败：code={mresp.get('code')} {mresp.get('message') or ''}")
                    if item["target_name"] != item["origin_name"]:
                        rresp = adapter.rename(fid, item["target_name"])
                        if rresp is False or (isinstance(rresp, dict) and (rresp.get("ok") is False or rresp.get("code") not in (None, 0, "0"))):
                            raise ValueError(f"云盘重命名失败：{(rresp or {}).get('message') if isinstance(rresp, dict) else '返回失败'}")
                    try:
                        sidecars_moved += sum(1 for o in applier.move_companion_sidecars(adapter, source_dir=origin_dir, video_origin_name=item["origin_name"], video_target_name=item["target_name"], rel_dir="", target_root=item["target_dir"] if need_move else origin_dir, conflict_policy="skip", dir_cache=cloud_dir_cache, in_place=not need_move, source_entries_cache=sidecar_cache) if o.status == "applied")
                    except Exception as sub_exc:
                        logger.warning("manual_organize cloud sidecar sync warning path=%s: %s", item["origin_path"], sub_exc)
                    if need_move:
                        moved_src_dirs.append(origin_dir)
                    touched_cloud.extend([item["origin_path"], item["target_path"]])
                    succeeded += 1
                    moves_log.append({"fid": str(fid), "origin_path": item["origin_path"], "origin_name": item["origin_name"], "target_path": item["target_path"], "target_name": item["target_name"], "eff_action": "rename" if action == "rename" else "move"})
                    results.append({**item, "status": "success", "message": "云端整理完成"})
                except Exception as exc:
                    failed += 1
                    results.append({**item, "status": "failed", "message": str(exc)})
        cleaned_dirs = _clean_empty_dirs_detached(adapter=adapter, storage_kind=eff_sk, protected_roots=protected_roots, moved_src_dirs=moved_src_dirs) if (moved_src_dirs and bool(payload.get("cleanup_empty_dirs", True))) else []

    # Phase 2: 短写清缓存、操作日志、插件与审计
    with SessionLocal() as db:
        if eff_sk == "cloud" and resolved_acc_id and touched_cloud:
            organize_records.invalidate_lsdir_cache_for_paths(db, account_id=resolved_acc_id, paths=touched_cloud)
        batch_id = operation_logs.write_operation_log(
            db, module="organize_records", action="manual_organize",
            status="success" if failed == 0 else ("partial" if succeeded > 0 else "failed"),
            trigger="manual", target_type="manual_organize", target_id=str(resolved_acc_id or "local"),
            target_name=resolved_acc_name or f"{len(plan_res['items'])} 个文件",
            summary=f"手动整理（{eff_sk}/{action}）：成功 {succeeded} / 跳过 {skipped} / 失败 {failed}",
            detail={"actor": actor_username, "storage_kind": eff_sk, "account_id": resolved_acc_id, "account_name": resolved_acc_name, "action": action, "target_root": target_root, "succeeded": succeeded, "skipped": skipped, "failed": failed, "stopped": False, "sidecars_moved": sidecars_moved, "cleaned_dirs": cleaned_dirs, "moves": moves_log[:500]},
        )
        audit.write_audit_log(db, actor_user_id=actor_user_id, action="organize_hub.manual_organize.apply", target_type=storage_kind, target_id=target_id[:120], ip=ip, user_agent=user_agent, success=failed == 0)
        db.commit()

    out: dict[str, Any] = {"ok": failed == 0, "batch_id": batch_id, "storage_kind": eff_sk, "action": action, "succeeded": succeeded, "skipped": skipped, "failed": failed, "stopped": False, "sidecars_moved": sidecars_moved, "cleaned_dirs": cleaned_dirs, "results": results}
    if eff_sk == "local" and payload.get("scrape_nfo") and succeeded > 0:
        new_paths = [str(m["target_path"]) for m in moves_log if m.get("target_path")]
        if new_paths:
            try:
                out["scrape"] = run_manual_scrape_short_session(body_kwargs={"storage_kind": "local", "paths": new_paths, "media_type": str(payload.get("media_type") or "auto") or "auto", "tmdb_id": int(payload["tmdb_id"]) if payload.get("tmdb_id") not in (None, "") else None, "title": str(payload.get("title") or ""), "year": int(payload["year"]) if payload.get("year") not in (None, "") else None, "overwrite": True, "download_images": True}, storage_kind="local", target_id=target_id, actor_user_id=actor_user_id, ip=ip, user_agent=user_agent)
            except Exception as sc_exc:
                logger.warning("manual_organize post-scrape failed: %s", sc_exc)
    if succeeded > 0:
        plug_res = _dispatch_manual_organize_plugins(
            results=results, batch_id=batch_id, storage_kind=eff_sk,
            account_name=resolved_acc_name, target_root=target_root,
            succeeded=succeeded, failed=failed,
        )
        if plug_res is not None:
            out["organize_plugins"] = plug_res
        all_touched = touched_cloud if eff_sk == "cloud" else touched_local
        emit_simple_mutation(source="manual_organize:cloud" if eff_sk == "cloud" else "manual_organize:local", ops=["move", "rename"], paths=all_touched[:64], account_id=int(resolved_acc_id or 0), account_name=resolved_acc_name, drive_type=acc_dt, storage_kind=eff_sk, write_through_done=True, rebuild_strm=False, refresh_media=False)
        media_sync_hooks.sync_after_storage_mutation(None, storage_kind=eff_sk, account_id=resolved_acc_id, touched_paths=all_touched, trigger="organize_records.manual_organize", rebuild_strm=(eff_sk == "cloud") and bool(payload.get("sync_strm", True)), refresh_media=True)
    return out


def rollback_organize_batch_short_session(
    *,
    batch_id: int,
    actor_username: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any]:
    """三段式短会话回滚：Phase 1 读取批次与适配器 → 释放 DB 执行云盘/本地回退 → Phase 2 短写状态与审计。"""
    with SessionLocal() as db:
        row = db.get(OperationLog, int(batch_id))
        if row is None:
            raise not_found("ORGANIZE_BATCH_NOT_FOUND", f"未找到整理批次 #{batch_id}")
        if row.module == "library_repair" and row.action == "apply":
            res = manual_organize_ops.rollback_organize_batch(db, batch_id=batch_id, actor=actor_username, defer_media_sync=True)
            pending_sync = res.pop("_media_sync_payload", None)
            audit.write_audit_log(db, actor_user_id=actor_user_id, action="organize_hub.manual_organize.rollback", target_type="manual_organize_batch", target_id=str(batch_id), ip=ip, user_agent=user_agent, success=bool(res.get("ok")))
            db.commit()
            if isinstance(pending_sync, dict):
                media_sync_hooks.sync_after_storage_mutation(None, **pending_sync)
            return res
        if not (row.module == "organize_records" and row.action == "manual_organize"):
            raise bad_request("VALIDATION_ERROR", f"批次 #{batch_id} 不是可回滚的手动整理记录")
        existing_rb = db.execute(select(OperationLog.id).where(OperationLog.module == "organize_records", OperationLog.action == "rollback", OperationLog.target_id == str(batch_id), OperationLog.status == "success")).first()
        if existing_rb is not None:
            raise bad_request("ALREADY_ROLLED_BACK", f"批次 #{batch_id} 已全部回滚完成，请勿重复操作")
        detail = manual_organize_ops._safe_json_loads(row.detail_json)
        moves = [dict(m) for m in (detail.get("moves") or []) if isinstance(m, dict)]
        if not moves:
            raise bad_request("NOTHING_TO_ROLLBACK", f"批次 #{batch_id} 没有可回滚的文件变更记录")
        if bool(detail.get("rolled_back")) or all(bool(m.get("rolled_back")) for m in moves):
            raise bad_request("ALREADY_ROLLED_BACK", f"批次 #{batch_id} 已全部回滚完成，请勿重复操作")
        storage_kind = str(detail.get("storage_kind") or "cloud").strip().lower()
        resolved_acc_id: int | None = int(detail["account_id"]) if detail.get("account_id") else None
        resolved_acc_name = str(detail.get("account_name") or "").strip()
        acc_dt = ""
        adapter = None
        if storage_kind == "cloud":
            acc = manual_organize_ops._resolve_drive_account(db, resolved_acc_id, resolved_acc_name)
            if acc is None:
                raise not_found("DRIVE_ACCOUNT_NOT_FOUND", "回滚失败：未找到原批次对应的云盘账号")
            resolved_acc_id, resolved_acc_name, acc_dt = int(acc.id), str(acc.name or ""), str(acc.drive_type or "")
            adapter, _ = manual_organize_ops.resolve_write_adapter(db, resolved_acc_name, prefer_drive_type=acc_dt)

    # Phase 1.5: 零 DB 连接执行云盘/本地回滚 I/O
    restored, failed = 0, 0
    errors: list[str] = []
    touched_paths: list[str] = []
    rollback_dir_cache: dict[str, str] = {}
    lock_paths = [p for mv in moves if not mv.get("rolled_back") for p in (manual_organize_ops._norm_path(mv.get("origin_path") or ""), manual_organize_ops._norm_path(mv.get("target_path") or "")) if p] or ["/"]
    with acquire_account_write(normalize_account_key(resolved_acc_name, is_local=(storage_kind == "local")), paths=lock_paths, owner=f"manual_organize_rollback:{batch_id}", wait_seconds=60.0):
        for mv in reversed(moves):
            if bool(mv.get("rolled_back")):
                continue
            origin_path = manual_organize_ops._norm_path(mv.get("origin_path") or "")
            target_path = manual_organize_ops._norm_path(mv.get("target_path") or "")
            origin_name = str(mv.get("origin_name") or (origin_path.rsplit("/", 1)[-1] if origin_path else "")).strip()
            target_name = str(mv.get("target_name") or (target_path.rsplit("/", 1)[-1] if target_path else "")).strip()
            eff_action = str(mv.get("eff_action") or "move").strip().lower()
            if not origin_path or not target_path:
                continue
            if storage_kind == "local":
                try:
                    validate_local_organize_path(origin_path, field_name="origin_path")
                    validate_local_organize_path(target_path, field_name="target_path")
                    src_now, dst_orig = Path(target_path), Path(origin_path)
                    if eff_action in ("hardlink", "symlink", "copy"):
                        if (src_now.is_symlink() or src_now.is_file()) and dst_orig.exists():
                            src_now.unlink()
                            touched_paths.append(target_path)
                        else:
                            raise FileNotFoundError(f"副本或原文件状态异常，拒绝删除：{src_now}")
                    else:
                        if not src_now.exists():
                            raise FileNotFoundError(f"当前位置文件不存在：{src_now}")
                        if dst_orig.exists() and str(dst_orig) != str(src_now):
                            raise FileExistsError(f"原位置已存在同名文件：{dst_orig}")
                        dst_orig.parent.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(src_now), str(dst_orig))
                        touched_paths.extend([target_path, origin_path])
                    mv["rolled_back"] = True
                    mv.pop("rollback_error", None)
                    restored += 1
                except Exception as exc:
                    failed += 1
                    mv["rollback_error"] = str(exc)[:200]
                    errors.append(f"本地回滚失败 {target_path} -> {origin_path}: {exc}")
            else:
                try:
                    manual_rollback_helper.rollback_single_cloud_move(
                        adapter, mv=mv, origin_path=origin_path, target_path=target_path,
                        origin_name=origin_name, target_name=target_name, drive_type=acc_dt, dir_cache=rollback_dir_cache,
                    )
                    mv["rolled_back"] = True
                    mv.pop("rollback_error", None)
                    restored += 1
                    touched_paths.extend([target_path, origin_path])
                except Exception as exc:
                    failed += 1
                    mv["rollback_error"] = str(exc)[:200]
                    errors.append(f"云盘回滚失败 {target_path} -> {origin_path}: {exc}")

    remaining_count = sum(1 for m in moves if not bool(m.get("rolled_back")))
    with SessionLocal() as db:
        if storage_kind == "cloud" and resolved_acc_id and touched_paths:
            manual_rollback_helper.post_cloud_rollback_sync(db, account_id=resolved_acc_id, touched_paths=touched_paths)
        row_upd = db.get(OperationLog, int(batch_id))
        if row_upd is not None:
            detail["moves"] = moves
            detail["rolled_back"] = remaining_count == 0
            row_upd.detail_json = json.dumps(detail, ensure_ascii=False)
        operation_logs.write_operation_log(
            db, module="organize_records", action="rollback",
            status="success" if remaining_count == 0 else ("partial" if restored > 0 else "failed"),
            trigger="manual", target_type="manual_organize_batch", target_id=str(batch_id), target_name=f"回滚批次 #{batch_id}",
            summary=f"手动整理回滚（{storage_kind}）：已还原 {restored} / 失败 {failed}（剩余 {remaining_count}）",
            detail={"batch_id": int(batch_id), "actor": actor_username, "storage_kind": storage_kind, "restored": restored, "failed": failed, "remaining_count": remaining_count, "errors": errors[:20]},
        )
        audit.write_audit_log(db, actor_user_id=actor_user_id, action="organize_hub.manual_organize.rollback", target_type="manual_organize_batch", target_id=str(batch_id), ip=ip, user_agent=user_agent, success=failed == 0)
        db.commit()

    if restored > 0:
        media_sync_hooks.sync_after_storage_mutation(None, storage_kind=storage_kind, account_id=resolved_acc_id, touched_paths=touched_paths, trigger="organize_records.manual_organize_rollback", rebuild_strm=(storage_kind == "cloud"), refresh_media=True)
    return {
        "ok": failed == 0, "batch_id": int(batch_id), "source_module": "manual_organize", "storage_kind": storage_kind,
        "restored": restored, "failed": failed, "remaining_count": remaining_count,
        "rollback_partial": bool(remaining_count > 0 and (restored > 0 or remaining_count < len(moves))),
        "errors": errors, "message": f"回滚完成：已还原 {restored} 个文件" + (f"，失败 {failed} 个（剩余 {remaining_count}）" if failed else ""),
    }


# ---------------------------------------------------------------------------
# 4. 手动刮削（三段式短会话：Phase 1 读索引/TMDB配置 → 无 DB 跑 TMDB/图片/NFO → Phase 2 短写状态）
# ---------------------------------------------------------------------------
def _fetch_tmdb_detail_detached(
    tmdb_cfg: tuple[bool, str, str, str], mem_cache: dict[tuple[str, int], dict[str, Any]],
    fetched_keys: set[tuple[str, int]], *, media_type: str, tmdb_id: int,
) -> dict[str, Any] | None:
    key = (media_type, int(tmdb_id))
    if key in mem_cache:
        return mem_cache[key]
    configured, api_key, language, _poster_lang = tmdb_cfg
    if not configured or not api_key:
        return None
    client = tmdb_cache._new_tmdb_client(api_key=api_key, language=language)
    details = client.get_movie_details(int(tmdb_id)) if media_type == "movie" else client.get_tv_details(int(tmdb_id))
    if isinstance(details, dict) and details:
        mem_cache[key] = details
        fetched_keys.add(key)
        return details
    return None


def _search_tmdb_id_detached(
    tmdb_cfg: tuple[bool, str, str, str], search_mem_cache: dict[tuple[str, str, int | None], int | None],
    *, media_type: str, query_title: str, query_year: int | None,
) -> int | None:
    """Phase 1.5 无 DB 去重搜片：按 (media_type, title, year) 搜，带年份未命中时自动无年份兜底一次。"""
    q_title = str(query_title or "").strip()
    configured, api_key, language, _poster_lang = tmdb_cfg
    if not q_title or media_type not in ("movie", "tv") or not configured or not api_key:
        return None
    yr_int = int(query_year) if query_year else None
    key = (media_type, q_title.casefold(), yr_int)
    if key in search_mem_cache:
        return search_mem_cache[key]
    client = tmdb_cache._new_tmdb_client(api_key=api_key, language=language)
    search_fn = (getattr(client, "search_movie_all", None) or getattr(client, "search_movie", None)) if media_type == "movie" else (getattr(client, "search_tv_all", None) or getattr(client, "search_tv", None))
    if not callable(search_fn):
        search_mem_cache[key] = None
        return None
    found_id: int | None = None
    try:
        yr_arg = str(yr_int) if yr_int else None
        cands = search_fn(q_title, year=yr_arg) or []
        if not cands and yr_arg is not None:
            no_yr_key = (media_type, q_title.casefold(), None)
            found_id = search_mem_cache[no_yr_key] if no_yr_key in search_mem_cache else None
            if no_yr_key not in search_mem_cache:
                cands = search_fn(q_title, year=None) or []
        if found_id is None and cands and isinstance(cands[0], dict) and cands[0].get("id"):
            found_id = int(cands[0]["id"])
    except Exception as exc:
        logger.warning("detached tmdb search failed mt=%s title=%s year=%s err=%s", media_type, q_title, yr_int, exc)
    search_mem_cache[key] = found_id
    if yr_int is not None and found_id is not None:
        search_mem_cache.setdefault((media_type, q_title.casefold(), None), found_id)
    return found_id


def _persist_tmdb_cache_entries(
    db: Any, *, tmdb_cfg: tuple[bool, str, str, str],
    mem_cache: dict[tuple[str, int], dict[str, Any]], fetched_keys: set[tuple[str, int]],
) -> None:
    """Phase 2 短写：将 Phase 1.5 新拉取的 TMDB 详情回写 TMDBMediaCache。"""
    if not fetched_keys:
        return
    from app.models.tmdb_media_cache import TMDBMediaCache

    lang = str(tmdb_cfg[2] or "zh-CN").strip()[:16] or "zh-CN"
    plang = str(tmdb_cfg[3] or lang or "zh-CN").strip()[:16] or lang
    now_c = tmdb_cache._now()
    for mt_k, tid_k in sorted(fetched_keys):
        details = mem_cache.get((mt_k, tid_k)) if mt_k in ("movie", "tv") else None
        if not isinstance(details, dict) or not details:
            continue
        summary = tmdb_cache._extract_summary(details, media_type=mt_k)  # type: ignore[arg-type]
        exp_at = tmdb_cache.compute_expires_at(details, media_type=mt_k, now=now_c, fail_count=0)  # type: ignore[arg-type]
        payload_str = json.dumps(details, ensure_ascii=False)
        try:
            with db.begin_nested():
                existing = db.scalars(select(TMDBMediaCache).where(TMDBMediaCache.media_type == mt_k, TMDBMediaCache.tmdb_id == int(tid_k), TMDBMediaCache.language == lang, TMDBMediaCache.poster_language == plang).limit(1)).first()
                if existing is not None:
                    existing.payload_json, existing.fetched_at, existing.expires_at = payload_str, now_c, exp_at
                    existing.fail_count, existing.last_error, existing.refresh_in_progress, existing.refresh_started_at = 0, None, False, None
                    for col, val in summary.items():
                        setattr(existing, col, val)
                else:
                    db.add(TMDBMediaCache(media_type=mt_k, tmdb_id=int(tid_k), language=lang, poster_language=plang, payload_json=payload_str, fetched_at=now_c, expires_at=exp_at, fail_count=0, last_error=None, refresh_in_progress=False, refresh_started_at=None, **summary))
        except Exception as exc:
            logger.debug("manual_scrape persist TMDBMediaCache skipped %s:%s err=%s", mt_k, tid_k, exc)


def _enrich_strm_snaps_offline(
    items_snap: list[dict[str, Any]], *, strm_root: Path, eff_mt: str,
    tmdb_id: int | None, global_words: list[dict[str, Any]],
) -> None:
    """Phase 1 离线预识别（0 外网 I/O）：消费 {tmdbid=...}、识别词 tmdb_bind/集偏移与本地 .nfo。"""
    if tmdb_id:
        return
    root_res = strm_root.resolve()
    for snap in items_snap:
        if snap["tmdb_id"] and snap["media_type"] in ("movie", "tv"):
            continue
        nfo_dir = str((root_res / snap["dir_rel"]).resolve()) if snap["dir_rel"] else str(root_res)
        mt_hint = eff_mt if eff_mt in ("movie", "tv") else (snap["media_type"] if snap["media_type"] in ("movie", "tv") else "auto")
        id_res = identify.identify_file(None, file_name=snap["file_name"], parent_dir=snap["dir_rel"], directory_title=identify.work_title_from_parent(snap["dir_rel"]), media_type_hint=mt_hint, use_tmdb=False, ai_enabled=False, global_words=global_words, local_nfo_dir=nfo_dir)  # type: ignore[arg-type]
        if snap["media_type"] not in ("movie", "tv") and id_res.media_type in ("movie", "tv"):
            snap["media_type"] = id_res.media_type
        if not snap["tmdb_id"] and id_res.tmdb_id and str(id_res.tmdb_id).isdigit():
            snap["tmdb_id"] = int(id_res.tmdb_id)
        if not snap["locked"]:
            if id_res.title:
                snap["title"] = str(id_res.title)[:500]
            if id_res.year is not None:
                snap["year"] = int(id_res.year)
            if id_res.season is not None:
                snap["season"] = int(id_res.season)
            if id_res.episode is not None:
                snap["episode"] = int(id_res.episode)


def _scrape_strm_items_detached(
    *,
    items_snap: list[dict[str, Any]],
    strm_root: Path,
    eff_mt: str,
    tmdb_id: int | None,
    title: str,
    year: int | None,
    overwrite: bool,
    download_images: bool,
    tmdb_cfg: tuple[bool, str, str, str],
    mem_cache: dict[tuple[str, int], dict[str, Any]],
    fetched_keys: set[tuple[str, int]],
) -> tuple[list[dict[str, Any]], int, int, int, list[str], set[str]]:
    """Phase 1.5 零 DB 执行 STRM 刮削（TMDB API + 图片下载 + NFO 落盘期间 active_conns == 0）。"""
    from app.services.strm_scrape.batch_engine import derive_show_dir_rel

    root_res = strm_root.resolve()
    tvshow_written: set[str] = set()
    artwork_done: set[str] = set()
    search_mem_cache: dict[tuple[str, str, int | None], int | None] = {}
    scraped_dirs: set[str] = set()
    updates: list[dict[str, Any]] = []
    scraped, skipped, failed = 0, 0, 0
    errors: list[str] = []
    try:
        for snap in items_snap:
            target_mt = eff_mt if eff_mt in ("movie", "tv") else (snap["media_type"] if snap["media_type"] in ("movie", "tv") else "tv")
            target_tid = int(tmdb_id) if tmdb_id else (int(snap["tmdb_id"]) if snap["tmdb_id"] else None)
            if not target_tid:
                q_title = (title.strip() if title.strip() else "") or str(snap["title"] or "").strip() or identify.work_title_from_parent(snap["dir_rel"]) or Path(snap["file_name"]).stem
                q_year = year if year is not None else snap["year"]
                target_tid = _search_tmdb_id_detached(tmdb_cfg, search_mem_cache, media_type=target_mt, query_title=q_title, query_year=q_year)
            if not target_tid:
                failed += 1
                err = "未能匹配到 TMDB ID"
                errors.append(f"{snap['file_name']}: {err}")
                updates.append({"id": snap["id"], "status": "failed", "error": err})
                continue
            full_strm = (strm_root / snap["rel_path"]).resolve()
            if root_res not in full_strm.parents:
                failed += 1
                errors.append(f"{snap['file_name']}: 路径越界，已拒绝写入")
                updates.append({"id": snap["id"], "status": "failed", "error": "路径越界，已拒绝写入"})
                continue
            has_nfo_pre, _ = strm_scraper._check_nfo_and_poster(strm_root, snap["rel_path"], target_mt)
            if not overwrite and not tmdb_id and has_nfo_pre:
                skipped += 1
                continue
            try:
                details = _fetch_tmdb_detail_detached(tmdb_cfg, mem_cache, fetched_keys, media_type=target_mt, tmdb_id=target_tid)
            except Exception as exc:
                failed += 1
                err = f"获取 TMDB 详情失败：{exc}"
                errors.append(f"{snap['file_name']}: {err}")
                updates.append({"id": snap["id"], "status": "failed", "error": err})
                continue
            if not isinstance(details, dict):
                failed += 1
                err = "TMDB 未配置或未拉取到详情"
                errors.append(f"{snap['file_name']}: {err}")
                updates.append({"id": snap["id"], "status": "failed", "error": err})
                continue
            tmdb_title = str(details.get("title") or details.get("name") or "").strip()
            eff_title = (title.strip() if tmdb_id and title.strip() else "") or tmdb_title or str(snap["title"] or "").strip()
            eff_year = year if (tmdb_id and year is not None) else snap["year"]
            if not snap["locked"] and not (tmdb_id and year is not None):
                dstr = str(details.get("release_date") or details.get("first_air_date") or "")
                if len(dstr) >= 4 and dstr[:4].isdigit():
                    eff_year = int(dstr[:4])
            base_meta = json.dumps(
                {
                    "overview": str(details.get("overview") or "")[:500],
                    "vote_average": details.get("vote_average"),
                    "genres": [g.get("name") for g in (details.get("genres") or []) if isinstance(g, dict)][:6],
                },
                ensure_ascii=False,
            )
            proxy = SimpleNamespace(
                title=eff_title[:500], year=eff_year,
                season=snap["season"], episode=snap["episode"], tmdb_id=target_tid,
                file_name=snap["file_name"], rel_path=snap["rel_path"], dir_rel=snap["dir_rel"],
            )
            try:
                strm_scraper._write_single_scrape_files(
                    proxy, root=strm_root, root_resolved=root_res, full_strm=full_strm,
                    media_type=target_mt, tmdb_id=target_tid, details=details, overwrite=bool(overwrite or tmdb_id),
                    download_images=download_images, download_episode_thumbs=False,
                    tvshow_written_dirs=tvshow_written, artwork_done_dirs=artwork_done,
                )
                has_nfo, has_poster = strm_scraper._check_nfo_and_poster(strm_root, snap["rel_path"], target_mt)
                scraped += 1
                raw_d = str(snap["dir_rel"] or "").strip()
                if raw_d:
                    scraped_dirs.add(derive_show_dir_rel(raw_d) or raw_d)
                updates.append({
                    "id": snap["id"], "status": "scraped", "error": None, "media_type": target_mt, "tmdb_id": target_tid,
                    "title": eff_title[:500], "year": eff_year, "season": snap["season"], "episode": snap["episode"],
                    "locked": True if tmdb_id else snap["locked"],
                    "poster_path": str(details.get("poster_path") or "")[:500], "has_nfo": has_nfo, "has_poster": has_poster,
                    "base_meta": base_meta,
                })
            except OSError as exc:
                failed += 1
                err = f"写入本地 NFO 失败：{exc}"
                errors.append(f"{snap['file_name']}: {err}")
                updates.append({"id": snap["id"], "status": "failed", "error": err})
    finally:
        nfo_service.close_all_image_sessions()
    return updates, scraped, skipped, failed, errors, scraped_dirs


def run_manual_scrape_short_session(
    *,
    body_kwargs: dict[str, Any],
    storage_kind: str,
    target_id: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any]:
    """三段式短会话手动刮削：Phase 1 读索引/TMDB 配置并关会话 → 无 DB 跑 TMDB/封面/NFO → Phase 2 短写状态与审计。"""
    clean_paths = [manual_organize_ops._norm_path(p) for p in (body_kwargs.get("paths") or []) if str(p or "").strip()]
    if not clean_paths:
        raise bad_request("VALIDATION_ERROR", "至少需要 1 个待刮削的文件或文件夹路径")
    eff_sk = str(body_kwargs.get("storage_kind") or storage_kind or "cloud").strip().lower()
    eff_mt = str(body_kwargs.get("media_type") or "auto").strip().lower()
    if eff_mt not in ("auto", "movie", "tv"):
        eff_mt = "auto"
    tmdb_id = int(body_kwargs["tmdb_id"]) if body_kwargs.get("tmdb_id") not in (None, "") else None
    title = str(body_kwargs.get("title") or "")
    year = int(body_kwargs["year"]) if body_kwargs.get("year") not in (None, "") else None
    overwrite = bool(body_kwargs.get("overwrite", True))
    download_images = bool(body_kwargs.get("download_images", True))
    is_dirs = body_kwargs.get("is_dirs")

    with SessionLocal() as db:
        strm_root = strm_scraper.resolve_strm_root(db)
        global_words = identify_words.get_global_identify_words(db)
        items_snap: list[dict[str, Any]] = []
        if strm_root.is_dir():
            try:
                strm_scraper.refresh_index(db, strm_root=str(strm_root))
                db.commit()
            except Exception as exc:
                logger.warning("run_manual_scrape refresh_index warning: %s", exc)
            strm_root_res = strm_root.resolve()
            matched_rels: set[str] = set()
            pseudo_records: list[dict[str, Any]] = []
            for idx, p_str in enumerate(clean_paths):
                dir_flag = bool(is_dirs[idx]) if (is_dirs and idx < len(is_dirs)) else False
                if eff_sk == "local":
                    try:
                        validate_local_organize_path(p_str, field_name="paths")
                        cand = Path(p_str).resolve()
                        if cand == strm_root_res or strm_root_res in cand.parents:
                            rel = "" if cand == strm_root_res else cand.relative_to(strm_root_res).as_posix()
                            if cand.is_dir():
                                stmt = select(StrmScrapeItem)
                                if rel:
                                    stmt = stmt.where(or_(StrmScrapeItem.dir_rel == rel, StrmScrapeItem.dir_rel.like(f"{escape_like(rel)}/%", escape="\\")))
                                for it in db.scalars(stmt.limit(500)).all():
                                    matched_rels.add(it.rel_path)
                            else:
                                matched_rels.add(rel)
                            continue
                    except Exception as exc:
                        logger.debug("run_manual_scrape local strm probe skipped path=%s err=%s", p_str, exc)
                pseudo_records.append({"target_path": p_str, "origin_path": p_str, "is_dir": dir_flag})
                if not dir_flag:
                    pseudo_records.append({"target_path": p_str, "origin_path": p_str, "is_dir": True})
            if pseudo_records:
                for hit in organize_records.find_matching_strm_files(db, pseudo_records):
                    try:
                        matched_rels.add(hit.resolve().relative_to(strm_root_res).as_posix())
                    except ValueError as rel_exc:
                        logger.debug("run_manual_scrape skip out-of-root hit=%s err=%s", hit, rel_exc)
                        continue
            if matched_rels:
                for offset in range(0, len(matched_rels), 200):
                    chunk = list(matched_rels)[offset : offset + 200]
                    for it in db.scalars(select(StrmScrapeItem).where(StrmScrapeItem.rel_path.in_(chunk))).all():
                        items_snap.append({
                            "id": int(it.id), "media_type": str(it.media_type or ""), "tmdb_id": it.tmdb_id,
                            "title": str(it.title or ""), "year": it.year, "season": it.season, "episode": it.episode,
                            "rel_path": str(it.rel_path or ""), "dir_rel": str(it.dir_rel or ""),
                            "file_name": str(it.file_name or ""), "locked": bool(it.locked),
                        })
        _enrich_strm_snaps_offline(items_snap, strm_root=strm_root, eff_mt=eff_mt, tmdb_id=tmdb_id, global_words=global_words)
        tmdb_cfg = tmdb_cache._get_runtime_tmdb_config(db)
        mem_cache: dict[tuple[str, int], dict[str, Any]] = {}
        from app.models.tmdb_media_cache import TMDBMediaCache
        wanted_pairs = {(eff_mt if eff_mt in ("movie", "tv") else (s["media_type"] or "tv"), int(tmdb_id or s["tmdb_id"])) for s in items_snap if (tmdb_id or s["tmdb_id"])}
        if tmdb_id and eff_mt in ("movie", "tv"):
            wanted_pairs.add((eff_mt, int(tmdb_id)))
        for mt_k, tid_k in wanted_pairs:
            crow = db.scalars(select(TMDBMediaCache).where(TMDBMediaCache.media_type == mt_k, TMDBMediaCache.tmdb_id == tid_k).order_by(TMDBMediaCache.updated_at.desc()).limit(1)).first()
            if crow is not None and crow.payload_json:
                try:
                    parsed = json.loads(crow.payload_json)
                    if isinstance(parsed, dict):
                        mem_cache[(mt_k, tid_k)] = parsed
                except (TypeError, ValueError) as exc:
                    logger.debug("run_manual_scrape parse tmdb cache skipped key=%s:%s err=%s", mt_k, tid_k, exc)

    # Phase 1.5: 零 DB 执行刮削（TMDB API / 封面下载 / NFO 落盘期间 active_conns == 0）
    fetched_keys: set[tuple[str, int]] = set()
    if items_snap:
        updates, scraped, skipped, failed, errors, scraped_dirs = _scrape_strm_items_detached(
            items_snap=items_snap, strm_root=strm_root, eff_mt=eff_mt, tmdb_id=tmdb_id,
            title=title, year=year, overwrite=overwrite, download_images=download_images,
            tmdb_cfg=tmdb_cfg, mem_cache=mem_cache, fetched_keys=fetched_keys,
        )
        from app.services.strm_scrape.ai_assist import extract_identify_source, merge_metadata_identify_source

        with SessionLocal() as db:
            now_dt = strm_scraper._now()
            for u in updates:
                row_it = db.get(StrmScrapeItem, int(u["id"]))
                if row_it is None:
                    continue
                row_it.status = u["status"]
                row_it.error = u.get("error")
                if u["status"] == "scraped":
                    row_it.media_type = u["media_type"]
                    row_it.tmdb_id = u["tmdb_id"]
                    if u.get("title"):
                        row_it.title = u["title"]
                    if u.get("year") is not None:
                        row_it.year = u["year"]
                    if u.get("season") is not None:
                        row_it.season = u["season"]
                    if u.get("episode") is not None:
                        row_it.episode = u["episode"]
                    row_it.locked = bool(u.get("locked"))
                    if u.get("poster_path"):
                        row_it.poster_path = u["poster_path"]
                    row_it.has_nfo = bool(u.get("has_nfo"))
                    row_it.has_poster = bool(u.get("has_poster"))
                    row_it.scraped_at = now_dt
                    if tmdb_id:
                        keep_src = "manual"
                    else:
                        ex_src = extract_identify_source(row_it.metadata_json, status="scraped", tmdb_id=u["tmdb_id"])
                        keep_src = ex_src if ex_src in ("ai_hit", "manual") else "tmdb"
                    row_it.metadata_json = merge_metadata_identify_source(u.get("base_meta"), keep_src, preserve_sticky=False)
            _persist_tmdb_cache_entries(db, tmdb_cfg=tmdb_cfg, mem_cache=mem_cache, fetched_keys=fetched_keys)
            audit.write_audit_log(db, actor_user_id=actor_user_id, action="organize_hub.manual_scrape", target_type=storage_kind, target_id=target_id[:120], ip=ip, user_agent=user_agent, success=failed == 0)
            db.commit()
        if scraped > 0:
            if scraped_dirs:
                strm_scraper._enqueue_emby_refresh_for_scraped_dirs(strm_root, scraped_dirs, trigger="manual_scrape")
            emit_simple_mutation(source="manual_scrape", ops=["create"], strm_rel_paths=[s["rel_path"] for s in items_snap[:64] if s["rel_path"]], storage_kind="local", rebuild_strm=False, refresh_media=True)
        return {"ok": failed == 0, "mode": "strm", "matched": len(items_snap), "scraped": scraped, "skipped": skipped, "failed": failed, "errors": errors[:20], "message": f"刮削完成：命中 {len(items_snap)} 个 STRM（成功 {scraped} / 跳过 {skipped} / 失败 {failed}）"}

    if eff_sk == "local":
        local_res = _scrape_local_videos_detached(
            clean_paths=clean_paths, eff_mt=eff_mt, tmdb_id=tmdb_id, title=title, year=year,
            overwrite=overwrite, download_images=download_images, tmdb_cfg=tmdb_cfg, mem_cache=mem_cache,
            fetched_keys=fetched_keys, global_words=global_words,
            storage_kind=storage_kind, target_id=target_id, actor_user_id=actor_user_id, ip=ip, user_agent=user_agent,
        )
        if local_res is not None:
            return local_res

    _write_audit_short(actor_user_id=actor_user_id, action="organize_hub.manual_scrape", target_type=storage_kind, target_id=target_id, ip=ip, user_agent=user_agent, success=False)
    return {"ok": False, "mode": "strm" if eff_sk == "cloud" else "local", "matched": 0, "scraped": 0, "skipped": 0, "failed": 0, "errors": [], "message": "未在本地 STRM 目录中找到对应的 .strm 文件，请先生成 STRM 后再刮削" if eff_sk == "cloud" else "目标路径下未找到可刮削的 .strm 或视频文件"}


def _scrape_local_videos_detached(
    *,
    clean_paths: list[str],
    eff_mt: str,
    tmdb_id: int | None,
    title: str,
    year: int | None,
    overwrite: bool,
    download_images: bool,
    tmdb_cfg: tuple[bool, str, str, str],
    mem_cache: dict[tuple[str, int], dict[str, Any]],
    fetched_keys: set[tuple[str, int]],
    global_words: list[dict[str, Any]],
    storage_kind: str,
    target_id: str,
    actor_user_id: int | None,
    ip: str | None,
    user_agent: str | None,
) -> dict[str, Any] | None:
    """Phase 1.5 零 DB 执行本地非 STRM 视频目录直刮。"""
    local_videos: list[Path] = []
    for p_str in clean_paths:
        validate_local_organize_path(p_str, field_name="paths")
        p_obj = Path(p_str)
        if p_obj.is_file() and p_obj.suffix.lower() in VIDEO_EXTS:
            local_videos.append(p_obj)
        elif p_obj.is_dir():
            for cur_root, dirnames, filenames in os.walk(p_obj, followlinks=False):
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                for fname in sorted(filenames):
                    fp = Path(cur_root) / fname
                    if not fp.is_symlink() and fp.suffix.lower() in VIDEO_EXTS:
                        local_videos.append(fp)
                        if len(local_videos) >= 200:
                            break
                if len(local_videos) >= 200:
                    break
    if not local_videos:
        return None
    scraped, failed = 0, 0
    errors: list[str] = []
    search_mem_cache: dict[tuple[str, str, int | None], int | None] = {}
    try:
        for vp in local_videos:
            id_res = identify.identify_file(
                None,  # type: ignore[arg-type]
                file_name=vp.name,
                parent_dir=str(vp.parent),
                directory_title=identify.work_title_from_parent(str(vp.parent)),
                media_type_hint=eff_mt,
                use_tmdb=False,
                ai_enabled=False,
                global_words=global_words,
                local_nfo_dir=str(vp.parent),
            )
            v_mt = eff_mt if eff_mt in ("movie", "tv") else (id_res.media_type if id_res.media_type in ("movie", "tv") else "tv")
            v_tid = int(tmdb_id) if tmdb_id else (int(id_res.tmdb_id) if id_res.tmdb_id and str(id_res.tmdb_id).isdigit() else None)
            v_title = title.strip() or str(id_res.title or "").strip() or vp.stem
            v_year = year if year is not None else id_res.year
            if not v_tid:
                v_tid = _search_tmdb_id_detached(tmdb_cfg, search_mem_cache, media_type=v_mt, query_title=v_title, query_year=v_year)
            if not v_tid or v_mt not in ("movie", "tv"):
                failed += 1
                errors.append(f"未能匹配到 TMDB ID：{vp.name}")
                continue
            try:
                details = _fetch_tmdb_detail_detached(tmdb_cfg, mem_cache, fetched_keys, media_type=v_mt, tmdb_id=v_tid)
            except Exception as exc:
                failed += 1
                errors.append(f"获取 TMDB 详情失败：{exc}")
                continue
            if not isinstance(details, dict):
                failed += 1
                errors.append(f"TMDB 未配置或未拉取到详情（ID={v_tid}）")
                continue
            proxy_v = SimpleNamespace(title=str(details.get("title") or details.get("name") or v_title), year=v_year, season=id_res.season if v_mt == "tv" else None, episode=id_res.episode if v_mt == "tv" else None, tmdb_id=v_tid, file_name=vp.name, target_name=vp.name, origin_name=vp.name)
            try:
                if v_mt == "movie":
                    nfo_p = vp.parent / "movie.nfo"
                    if overwrite or not nfo_p.exists():
                        nfo_p.write_bytes(nfo_service.render_movie_nfo(proxy_v, details))
                    if download_images:
                        nfo_service.download_artwork_for_dir(vp.parent, details, overwrite=overwrite)
                else:
                    show_d = vp.parent.parent if vp.parent.name.lower().startswith("season") else vp.parent
                    if overwrite or not (show_d / "tvshow.nfo").exists():
                        (show_d / "tvshow.nfo").write_bytes(nfo_service.render_tvshow_nfo(proxy_v, details))
                    if overwrite or not (vp.parent / f"{vp.stem}.nfo").exists():
                        (vp.parent / f"{vp.stem}.nfo").write_bytes(nfo_service.render_episode_nfo(proxy_v, details))
                    if download_images:
                        nfo_service.download_artwork_for_dir(show_d, details, overwrite=overwrite)
                scraped += 1
            except OSError as exc:
                failed += 1
                errors.append(f"写入本地 NFO 失败：{exc}")
    finally:
        nfo_service.close_all_image_sessions()
    with SessionLocal() as db:
        _persist_tmdb_cache_entries(db, tmdb_cfg=tmdb_cfg, mem_cache=mem_cache, fetched_keys=fetched_keys)
        audit.write_audit_log(db, actor_user_id=actor_user_id, action="organize_hub.manual_scrape", target_type=storage_kind, target_id=target_id[:120], ip=ip, user_agent=user_agent, success=failed == 0)
        db.commit()
    if scraped > 0:
        emit_simple_mutation(source="manual_scrape", ops=["create"], paths=[str(vp) for vp in local_videos[:64]], storage_kind="local", rebuild_strm=False, refresh_media=True)
    return {"ok": failed == 0, "mode": "local_video", "matched": len(local_videos), "scraped": scraped, "skipped": 0, "failed": failed, "errors": errors[:20], "message": f"本地目录刮削完成：命中 {len(local_videos)} 个视频（成功 {scraped} / 失败 {failed}）"}
