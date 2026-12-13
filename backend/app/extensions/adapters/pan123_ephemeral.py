"""v3.2.1 (P0-6): 123 网盘 403 download err: 50006 零流量秒传临时副本绕过与延迟安全 GC。

核心机制（100% 对照生产实测验证）：
1. 在账号根目录下懒建独立隐藏目录 `/_cloudautostrm_play_tmp`（已从 lsdir_cache 与 STRM 扫盘默认排除）；
2. 凭源文件 `(etag, size)` 复用 `Pan123Adapter._reuse_file` 零流量秒传出全新文件记录 `play-<24hex>-<原文件名>`，
   改变 123 边缘签链参数 (`bzs/p0`)，再沿 `auto_redirect=0` HTTP 210 解出 `cjjd19.com` 边缘直链；
3. 同一 `(account_id, etag, size)` 在 TTL 窗口（15 min）内复用同一临时副本，防止 Seek 狂建文件；
4. 延迟 GC（2 小时无访问才回收）严格执行双白名单校验：仅限 `_cloudautostrm_play_tmp` 目录内且文件名匹配 `^play-[0-9a-f]{24}-.+`。
"""

from __future__ import annotations

import logging
import os
import re
import secrets
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

PAN123_EPHEMERAL_DIR_NAME = "_cloudautostrm_play_tmp"
PAN123_EPHEMERAL_EXCLUDED_DIR_NAMES = frozenset({"_cloudautostrm_play_tmp", ".cloudautostrm_play_tmp"})
PAN123_EPHEMERAL_PLAY_MODES = ("auto_on_50006", "always", "off")
DEFAULT_PAN123_EPHEMERAL_PLAY_MODE = "auto_on_50006"
PAN123_EPHEMERAL_NAME_RE = re.compile(r"^play-[0-9a-f]{24}-.+$")

EPHEMERAL_REUSE_TTL_SEC = 900.0
EPHEMERAL_GC_RETENTION_SEC = 7200.0
EPHEMERAL_GC_MIN_INTERVAL_SEC = 600.0
RISK_50006_HINT_TTL_SEC = 1800.0
_MAX_CACHE_ENTRIES = 1024

_LOCK = threading.Lock()
# (account_id, fid_str) -> expires_at_monotonic
_RISK_50006_HINTS: dict[tuple[int, str], float] = {}
# account_id -> tmp_dir_fid (int)
_TMP_DIR_FID_CACHE: dict[int, int] = {}
# (account_id, etag, size) -> {"fid": int, "name": str, "s3_key_flag": str, "expires_at": float, "last_used_at": float}
_REUSE_CACHE: dict[tuple[int, str, int], dict[str, Any]] = {}
# (account_id, temp_fid) -> {"name": str, "last_used_at": float}
_GC_TRACKED: dict[tuple[int, int], dict[str, Any]] = {}
# account_id -> last_gc_monotonic
_LAST_GC_AT: dict[int, float] = {}


def reset_ephemeral_play_state() -> None:
    """仅供单元测试重置进程内缓存状态。"""
    with _LOCK:
        _RISK_50006_HINTS.clear()
        _TMP_DIR_FID_CACHE.clear()
        _REUSE_CACHE.clear()
        _GC_TRACKED.clear()
        _LAST_GC_AT.clear()


def is_50006_risk_error_text(text: Any) -> bool:
    low = str(text or "").lower()
    return "50006" in low or ("1010" in low and "download err" in low)


def mark_50006_detected(account_id: int, fid: str, *, ttl_sec: float = RISK_50006_HINT_TTL_SEC) -> None:
    aid = int(account_id or 0)
    fstr = str(fid or "").strip()
    if aid <= 0 or not fstr:
        return
    now = time.monotonic()
    with _LOCK:
        if len(_RISK_50006_HINTS) >= _MAX_CACHE_ENTRIES:
            expired = [k for k, exp in _RISK_50006_HINTS.items() if exp <= now]
            for k in expired:
                _RISK_50006_HINTS.pop(k, None)
        _RISK_50006_HINTS[(aid, fstr)] = now + max(60.0, float(ttl_sec))


