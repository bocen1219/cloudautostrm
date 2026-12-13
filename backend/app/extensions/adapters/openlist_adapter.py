# -*- coding: utf-8 -*-
"""OpenList 边缘网盘驱动适配器（路径型 fid、严格挂载白名单、模块级 JWT 单飞锁与彻底强删能力锁）。"""
from __future__ import annotations

import calendar
import logging
import posixpath
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urljoin, urlparse

import requests

from app.core.errors import ApiError
from app.core.net_safety import is_same_origin
from app.extensions.adapters.base_adapter import BaseCloudDriveAdapter, parse_remote_timestamp_ms, safe_json_dict
from app.extensions.adapters.openlist_whitelist import (
    _sanitize_openlist_path,
    is_local_or_private_host,
    normalize_openlist_whitelist,
    openlist_ancestor_children,
    parse_raw_whitelist,
    validate_and_match_openlist_whitelist,
    validate_openlist_service_url,
)

logger = logging.getLogger(__name__)

# OL-INV-1: 所有发往 OpenList 的请求固定携带该头；Go `:5115`/`:8097` 与 Python `/dl2/`、`/dav/` 入口见非空即 508 瞬断
LOOP_GUARD_HEADER = "X-CloudAutoStrm-Hop"
AUTH_BREAKER_SECONDS = 30.0
DEFAULT_LINK_TTL_SEC = 600
TRANSPORT_MODES = ("auto", "redirect_302", "proxy_stream")
_LEGACY_TRANSPORT_ALIASES = {"proxy": "proxy_stream", "redirect": "redirect_302"}
_PROXY_PROVIDERS = ("local", "smb", "webdav", "sftp", "ftp", "alist", "openlist")
_SELF_ROUTE_FIRST_SEGS = frozenset({"dl2", "dl", "dav"})
_SELF_ROUTE_ANY_SEGS = frozenset({"dl2", "dav"})
# [W2-P2-1] 系统相对操作根（软删/冗余）统一锚定在首个非根挂载子树内，绝不落到 OpenList 聚合根
_RESERVED_RELATIVE_ROOTS = ("/_回收",)

# 本机 `dl2_url_token` 读取钩子（由 Shell 层插件服务注入，适配器层零 services 依赖）
_LOCAL_URL_TOKEN_PROVIDER: Optional[Callable[[], str]] = None

_AUTH_GUARD = threading.Lock()
_AUTH_CACHE_MAX_ENTRIES = 512
_AUTH_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_AUTH_TOKENS: dict[tuple[str, str], str] = {}
_AUTH_BREAKERS: dict[tuple[str, str], float] = {}

__all__ = [
    "LOOP_GUARD_HEADER",
    "AUTH_BREAKER_SECONDS",
    "DEFAULT_LINK_TTL_SEC",
    "TRANSPORT_MODES",
    "OpenListAdapter",
    "reset_openlist_auth_state",
    "set_local_url_token_provider",
    "assert_raw_url_not_self_loop",
    "normalize_transport_mode",
    "presigned_remaining_seconds",
    "parse_raw_whitelist",
    "normalize_openlist_whitelist",
    "validate_and_match_openlist_whitelist",
    "openlist_ancestor_children",
    "validate_openlist_service_url",
]


def set_local_url_token_provider(fn: Optional[Callable[[], str]]) -> None:
    global _LOCAL_URL_TOKEN_PROVIDER
    _LOCAL_URL_TOKEN_PROVIDER = fn


def _local_url_token() -> str:
    fn = _LOCAL_URL_TOKEN_PROVIDER
    if fn is None:
        return ""
    try:
        return str(fn() or "").strip()
    except Exception as exc:
        logger.debug("openlist local url token provider failed: %s", exc)
        return ""


def normalize_transport_mode(raw: Any) -> str:
    mode = str(raw or "auto").strip().lower()
    mode = _LEGACY_TRANSPORT_ALIASES.get(mode, mode)
    return mode if mode in TRANSPORT_MODES else "auto"


