"""Issue #15 Emby/Jellyfin 同步闭环辅助模块：路径映射告警、全新作品库刷新兜底与三端删除直删条目。"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Sequence

from app.services.media_post.drivers.emby import Emby

logger = logging.getLogger(__name__)

_VF_CACHE_LOCK = threading.Lock()
_VF_CACHE_TTL_SEC = 300.0
_VF_CACHE: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}

_NEW_WORK_COOLDOWN_LOCK = threading.Lock()
_NEW_WORK_COOLDOWN_SEC = 30.0
_NEW_WORK_COOLDOWN: dict[tuple[str, str], float] = {}


def clear_emby_sync_caches_for_tests() -> None:
    """隔离测试前清空进程内 VirtualFolders 缓存与新剧刷库防抖冷却。"""
    with _VF_CACHE_LOCK:
        _VF_CACHE.clear()
    with _NEW_WORK_COOLDOWN_LOCK:
        _NEW_WORK_COOLDOWN.clear()


def _norm_path(raw: Any) -> str:
    return str(raw or "").strip().replace("\\", "/").rstrip("/")


def get_cached_emby_virtual_folders(url: str, token: str, *, force_refresh: bool = False) -> list[dict[str, Any]]:
    """5 分钟轻量缓存 Emby VirtualFolders，避免频繁局部刷新重复打远端接口。"""
    base = str(url or "").strip().rstrip("/")
    tok = str(token or "").strip()
    if not base or not tok:
        return []
    key = (base, tok)
    now = time.monotonic()
    if not force_refresh:
        with _VF_CACHE_LOCK:
            cached = _VF_CACHE.get(key)
            if cached is not None and now < cached[0]:
                return list(cached[1])
    plugin = Emby(url=base, token=tok, probe=False)
    folders = plugin.list_virtual_folders()
    if folders:
        with _VF_CACHE_LOCK:
            _VF_CACHE[key] = (now + _VF_CACHE_TTL_SEC, list(folders))
    return folders


def _path_matches_location(mapped_path: str, location: str) -> bool:
    mp = _norm_path(mapped_path).casefold()
    loc = _norm_path(location).casefold()
    if not mp or not loc:
        return False
    return mp == loc or mp.startswith(loc + "/") or loc.startswith(mp + "/")


def check_emby_mapping_warning(
    url: str,
    token: str,
    mapped_paths: Sequence[str],
    *,
    path_prefix: Any = None,
    strm_path_map: Any = None,
    strm_root_dir: str | None = None,
    virtual_folders: list[dict[str, Any]] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """核验即将发往 Emby 的映射路径是否落入 Emby VirtualFolders，杜绝 path_prefix 为空静默 204 假绿。"""
    folders = virtual_folders if virtual_folders is not None else get_cached_emby_virtual_folders(url, token)
    clean_mapped = [_norm_path(p) for p in (mapped_paths or ()) if _norm_path(p)]
    if not clean_mapped:
        return None, folders

    locations: list[str] = []
    for f in folders:
        for lp in f.get("paths") or []:
            np = _norm_path(lp)
            if np and np not in locations:
                locations.append(np)

    has_mapping_cfg = bool(_norm_path(path_prefix)) or bool(strm_path_map)
    if locations:
        any_hit = any(
            _path_matches_location(mp, loc)
            for mp in clean_mapped
            for loc in locations
        )
        if not any_hit:
            sample = clean_mapped[0]
            if not has_mapping_cfg:
                return (
                    f"未配置 Emby 路径前缀或 STRM 路径映射，已发送容器路径 {sample}，但 Emby 媒体库目录为 "
                    f"({', '.join(locations[:4])})；Emby 返回 204 不会实际扫描，请补全「路径前缀」或「STRM 路径映射」",
                    folders,
                )
            return (
                f"映射路径 {sample} 未命中任何 Emby 媒体库目录（{', '.join(locations[:4])}），"
                "请核对「路径前缀」或「STRM 路径映射」",
                folders,
            )
    elif not has_mapping_cfg:
        root = _norm_path(strm_root_dir) or "/strm"
        if any(mp == root or mp.startswith(root + "/") for mp in clean_mapped):
            logger.debug(
                "Emby target url=%s has empty path_prefix/strm_path_map and VirtualFolders unavailable; paths=%s",
                url,
                clean_mapped[:3],
            )
    return None, folders


def _try_acquire_cooldown(url: str, scope_id: str) -> bool:
    key = (str(url or "").strip().rstrip("/"), str(scope_id or "root"))
    now = time.monotonic()
    with _NEW_WORK_COOLDOWN_LOCK:
        exp = _NEW_WORK_COOLDOWN.get(key, 0.0)
        if now < exp:
            return False
        _NEW_WORK_COOLDOWN[key] = now + _NEW_WORK_COOLDOWN_SEC
        return True


def delete_emby_dead_items_for_dirs(
    url: str,
    token: str,
    mapped_dirs: Sequence[str],
    *,
    path_prefix: Any = None,
    strm_root_dir: str | None = None,
) -> dict[str, Any]:
    """Hermes patch 2026-12-18: 清理路径已不在磁盘上的 Emby Series/Movie 幽灵条目。

    场景：夸克→移动 同步后删源，临时 STRM 目录已删，但 Emby 仍保留 Series 条目，
    其图片指向已删 sidecar → 客户端请求 404 → 封面黑。局部刷新时顺带清掉这些死条目。
    """
    import os

    out: dict[str, Any] = {"checked": 0, "deleted_ids": [], "deleted_count": 0}
    clean: list[str] = []
    for raw in mapped_dirs or ():
        nd = _norm_path(raw)
        if nd and nd not in clean:
            clean.append(nd)
    if not url or not token or not clean:
        return out
    plugin = Emby(url=str(url).strip(), token=str(token).strip(), probe=False)
    try:
        uid = plugin._resolve_visible_user_id()
    except Exception:
        uid = ""
    root_txt = _norm_path(strm_root_dir) if strm_root_dir else ""
    prefix_txt = _norm_path(path_prefix) if path_prefix else ""
    for nd in clean[:10]:
        local = nd
        if prefix_txt and root_txt and (nd == prefix_txt or nd.startswith(prefix_txt + "/")):
            local = root_txt + nd[len(prefix_txt):]
        out["checked"] += 1
        try:
            if os.path.exists(local):
                continue
        except Exception:
            pass
        params = {
            "Recursive": "true",
            "IncludeItemTypes": "Series,Movie",
            "Fields": "Path",
            "Path": nd,
            "Limit": 20,
        }
        endpoints = [f"/Users/{uid}/Items", "/Items"] if uid else ["/Items"]
        items = None
        for ep in endpoints:
            try:
                resp = plugin._emby_request("GET", ep, headers=plugin._auth_headers(), params=params, timeout=10)
                ctype = str(resp.headers.get("Content-Type") or "")
                if resp.status_code == 200 and "application/json" in ctype:
                    data = resp.json()
                    items = data.get("Items") if isinstance(data, dict) else None
                    break
            except Exception:
                continue
        for it in items or []:
            if not isinstance(it, dict):
                continue
            iid = str(it.get("Id") or "").strip()
            ipath = _norm_path(str(it.get("Path") or ""))
            if not iid or ipath.casefold() != nd.casefold():
                continue
            try:
                r2 = plugin._emby_request("DELETE", f"/Items/{iid}", headers=plugin._auth_headers(), timeout=15)
                if r2.status_code in (200, 204):
                    out["deleted_ids"].append(iid)
            except Exception:
                continue
    out["deleted_count"] = len(out["deleted_ids"])
    return out


def ensure_emby_new_work_indexed(
    url: str,
    token: str,
    mapped_created_dirs: Sequence[str],
    *,
    virtual_folders: list[dict[str, Any]] | None = None,
    library_id_or_path: str = "",
    mapping_warning: str | None = None,
) -> dict[str, Any]:
    """全新作品目录首次入库保护：当 Emby 中尚未建立 Series/Movie 时，自动补发对应媒体库 Refresh（30s 防抖）。"""
    result: dict[str, Any] = {"checked": 0, "missing_dirs": [], "triggered": False, "library_ids": [], "mode": "none"}
    if mapping_warning or not mapped_created_dirs or not url or not token:
        return result

    plugin = Emby(url=str(url).strip(), token=str(token).strip(), probe=False)
    missing_dirs: list[str] = []
    seen_dirs: set[str] = set()
    for raw_dir in mapped_created_dirs:
        nd = _norm_path(raw_dir)
        if not nd or nd in seen_dirs:
            continue
        seen_dirs.add(nd)
        if len(seen_dirs) > 5:
            break
        result["checked"] += 1
        exists = plugin.has_media_at_path(nd)
        if exists is False:
            missing_dirs.append(nd)

    result["missing_dirs"] = missing_dirs
    if not missing_dirs:
        return result

    folders = virtual_folders if virtual_folders is not None else get_cached_emby_virtual_folders(url, token)
    matched_lib_ids: list[str] = []
    for md in missing_dirs:
        for f in folders:
            lid = str(f.get("id") or "").strip()
            if not lid or lid in matched_lib_ids:
                continue
            if any(_path_matches_location(md, lp) for lp in (f.get("paths") or [])):
                matched_lib_ids.append(lid)

    if not matched_lib_ids and library_id_or_path:
        matched_lib_ids = [
            piece.strip()
            for piece in str(library_id_or_path).replace(";", ",").split(",")
            if piece.strip()
        ]

    if matched_lib_ids:
        refreshed_ids: list[str] = []
        for lid in matched_lib_ids:
            if not _try_acquire_cooldown(url, f"lib:{lid}"):
                continue
            scan_fn = getattr(plugin, "scan_library", None) or plugin.refresh
            if scan_fn(lid):
                refreshed_ids.append(lid)
        result["library_ids"] = refreshed_ids
        result["triggered"] = bool(refreshed_ids)
        result["mode"] = "library_item_refresh" if refreshed_ids else "cooldown_skipped"
        return result

    if _try_acquire_cooldown(url, "full_root"):
        ok_full = plugin.refresh_library_root()
        result["triggered"] = bool(ok_full)
        result["mode"] = "full_library_refresh" if ok_full else "failed"
    else:
        result["mode"] = "cooldown_skipped"
    return result


def delete_emby_items_for_strm_paths(
    url: str,
    token: str,
    deleted_strm_paths: Sequence[str],
    *,
    strm_root_dir: str | None = None,
    path_prefix: Any = None,
    strm_path_map: Any = None,
    apply_mapping_fn: Any = None,
) -> dict[str, Any]:
    """三端删除联动 Emby：把本地已删 .strm 精确映射为 Emby 路径后执行 DELETE /emby/Items/{id}。"""
    empty: dict[str, Any] = {
        "attempted": 0,
        "deleted_ids": [],
        "deleted_count": 0,
        "matched_paths": [],
        "permission_denied": False,
        "errors": [],
    }
    if not url or not token or not deleted_strm_paths:
        return empty

    mapped_strms: list[str] = []
    seen: set[str] = set()
    for raw_p in deleted_strm_paths:
        if not _norm_path(raw_p):
            continue
        mp = (
            apply_mapping_fn(
                raw_p,
                strm_root_dir=strm_root_dir,
                path_prefix=path_prefix,
                strm_path_map=strm_path_map,
            )
            if callable(apply_mapping_fn)
            else _norm_path(raw_p)
        )
        if mp and mp.lower().endswith(".strm") and mp not in seen:
            seen.add(mp)
            mapped_strms.append(mp)

    if not mapped_strms:
        return empty

    # Emby DELETE /Items/{id} 在 .strm 的父目录已被 STRM 空目录清理删掉时会报
    # 「Could not find a part of the path」而删不掉库条目；临时补回缺失的父目录，
    # 删除成功后再把临时目录清掉（仅限 strm_root_dir 沙箱内）。
    created_dirs: list[Any] = []
    try:
        from pathlib import Path

        from app.core.net_safety import is_path_within

        root_txt = str(strm_root_dir or "").strip()
        if root_txt:
            root_p = Path(root_txt)
            for raw_p in deleted_strm_paths:
                n = str(raw_p or "").strip().replace("\\", "/")
                if not n:
                    continue
                if n.startswith("/"):
                    cand = Path(n)
                else:
                    cand = root_p / n.lstrip("/")
                parent = cand.parent
                try:
                    if not (parent == root_p or is_path_within(parent, root_p, strict_child=True)):
                        continue
                except Exception:
                    continue
                missing: list[Any] = []
                cur = parent
                while cur != root_p and not cur.exists() and is_path_within(cur, root_p, strict_child=True):
                    missing.append(cur)
                    cur = cur.parent
                for d in reversed(missing):
                    try:
                        d.mkdir()
                        created_dirs.append(d)
                    except OSError:
                        pass
    except Exception as prep_exc:
        logger.debug("prepare missing strm parent dirs skipped: %s", prep_exc)

    try:
        plugin = Emby(url=str(url).strip(), token=str(token).strip(), probe=False)
        del_res = plugin.delete_items_by_paths(mapped_strms)
    finally:
        for d in reversed(created_dirs):
            try:
                d.rmdir()
            except OSError:
                pass
    return {
        "attempted": len(mapped_strms),
        **del_res,
    }