def has_recent_50006(account_id: int, fid: str) -> bool:
    aid = int(account_id or 0)
    fstr = str(fid or "").strip()
    if aid <= 0 or not fstr:
        return False
    now = time.monotonic()
    with _LOCK:
        exp = _RISK_50006_HINTS.get((aid, fstr), 0.0)
        if exp > now:
            return True
        if exp > 0.0:
            _RISK_50006_HINTS.pop((aid, fstr), None)
        return False


def _sanitize_ephemeral_filename(origin_name: str) -> str:
    base = os.path.basename(str(origin_name or "video.mkv").replace("\\", "/")).strip()
    if not base or base in (".", ".."):
        base = "video.mkv"
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", base).strip(" .") or "video.mkv"
    stem, ext = os.path.splitext(cleaned)
    ext = ext[:16]
    max_stem = max(8, 160 - len(ext))
    return f"play-{secrets.token_hex(12)}-{stem[:max_stem]}{ext}"


def _ensure_ephemeral_dir_fid(adapter: Any, account_id: int) -> int:
    aid = int(account_id or 0)
    with _LOCK:
        cached = _TMP_DIR_FID_CACHE.get(aid)
        if cached and cached > 0:
            return cached

    ls_res = adapter.ls_dir("0", max_items=1000)
    if isinstance(ls_res, dict) and ls_res.get("code") == 0:
        for it in (ls_res.get("data") or {}).get("list") or []:
            if it.get("dir") and str(it.get("file_name") or "") == PAN123_EPHEMERAL_DIR_NAME:
                found_id = int(it.get("fid") or 0)
                if found_id > 0:
                    with _LOCK:
                        _TMP_DIR_FID_CACHE[aid] = found_id
                    return found_id

    mk_res = adapter._mkdir_under(0, PAN123_EPHEMERAL_DIR_NAME)
    if isinstance(mk_res, dict) and mk_res.get("code") == 0:
        data_obj = mk_res.get("data") if isinstance(mk_res.get("data"), dict) else {}
        info = data_obj.get("Info") if isinstance(data_obj.get("Info"), dict) else {}
        dir_id = int(info.get("FileId") or data_obj.get("dirID") or 0)
        if dir_id > 0:
            with _LOCK:
                _TMP_DIR_FID_CACHE[aid] = dir_id
            return dir_id

    # 二次核查（防并发建同名目录）
    ls_retry = adapter.ls_dir("0", max_items=1000)
    if isinstance(ls_retry, dict) and ls_retry.get("code") == 0:
        for it in (ls_retry.get("data") or {}).get("list") or []:
            if it.get("dir") and str(it.get("file_name") or "") == PAN123_EPHEMERAL_DIR_NAME:
                found_id = int(it.get("fid") or 0)
                if found_id > 0:
                    with _LOCK:
                        _TMP_DIR_FID_CACHE[aid] = found_id
                    return found_id
    raise RuntimeError(f"123 创建临时播放目录 {PAN123_EPHEMERAL_DIR_NAME} 失败")


def _sign_ephemeral_edge_url(
    adapter: Any,
    *,
    temp_fid: int,
    etag: str,
    temp_name: str,
    s3_key_flag: str,
    size: int,
    user_agent: str,
    allow_dispatcher_redirect: bool = False,
) -> str:
    """对秒传临时副本调用 Web download_info 签链。

    - 302 直连模式 (`allow_dispatcher_redirect=True`)：对 `vip-download-cdn.123295.com` 等调度链改写
      `auto_redirect=0 -> auto_redirect=1` 直接下发，由观众播放器用自身 IP 就近调度 `cjjd19.com`
      边缘节点，彻底避免 VPS 解 HTTP 210 签出跨 IP 边缘链引发的 Range/Seek 403 断播；
    - 服务端中转模式 (`allow_dispatcher_redirect=False`)：保持 `auto_redirect=0` 走 HTTP 210 JSON
      解出与服务端同源 IP 的 `cjjd19.com` 边缘直链。
    """
    download_url = adapter._request_web_download_info(
        temp_fid,
        etag=etag,
        file_name=temp_name,
        s3_key_flag=s3_key_flag,
        size=size,
    )
    candidate_url = adapter._decode_123_download_params(download_url)
    if allow_dispatcher_redirect and adapter._is_123_dispatcher_url(candidate_url):
        return adapter._assert_safe_public_123_url(
            adapter._rewrite_123_dispatcher_auto_redirect(candidate_url), "临时副本调度直链"
        )
    if adapter._is_123_final_edge_url(candidate_url):
        return adapter._assert_safe_public_123_url(candidate_url, "边缘直链")
    return adapter._probe_123_download_url(candidate_url, user_agent=user_agent)