def presigned_remaining_seconds(url: str, *, now: float | None = None) -> int | None:
    """解析 S3 / OSS / 通用预签名直链剩余有效秒数（无过期参数返回 None）。"""
    try:
        q = {k.lower(): v for k, v in parse_qsl(urlparse(str(url or "")).query, keep_blank_values=False)}
    except ValueError as exc:
        logger.debug("openlist presigned query unparsable: %s", exc)
        return None
    cur = time.time() if now is None else float(now)
    amz_date, amz_exp = q.get("x-amz-date"), q.get("x-amz-expires")
    if amz_date and amz_exp and amz_exp.isdigit():
        try:
            start = calendar.timegm(time.strptime(amz_date, "%Y%m%dT%H%M%SZ"))
            return int(start + int(amz_exp) - cur)
        except (ValueError, OverflowError) as exc:
            logger.debug("openlist presigned X-Amz-Date unparsable: %s", exc)
            return None
    for key in ("expires", "x-oss-expires", "e"):
        raw = q.get(key)
        if raw and raw.isdigit() and len(raw) >= 9:
            return int(int(raw) - cur)
    return None


def assert_raw_url_not_self_loop(raw_url: str, *, local_url_token: str = "") -> None:
    """OL-INV-1 静态层：`/api/fs/get` 返回的 raw_url 若回指本实例 `/dl2/`、`/dl/`、`/dav/` 或携本机播放令牌，直接 508 拒阻。"""
    parsed = urlparse(str(raw_url or ""))
    segs = [s.lower() for s in (parsed.path or "").split("/") if s]
    hit = bool(segs) and (segs[0] in _SELF_ROUTE_FIRST_SEGS or any(s in _SELF_ROUTE_ANY_SEGS for s in segs))
    tok = str(local_url_token or "").strip()
    if not hit and tok:
        try:
            hit = any(str(v or "").strip() == tok for _, v in parse_qsl(parsed.query, keep_blank_values=False))
        except ValueError:
            hit = False
    if hit:
        raise ApiError(
            code="OPENLIST_LOOP_DETECTED",
            message="OpenList 返回的直链回指本实例播放/WebDAV 入口，已阻断自挂载回环",
            http_status=508,
        )


def reset_openlist_auth_state() -> None:
    """清理模块级 JWT 缓存与熔断状态（仅供测试隔离使用）。"""
    with _AUTH_GUARD:
        _AUTH_LOCKS.clear()
        _AUTH_TOKENS.clear()
        _AUTH_BREAKERS.clear()


def _prune_auth_caches_locked() -> None:
    now = time.monotonic()
    if len(_AUTH_BREAKERS) > _AUTH_CACHE_MAX_ENTRIES:
        expired = [k for k, ts in _AUTH_BREAKERS.items() if ts <= now]
        for k in expired:
            _AUTH_BREAKERS.pop(k, None)
        while len(_AUTH_BREAKERS) > _AUTH_CACHE_MAX_ENTRIES:
            _AUTH_BREAKERS.pop(next(iter(_AUTH_BREAKERS)), None)
    if len(_AUTH_TOKENS) > _AUTH_CACHE_MAX_ENTRIES:
        while len(_AUTH_TOKENS) > _AUTH_CACHE_MAX_ENTRIES:
            _AUTH_TOKENS.pop(next(iter(_AUTH_TOKENS)), None)
    if len(_AUTH_LOCKS) > _AUTH_CACHE_MAX_ENTRIES:
        stale = [k for k in _AUTH_LOCKS if k not in _AUTH_TOKENS and k not in _AUTH_BREAKERS]
        for k in stale:
            if len(_AUTH_LOCKS) <= _AUTH_CACHE_MAX_ENTRIES:
                break
            _AUTH_LOCKS.pop(k, None)


def _get_auth_lock(key: tuple[str, str]) -> threading.Lock:
    with _AUTH_GUARD:
        lock = _AUTH_LOCKS.setdefault(key, threading.Lock())
        _prune_auth_caches_locked()
        return lock