def resolve_ephemeral_download_url(
    adapter: Any,
    *,
    account_id: int,
    file_meta: dict[str, Any],
    user_agent: str = "",
    allow_dispatcher_redirect: bool = False,
) -> tuple[str, str]:
    """为 123 文件零流量秒传临时副本并签出可播边缘直链（同文件 TTL 复用 + 异步延迟 GC）。"""
    etag = str(file_meta.get("etag") or file_meta.get("Etag") or "").strip()
    size = int(file_meta.get("size") or file_meta.get("Size") or 0)
    origin_name = str(file_meta.get("file_name") or file_meta.get("FileName") or "video.mkv").strip()
    if not etag or size <= 0:
        raise RuntimeError("123 临时秒传副本缺少有效 etag 或 size")

    aid = int(account_id or 0)
    reuse_key = (aid, etag, size)
    now = time.monotonic()

    cached_entry: dict[str, Any] | None = None
    with _LOCK:
        ent = _REUSE_CACHE.get(reuse_key)
        if ent is not None and float(ent.get("expires_at") or 0.0) > now:
            ent["last_used_at"] = now
            cached_entry = dict(ent)
            tk = (aid, int(ent["fid"]))
            if tk in _GC_TRACKED:
                _GC_TRACKED[tk]["last_used_at"] = now

    if cached_entry is not None:
        try:
            edge_url = _sign_ephemeral_edge_url(
                adapter,
                temp_fid=int(cached_entry["fid"]),
                etag=etag,
                temp_name=str(cached_entry["name"]),
                s3_key_flag=str(cached_entry.get("s3_key_flag") or ""),
                size=size,
                user_agent=user_agent,
                allow_dispatcher_redirect=bool(allow_dispatcher_redirect),
            )
            return edge_url, str(cached_entry["fid"])
        except Exception as exc:
            logger.debug("[123pan] cached ephemeral replica sign failed fid=%s, recreating: %s", cached_entry["fid"], exc)
            with _LOCK:
                _REUSE_CACHE.pop(reuse_key, None)

    tmp_dir_fid = _ensure_ephemeral_dir_fid(adapter, aid)
    temp_name = _sanitize_ephemeral_filename(origin_name)
    reuse_res = adapter._reuse_file(tmp_dir_fid, temp_name, etag, size)
    if not isinstance(reuse_res, dict) or reuse_res.get("code") != 0:
        msg = (reuse_res or {}).get("message") if isinstance(reuse_res, dict) else "unknown"
        raise RuntimeError(f"123 临时秒传副本创建失败: {msg}")

    data_obj = reuse_res.get("data") if isinstance(reuse_res.get("data"), dict) else {}
    info = data_obj.get("Info") if isinstance(data_obj.get("Info"), dict) else {}
    temp_fid = int(info.get("FileId") or data_obj.get("FileId") or 0)
    temp_s3_key_flag = str(info.get("S3KeyFlag") or info.get("s3KeyFlag") or file_meta.get("s3_key_flag") or "").strip()

    if temp_fid <= 0:
        # 兜底从临时目录按精确文件名对齐新 FileId
        ls_tmp = adapter.ls_dir(str(tmp_dir_fid), max_items=1000)
        if isinstance(ls_tmp, dict) and ls_tmp.get("code") == 0:
            for it in (ls_tmp.get("data") or {}).get("list") or []:
                if not it.get("dir") and str(it.get("file_name") or "") == temp_name:
                    temp_fid = int(it.get("fid") or 0)
                    temp_s3_key_flag = str(it.get("s3_key_flag") or temp_s3_key_flag)
                    break
    if temp_fid <= 0:
        raise RuntimeError("123 临时秒传副本未返回有效 FileId")

    edge_url = _sign_ephemeral_edge_url(
        adapter,
        temp_fid=temp_fid,
        etag=etag,
        temp_name=temp_name,
        s3_key_flag=temp_s3_key_flag,
        size=size,
        user_agent=user_agent,
        allow_dispatcher_redirect=bool(allow_dispatcher_redirect),
    )

    now_done = time.monotonic()
    with _LOCK:
        if len(_REUSE_CACHE) >= _MAX_CACHE_ENTRIES:
            expired = [k for k, v in _REUSE_CACHE.items() if float(v.get("expires_at") or 0.0) <= now_done]
            for k in expired:
                _REUSE_CACHE.pop(k, None)
        _REUSE_CACHE[reuse_key] = {
            "fid": temp_fid,
            "name": temp_name,
            "s3_key_flag": temp_s3_key_flag,
            "expires_at": now_done + EPHEMERAL_REUSE_TTL_SEC,
            "last_used_at": now_done,
        }
        _GC_TRACKED[(aid, temp_fid)] = {"name": temp_name, "last_used_at": now_done}

    _maybe_schedule_gc(adapter, aid, now_done)
    return edge_url, str(temp_fid)


def is_non_fallback_123_err(err_text: str, code_val: Any = None) -> bool:
    low = str(err_text or "").lower()
    if str(code_val or "") in ("401", "403", "429"):
        return True
    return any(
        kw in low
        for kw in (
            "429", "今日流量", "流量已达上限", "流量不足", "日流量", "今日下载", "配额",
            "超出每日", "quota", "traffic", "限流", "频控", "频繁", "风控", "rate limit", "too many requests",
        )
    )


def maybe_resolve_ephemeral_before_direct(
    adapter: Any,
    *,
    account_id: int,
    fid_str: str,
    file_meta: dict[str, Any],
    user_agent: str,
    prefer_ephemeral_replica: bool,
    ephemeral_play_mode: str,
    allow_dispatcher_redirect: bool = False,
) -> str | None:
    eff_mode = str(ephemeral_play_mode or "auto_on_50006").strip().lower()
    if prefer_ephemeral_replica and account_id > 0:
        mark_50006_detected(account_id, fid_str)
    has_meta = bool(str(file_meta.get("etag") or file_meta.get("Etag") or "").strip() and int(file_meta.get("size") or file_meta.get("Size") or 0) > 0)
    if eff_mode != "off" and has_meta and (prefer_ephemeral_replica or eff_mode == "always" or has_recent_50006(account_id, fid_str)):
        eph_url, _ = resolve_ephemeral_download_url(
            adapter,
            account_id=account_id,
            file_meta=file_meta,
            user_agent=user_agent,
            allow_dispatcher_redirect=bool(allow_dispatcher_redirect),
        )
        return eph_url
    return None


def try_ephemeral_on_50006_error(
    adapter: Any,
    exc: BaseException,
    *,
    account_id: int,
    fid_str: str,
    file_meta: dict[str, Any],
    user_agent: str,
    ephemeral_play_mode: str,
    allow_dispatcher_redirect: bool = False,
) -> str | None:
    eff_mode = str(ephemeral_play_mode or "auto_on_50006").strip().lower()
    has_meta = bool(str(file_meta.get("etag") or file_meta.get("Etag") or "").strip() and int(file_meta.get("size") or file_meta.get("Size") or 0) > 0)
    if eff_mode != "off" and has_meta and is_50006_risk_error_text(exc):
        mark_50006_detected(account_id, fid_str)
        eph_url, _ = resolve_ephemeral_download_url(
            adapter,
            account_id=account_id,
            file_meta=file_meta,
            user_agent=user_agent,
            allow_dispatcher_redirect=bool(allow_dispatcher_redirect),
        )
        return eph_url
    return None