def _clamp_ttl(raw: Any) -> int:
    try:
        return max(60, min(7200, int(raw)))
    except (TypeError, ValueError) as exc:
        logger.debug("openlist link_ttl_sec fallback default=%s raw=%r: %s", DEFAULT_LINK_TTL_SEC, raw, exc)
        return DEFAULT_LINK_TTL_SEC


class OpenListAdapter(BaseCloudDriveAdapter):
    """OpenList / AList 边缘网盘驱动适配器（仅受控挂载白名单内读写与播放，禁用转存/回收站/签到）。"""

    DRIVE_TYPE = "openlist"
    DRIVE_NAME = "OpenList 边缘网盘"
    CONFIG_FORMAT = "kv"
    dir_id_mode = "path"
    root_fid = "/"
    delete_semantics = "permanent"
    supports_recycle = False
    supports_soft_delete = False
    supports_move = True
    supports_share_transfer = False
    supports_offline = False
    supports_create_share = False

    default_config: dict[str, Any] = {
        "base_url": "",
        "token": "",
        "username": "",
        "password": "",
        "mount_whitelist": [],
        "transport_mode": "auto",
        "link_ttl_sec": DEFAULT_LINK_TTL_SEC,
        "allow_root_scan": False,
    }
    config_fields: list[dict[str, Any]] = [
        {"key": "base_url", "label": "OpenList 服务地址", "description": "例如 http://192.168.1.10:5244", "input_type": "text", "required": True, "secret": False, "placeholder": "http://192.168.1.10:5244"},
        {"key": "token", "label": "访问令牌 (Token)", "description": "优先使用只读/受限令牌；填写后不尝试账密登录。", "input_type": "password", "required": False, "secret": True, "placeholder": ""},
        {"key": "username", "label": "用户名（可选）", "description": "未填 Token 时配合密码自动获取与刷新 JWT。", "input_type": "text", "required": False, "secret": False, "placeholder": ""},
        {"key": "password", "label": "密码（可选）", "description": "配合用户名自动登录刷新 JWT。", "input_type": "password", "required": False, "secret": True, "placeholder": ""},
    ]

    def __init__(self, cookie: str = "", index: int = 0, config: dict[str, Any] | None = None, *, account_name: str = "", no_login: bool = False):
        super().__init__(cookie=cookie, index=index, config=config, no_login=no_login)
        self.account_name = str(account_name or "")
        cfg = self.config if isinstance(self.config, dict) else {}
        self.base_url = str(cfg.get("base_url") or "").strip().rstrip("/")
        self.username = str(cfg.get("username") or "").strip()
        self.password = str(cfg.get("password") or "").strip()
        self._static_token = str(cfg.get("token") or "").strip()
        self._token = self._static_token
        self.allow_root_scan = bool(cfg.get("allow_root_scan", False))
        raw_mode = cfg.get("transport_mode")
        if str(raw_mode or "auto").strip().lower() == "auto" and cfg.get("playback_mode"):
            raw_mode = cfg.get("playback_mode")
        self.transport_mode = normalize_transport_mode(raw_mode)
        self.link_ttl_sec = _clamp_ttl(cfg.get("link_ttl_sec", DEFAULT_LINK_TTL_SEC))
        self.raw_mount_whitelist = cfg.get("mount_whitelist")
        self.session = self._apply_proxy_to_session(requests.Session())
        self.savepath_fid = {"/": "/"}

    def _auth_key(self) -> tuple[str, str]:
        return (self.base_url.rstrip("/").lower(), self.username)

    def _can_password_login(self) -> bool:
        return bool(not self._static_token and self.username and self.password)

    def _active_token(self) -> str:
        if self._static_token:
            return self._static_token
        if self._can_password_login():
            with _AUTH_GUARD:
                cached = _AUTH_TOKENS.get(self._auth_key(), "")
            if cached:
                self._token = cached
        return self._token

    def _anchor_reserved_path(self, path: str) -> str:
        """[W2-P2-1] `/_回收/...` 等系统相对操作路径重定向到首个非根挂载子树内。"""
        raw = str(path or "").strip()
        for root in _RESERVED_RELATIVE_ROOTS:
            if raw == root or raw.startswith(root + "/"):
                try:
                    wl = normalize_openlist_whitelist(self.raw_mount_whitelist, allow_root_scan=self.allow_root_scan)
                except ValueError:
                    return raw
                anchor = next((w for w in wl if w != "/"), "")
                if anchor and not (raw == anchor or raw.startswith(anchor.rstrip("/") + "/")):
                    return anchor.rstrip("/") + raw
        return raw

    def _check_whitelist(self, path: str, *, for_listing: bool = False) -> tuple[bool, str, str]:
        path = self._anchor_reserved_path(path)
        ok, mode = validate_and_match_openlist_whitelist(path, self.raw_mount_whitelist, for_listing=for_listing, allow_root_scan=self.allow_root_scan)
        return ok, mode, _sanitize_openlist_path(path) or ""

    def _post_raw(self, endpoint: str, body: dict[str, Any], *, token: str = "", timeout: float = 15.0) -> Tuple[int, dict[str, Any]]:
        cur_url = f"{validate_openlist_service_url(self.base_url)}/{endpoint.lstrip('/')}"
        headers: dict[str, str] = {LOOP_GUARD_HEADER: "1"}
        if token:
            headers["Authorization"] = token
        resp = None
        for _ in range(4):
            resp = self.session.request("POST", cur_url, json=body, headers=headers, timeout=timeout, allow_redirects=False)
            if resp.status_code in (301, 302, 303, 307, 308):
                loc = str(resp.headers.get("Location") or "").strip()
                if not loc:
                    break
                next_url = validate_openlist_service_url(urljoin(cur_url, loc))
                if not is_same_origin(cur_url, next_url):
                    headers.pop("Authorization", None)
                cur_url = next_url
                continue
            break
        assert resp is not None
        return int(resp.status_code), safe_json_dict(resp, context=f"openlist:{endpoint}")

    def _refresh_jwt_single_flight(self, failed_token: str) -> str:
        if not self._can_password_login():
            return ""
        key = self._auth_key()
        with _get_auth_lock(key):
            with _AUTH_GUARD:
                cached = _AUTH_TOKENS.get(key, "")
                if cached and cached != failed_token:
                    self._token = cached
                    return cached
                if _AUTH_BREAKERS.get(key, 0.0) > time.monotonic():
                    return ""
            try:
                status, data = self._post_raw("/api/auth/login", {"username": self.username, "password": self.password}, timeout=12.0)
                new_tok = str((data.get("data") or {}).get("token") or "").strip() if isinstance(data.get("data"), dict) else ""
                if status == 200 and int(data.get("code") or 0) == 200 and new_tok:
                    with _AUTH_GUARD:
                        _AUTH_TOKENS[key] = new_tok
                        _AUTH_BREAKERS.pop(key, None)
                        _prune_auth_caches_locked()
                    self._token = new_tok
                    return new_tok
            except Exception as exc:
                logger.warning("[openlist] JWT 登录失败 base=%s: %s", urlparse(self.base_url).netloc, type(exc).__name__)
            with _AUTH_GUARD:
                _AUTH_BREAKERS[key] = time.monotonic() + AUTH_BREAKER_SECONDS
                _prune_auth_caches_locked()
            return ""

    def _api_post(self, endpoint: str, body: dict[str, Any], *, timeout: float = 15.0) -> dict[str, Any]:
        self._throttle_request()
        token = self._active_token()
        if not token and self._can_password_login():
            token = self._refresh_jwt_single_flight("")
            if not token:
                return {"code": 401, "message": "OpenList 登录鉴权失败（触发冷却或账密无效）", "data": None}
        status, payload = self._post_raw(endpoint, body, token=token, timeout=timeout)
        api_code = int(payload.get("code") or 0) if str(payload.get("code") or "").lstrip("-").isdigit() else 0
        if status == 401 or api_code == 401:
            if not self._can_password_login():
                return {"code": 401, "message": str(payload.get("message") or "OpenList Token 无效或已过期"), "data": None}
            refreshed = self._refresh_jwt_single_flight(token)
            if not refreshed:
                return {"code": 401, "message": f"OpenList JWT 刷新失败或处于 {int(AUTH_BREAKER_SECONDS)} 秒熔断冷却期", "data": None}
            status, payload = self._post_raw(endpoint, body, token=refreshed, timeout=timeout)
            api_code = int(payload.get("code") or 0) if str(payload.get("code") or "").lstrip("-").isdigit() else 0
            if status == 401 or api_code == 401:
                return {"code": 401, "message": str(payload.get("message") or "OpenList 鉴权失败"), "data": None}
        return payload

    def init(self) -> Any:
        try:
            validate_openlist_service_url(self.base_url)
            wl = normalize_openlist_whitelist(self.raw_mount_whitelist, allow_root_scan=self.allow_root_scan)
            if not wl and not self.allow_root_scan:
                self.last_init_error, self.is_active = "请至少配置一个挂载白名单路径", False
                return False
            res = self._api_post("/api/fs/list", {"path": wl[0] if wl else "/", "page": 1, "per_page": 1, "refresh": False})
            if int(res.get("code") or 0) != 200:
                self.last_init_error, self.is_active = str(res.get("message") or f"OpenList 探活失败 code={res.get('code')}"), False
                return False
            self.is_active, self.last_init_error = True, None
            self.nickname = self.username or urlparse(self.base_url).netloc or "OpenList"
            return {"nickname": self.nickname, "base_url": self.base_url}
        except Exception as exc:
            self.last_init_error, self.is_active = str(exc), False
            return False

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        raw_fid = str(pdir_fid or "/").strip()
        ok, mode, norm = self._check_whitelist("/" if raw_fid in ("", "0", "/") else raw_fid, for_listing=True)
        if not ok:
            return {"code": 403, "message": f"路径超出挂载白名单限制: {mode}", "data": {"list": []}}
        if mode == "ancestor":
            wl = normalize_openlist_whitelist(self.raw_mount_whitelist, allow_root_scan=self.allow_root_scan)
            items = [{"fid": posixpath.join(norm, n), "file_name": n, "name": n, "dir": True, "file": False, "size": 0, "updated_at": 0, "parent_fid": norm} for n in openlist_ancestor_children(norm, wl)]
            return {"code": 0, "message": "success", "data": {"list": items[:max_items] if max_items > 0 else items}}
        page, per_page, out = 1, (min(max_items, 200) if max_items > 0 else 200), []
        while True:
            res = self._api_post("/api/fs/list", {"path": norm, "page": page, "per_page": per_page, "refresh": bool(kwargs.get("refresh", False))})
            if int(res.get("code") or 0) != 200:
                return {"code": int(res.get("code") or 1), "message": str(res.get("message") or "ls_dir failed"), "data": {"list": []}}
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            content = data.get("content") if isinstance(data.get("content"), list) else []
            for raw in content:
                if not isinstance(raw, dict):
                    continue
                name = str(raw.get("name") or "").strip()
                if not name or name in {".", ".."} or "/" in name or "\\" in name:
                    continue
                full_path = posixpath.join(norm, name)
                if not self._check_whitelist(full_path, for_listing=True)[0]:
                    continue
                is_dir = bool(raw.get("is_dir"))
                out.append({"fid": full_path, "file_name": name, "name": name, "dir": is_dir, "file": not is_dir, "size": int(raw.get("size") or 0), "updated_at": parse_remote_timestamp_ms(raw.get("modified")), "parent_fid": norm})
                if max_items > 0 and len(out) >= max_items:
                    return {"code": 0, "message": "success", "data": {"list": out[:max_items]}}
            total = int(data.get("total") or 0)
            if not content or len(content) < per_page or (total > 0 and page * per_page >= total) or page >= 50:
                break
            page += 1
        return {"code": 0, "message": "success", "data": {"list": out}}

    def get_file_info(self, fid: str) -> Optional[Dict[str, Any]]:
        ok, _, norm = self._check_whitelist(fid, for_listing=False)
        if not ok:
            return None
        res = self._api_post("/api/fs/get", {"path": norm, "password": ""})
        return dict(res["data"], fid=norm) if int(res.get("code") or 0) == 200 and isinstance(res.get("data"), dict) else None

    def get_download_info_by_fid(self, fid: str, user_agent: str = "", **kwargs) -> Optional[Dict[str, Any]]:
        _ = user_agent, kwargs
        info = self.get_file_info(fid)
        if not info or info.get("is_dir") or not str(info.get("raw_url") or "").strip():
            return None
        safe_url = validate_openlist_service_url(str(info["raw_url"]), is_raw_download=True)
        assert_raw_url_not_self_loop(safe_url, local_url_token=_local_url_token())
        raw_hdrs = info.get("header") if isinstance(info.get("header"), dict) else {}
        headers = {str(k).strip(): (str(v[0]) if isinstance(v, list) and v else str(v)) for k, v in raw_hdrs.items() if str(k or "").strip() and v is not None}
        provider = str(info.get("provider") or "").strip()
        # OL-INV-2: 带鉴权/防盗链头、非 HTTPS、私网/同源或本地类后端在 auto 下一律流代，绝不裸 302 泄漏上游头
        mode = "proxy" if self.transport_mode == "proxy_stream" else ("redirect" if self.transport_mode == "redirect_302" else "")
        if not mode:
            parsed = urlparse(safe_url)
            need_proxy = bool(headers) or parsed.scheme != "https" or is_local_or_private_host(parsed.hostname or "") or is_same_origin(safe_url, self.base_url) or any(tok in provider.lower() for tok in _PROXY_PROVIDERS)
            mode = "proxy" if need_proxy else "redirect"
        elif mode == "redirect" and headers:
            mode = "proxy"
        ttl = self.link_ttl_sec
        remaining = presigned_remaining_seconds(safe_url)
        if remaining is not None:
            ttl = max(10, min(ttl, remaining - 30))
        return {"url": safe_url, "headers": headers, "size": int(info.get("size") or 0), "name": str(info.get("name") or posixpath.basename(info["fid"]) or ""), "mode": mode, "ttl_sec": ttl, "provider": provider, "api_source": "openlist"}

    def get_download_url_by_fid(self, fid: str, user_agent: str = "", **kwargs) -> str:
        return str((self.get_download_info_by_fid(fid, user_agent=user_agent, **kwargs) or {}).get("url") or "")

    def resolve_download_by_path(self, file_path: str, user_agent: str = "") -> Dict[str, Any]:
        info = self.get_download_info_by_fid(file_path, user_agent=user_agent)
        if not info or not str(info.get("url") or "").strip():
            raise FileNotFoundError(f"OpenList 文件不存在或超出挂载白名单: {file_path}")
        norm = self._check_whitelist(file_path, for_listing=False)[2] or file_path
        return dict(info, fid=norm)

    def mkdir(self, dir_path: str) -> Dict:
        ok, mode, norm = self._check_whitelist(dir_path, for_listing=False)
        if not ok:
            return {"code": 403, "message": f"目录超出挂载白名单限制: {mode}"}
        res = self._api_post("/api/fs/mkdir", {"path": norm})
        if int(res.get("code") or 0) != 200:
            return {"code": int(res.get("code") or 1), "message": str(res.get("message") or "mkdir failed")}
        return {"code": 0, "message": "success", "data": {"fid": norm, "file_name": posixpath.basename(norm)}}

    def rename(self, fid: str, file_name: str) -> Dict:
        new_name = str(file_name or "").strip()
        if not new_name or "/" in new_name or "\\" in new_name or new_name in {".", ".."} or "\x00" in new_name:
            return {"code": 400, "message": "非法文件名"}
        ok_old, mode_old, old_path = self._check_whitelist(fid, for_listing=False)
        if not ok_old or old_path == "/":
            return {"code": 403, "message": f"源路径超出挂载白名单限制: {mode_old}"}
        new_path = posixpath.join(posixpath.dirname(old_path) or "/", new_name)
        ok_new, mode_new, norm_new = self._check_whitelist(new_path, for_listing=False)
        if not ok_new:
            return {"code": 403, "message": f"目标路径超出挂载白名单限制: {mode_new}"}
        res = self._api_post("/api/fs/rename", {"path": old_path, "name": new_name})
        if int(res.get("code") or 0) != 200:
            return {"code": int(res.get("code") or 1), "message": str(res.get("message") or "rename failed")}
        return {"code": 0, "message": "success", "data": {"fid": norm_new, "file_name": new_name}}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        ok_dst, mode_dst, dst_dir = self._check_whitelist(to_pdir_fid, for_listing=False)
        if not ok_dst:
            return {"code": 403, "message": f"目标目录超出挂载白名单限制: {mode_dst}"}
        grouped: dict[str, list[str]] = {}
        for fid in fids or []:
            ok_src, mode_src, src_path = self._check_whitelist(fid, for_listing=False)
            if not ok_src or src_path == "/":
                return {"code": 403, "message": f"源路径超出挂载白名单限制: {mode_src}"}
            name = posixpath.basename(src_path)
            if not self._check_whitelist(posixpath.join(dst_dir, name), for_listing=False)[0]:
                return {"code": 403, "message": "目标文件路径超出挂载白名单限制"}
            grouped.setdefault(posixpath.dirname(src_path) or "/", []).append(name)
        if not grouped:
            return {"code": 400, "message": "缺少待移动文件"}
        for src_dir, names in grouped.items():
            res = self._api_post("/api/fs/move", {"src_dir": src_dir, "dst_dir": dst_dir, "names": names})
            if int(res.get("code") or 0) != 200:
                return {"code": int(res.get("code") or 1), "message": str(res.get("message") or "move failed")}
        return {"code": 0, "message": "success"}

    def delete(self, filelist: List[str]) -> Dict:
        grouped: dict[str, list[str]] = {}
        for fid in filelist or []:
            ok, mode, path = self._check_whitelist(fid, for_listing=False)
            if not ok or path == "/":
                return {"code": 403, "message": f"删除路径超出挂载白名单限制: {mode}"}
            grouped.setdefault(posixpath.dirname(path) or "/", []).append(posixpath.basename(path))
        if not grouped:
            return {"code": 400, "message": "缺少待删除文件"}
        for parent_dir, names in grouped.items():
            res = self._api_post("/api/fs/remove", {"dir": parent_dir, "names": names})
            if int(res.get("code") or 0) != 200:
                return {"code": int(res.get("code") or 1), "message": str(res.get("message") or "delete failed")}
        return {"code": 0, "message": "success"}

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        return [{"file_path": info["fid"], "fid": info["fid"]} for raw in (file_paths or []) if (info := self.get_file_info(raw))]

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        return {"code": 400, "message": "OpenList 边缘网盘不支持分享转存"}

    def get_detail(self, pwd_id: str, stoken: str, pdir_fid: str, _fetch_share: int = 0, fetch_share_full_path: int = 0) -> Dict:
        return {"code": 400, "message": "OpenList 边缘网盘不支持分享转存", "data": {"list": []}}

    def save_file(self, fid_list: List[str], fid_token_list: List[str], to_pdir_fid: str, pwd_id: str, stoken: str) -> Dict:
        return {"code": 400, "message": "OpenList 边缘网盘不支持分享转存"}

    def query_task(self, task_id: str) -> Dict:
        return {"code": 400, "message": "OpenList 边缘网盘不支持分享转存"}

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        return None, "", None, []