def resolve_123_download_by_path(
    adapter: Any,
    file_path: str,
    user_agent: str = "",
    *,
    known_parent_fid: str = "",
    prefer_ephemeral_replica: bool = False,
    ephemeral_play_mode: str = "auto_on_50006",
    account_id: int = 0,
    allow_dispatcher_redirect: bool = False,
) -> dict[str, Any]:
    """优先用 known_parent_fid 单层定位，未命中再逐级缓存定位 123 文件并取直链（支持 50006 临时副本）。"""
    if not adapter._has_openapi_credentials() and not adapter._ensure_login():
        raise RuntimeError("123 云盘未登录或 Authorization 已失效")
    normalized = re.sub(r"/{2,}", "/", f"/{str(file_path or '').strip()}").rstrip("/")
    if normalized in ("", "/"):
        raise RuntimeError("目标路径为根目录，非可播放文件")
    segments = [seg for seg in normalized.split("/") if seg]
    target_name = segments[-1]
    target_item: dict[str, Any] | None = None

    known_pid = str(known_parent_fid or "").strip()
    if known_pid:
        try:
            items, from_cache = adapter._ls_dir_cached_with_meta(known_pid)
            matched = next((it for it in items if str(it.get("file_name") or "") == target_name and not it.get("dir")), None)
            if matched is None and from_cache:
                items, _ = adapter._ls_dir_cached_with_meta(known_pid, force_refresh=True)
                matched = next((it for it in items if str(it.get("file_name") or "") == target_name and not it.get("dir")), None)
            if matched is not None:
                target_item = matched
        except Exception as exc:
            low_err = str(exc or "").lower()
            if any(tok in low_err for tok in ("401", "403", "429", "频繁", "限流", "风控", "token", "登录")):
                raise
            logger.debug("[123pan] known_parent_fid=%s fast resolve miss for %s, falling back: %s", known_pid, normalized, exc)

    if target_item is None:
        parent_id = "0"
        for idx, seg in enumerate(segments):
            is_last = idx == len(segments) - 1
            items, from_cache = adapter._ls_dir_cached_with_meta(parent_id)
            matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
            if matched is None and from_cache:
                items, _ = adapter._ls_dir_cached_with_meta(parent_id, force_refresh=True)
                matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
            if matched is None:
                raise RuntimeError(f"路径不存在：{normalized}")
            if not is_last:
                if not matched.get("dir"):
                    raise RuntimeError(f"路径段是文件非目录：{seg}")
                parent_id = str(matched.get("fid") or "0")
            else:
                if matched.get("dir"):
                    raise RuntimeError(f"目标路径为目录：{normalized}")
                target_item = matched
    if not target_item:
        raise RuntimeError(f"路径不存在：{normalized}")
    fid = str(target_item.get("fid") or "")
    try:
        url = adapter.get_download_url_by_fid(
            fid,
            user_agent=user_agent,
            file_meta=target_item,
            prefer_ephemeral_replica=bool(prefer_ephemeral_replica),
            ephemeral_play_mode=ephemeral_play_mode,
            account_id=int(account_id or 0),
            allow_dispatcher_redirect=bool(allow_dispatcher_redirect),
        )
    except TypeError:
        try:
            url = adapter.get_download_url_by_fid(
                fid,
                user_agent=user_agent,
                file_meta=target_item,
                prefer_ephemeral_replica=bool(prefer_ephemeral_replica),
                ephemeral_play_mode=ephemeral_play_mode,
                account_id=int(account_id or 0),
            )
        except TypeError:
            try:
                url = adapter.get_download_url_by_fid(fid, user_agent=user_agent, file_meta=target_item)
            except TypeError:
                url = adapter.get_download_url_by_fid(fid, user_agent=user_agent)
    return {
        "fid": fid,
        "url": url,
        "file_name": str(target_item.get("file_name") or ""),
        "size": int(target_item.get("size") or 0),
        "headers": {"Referer": f"{adapter._api_base}/", "User-Agent": str(user_agent or adapter.WEB_USER_AGENT)},
    }


def pan123_needs_ephemeral_path(
    drive_key: str,
    account_id: int,
    cached_fid: str | None,
    prefer_ephemeral_replica: bool,
    pan123_ephemeral_play_mode: str,
) -> bool:
    if drive_key != "123":
        return False
    mode = str(pan123_ephemeral_play_mode or "auto_on_50006").strip().lower()
    if mode == "off":
        return False
    if prefer_ephemeral_replica or mode == "always":
        return True
    return bool(cached_fid and has_recent_50006(account_id, str(cached_fid)))


def resolve_pan123_by_path(
    adapter: Any,
    cand: str,
    *,
    user_agent: str,
    known_parent_fid: str,
    prefer_ephemeral_replica: bool,
    pan123_ephemeral_play_mode: str,
    account_id: int,
    allow_dispatcher_redirect: bool = False,
) -> Any:
    p123_kw: dict[str, Any] = {
        "user_agent": user_agent,
        "prefer_ephemeral_replica": bool(prefer_ephemeral_replica),
        "ephemeral_play_mode": str(pan123_ephemeral_play_mode or "auto_on_50006"),
        "account_id": account_id,
        "allow_dispatcher_redirect": bool(allow_dispatcher_redirect),
    }
    if known_parent_fid:
        p123_kw["known_parent_fid"] = known_parent_fid
    try:
        return adapter.resolve_download_by_path(cand, **p123_kw)
    except TypeError:
        p123_kw.pop("allow_dispatcher_redirect", None)
        try:
            return adapter.resolve_download_by_path(cand, **p123_kw)
        except TypeError:
            if known_parent_fid:
                try:
                    return adapter.resolve_download_by_path(cand, user_agent=user_agent, known_parent_fid=known_parent_fid)
                except TypeError:
                    return adapter.resolve_download_by_path(cand, user_agent=user_agent)
            return adapter.resolve_download_by_path(cand, user_agent=user_agent)


def gc_expired_ephemeral_files(
    adapter: Any,
    *,
    account_id: int,
    retention_sec: float = EPHEMERAL_GC_RETENTION_SEC,
    now: float | None = None,
) -> int:
    """安全延迟清理 `/_cloudautostrm_play_tmp` 内超时未访问的 `play-<24hex>-*` 临时副本（双白名单防误删）。"""
    aid = int(account_id or 0)
    now_mono = time.monotonic() if now is None else float(now)
    with _LOCK:
        tmp_dir_fid = _TMP_DIR_FID_CACHE.get(aid, 0)
        tracked_snapshot = {
            fid: dict(meta) for (a_key, fid), meta in _GC_TRACKED.items() if a_key == aid
        }
        active_reuse_fids = {
            int(v["fid"])
            for (a_key, _, _), v in _REUSE_CACHE.items()
            if a_key == aid and float(v.get("expires_at") or 0.0) > now_mono
        }

    if tmp_dir_fid <= 0:
        return 0

    ls_res = adapter.ls_dir(str(tmp_dir_fid), max_items=1000)
    if not isinstance(ls_res, dict) or ls_res.get("code") != 0:
        return 0

    now_wall = time.time()
    to_delete: list[str] = []
    for it in (ls_res.get("data") or {}).get("list") or []:
        if it.get("dir"):
            continue
        name = str(it.get("file_name") or "").strip()
        if not PAN123_EPHEMERAL_NAME_RE.match(name):
            continue
        fid_int = int(it.get("fid") or 0)
        if fid_int <= 0 or fid_int in active_reuse_fids:
            continue
        tracked = tracked_snapshot.get(fid_int)
        if tracked is not None:
            if (now_mono - float(tracked.get("last_used_at") or 0.0)) < retention_sec:
                continue
            to_delete.append(str(fid_int))
        else:
            # 历史重启遗留的 play-<24hex>-* 孤儿副本：仅当远端更新时间早于保留期才回收
            raw_mtime = it.get("updated_at") or it.get("update_time") or it.get("create_time")
            try:
                ts_val = float(raw_mtime) if isinstance(raw_mtime, (int, float)) else 0.0
                if ts_val > 1e12:
                    ts_val /= 1000.0
            except (TypeError, ValueError):
                ts_val = 0.0
            if ts_val > 0.0 and (now_wall - ts_val) >= retention_sec:
                to_delete.append(str(fid_int))

    if not to_delete:
        return 0
    del_res = adapter.delete(to_delete)
    if isinstance(del_res, dict) and del_res.get("code") == 0:
        with _LOCK:
            for fid_s in to_delete:
                _GC_TRACKED.pop((aid, int(fid_s)), None)
        logger.info("[123pan] ephemeral play GC cleaned %d expired replicas account_id=%s", len(to_delete), aid)
        return len(to_delete)
    return 0


def _maybe_schedule_gc(adapter: Any, account_id: int, now_mono: float) -> None:
    aid = int(account_id or 0)
    with _LOCK:
        last_gc = _LAST_GC_AT.get(aid, 0.0)
        if (now_mono - last_gc) < EPHEMERAL_GC_MIN_INTERVAL_SEC:
            return
        _LAST_GC_AT[aid] = now_mono

    try:
        from app.services.background_jobs import background_job_manager

        background_job_manager.submit(
            "pan123_ephemeral_gc",
            lambda _ctx: gc_expired_ephemeral_files(adapter, account_id=aid),
            name=f"123 临时播放副本清理 (account={aid})",
            dedup_key=f"pan123_ephemeral_gc:{aid}",
            priority="low",
        )
    except Exception as exc:
        logger.debug("[123pan] schedule ephemeral GC skipped account_id=%s err=%s", aid, exc)
