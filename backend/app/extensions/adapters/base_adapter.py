# -*- coding: utf-8 -*-
"""
云盘适配器基类
定义所有网盘适配器必须实现的接口
"""
from abc import ABC, abstractmethod
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple
import hashlib
import logging
import math
import random
import re
import threading
import time


logger = logging.getLogger(__name__)

# v2.37.1: 按网盘驱动默认安全请求间隔（秒）——覆盖基类过激的 0.05-0.10s，防高频风控/封号
_DEFAULT_DRIVE_RATE_LIMITS: dict[str, tuple[float, float]] = {
    "115": (0.70, 1.00),
    "aliyun": (0.25, 0.45),
    "quark": (0.20, 0.35),
    "uc": (0.20, 0.35),
    "baidu": (0.20, 0.35),
    "xunlei": (0.20, 0.35),
    "cloud189": (0.15, 0.28),
    "cloud139": (0.15, 0.28),
    "123pan": (0.15, 0.28),
    "guangya": (0.12, 0.22),
}
_FALLBACK_DRIVE_RATE_LIMIT: tuple[float, float] = (0.10, 0.20)

# v2.37.1: 进程级「驱动 + 账号指纹」共享节流槽位，避免多线程各 new 适配器导致实例级锁失效
_GLOBAL_RATE_LIMIT_GUARD = threading.Lock()
_GLOBAL_RATE_LIMIT_SLOTS: dict[str, tuple[threading.Lock, list[float]]] = {}


def _get_global_rate_limit_slot(key: str) -> tuple[threading.Lock, list[float]]:
    with _GLOBAL_RATE_LIMIT_GUARD:
        slot = _GLOBAL_RATE_LIMIT_SLOTS.get(key)
        if slot is None:
            slot = (threading.Lock(), [0.0])
            _GLOBAL_RATE_LIMIT_SLOTS[key] = slot
        return slot


def reset_global_rate_limit_slots() -> None:
    """清理进程级节流状态（仅供测试隔离使用）。"""
    from app.extensions.runtime.drive_op import account_health_gatekeeper, reset_drive_pacers

    with _GLOBAL_RATE_LIMIT_GUARD:
        _GLOBAL_RATE_LIMIT_SLOTS.clear()
    reset_drive_pacers()
    account_health_gatekeeper.reset()


_DEFAULT_NAIVE_TZ = timezone(timedelta(hours=8))
_HTML_RISK_PREFIXES = ("<!doctype", "<html", "<head", "<script", "<body", "<?xml")


class AdapterProtocolError(RuntimeError):
    """网盘上游协议异常（HTML 风控页、非 JSON、`data: null` 或缺少核心字段）。"""

    def __init__(
        self,
        message: str,
        *,
        reason: str = "protocol_error",
        code: int = 1,
        protocol_drift: bool = False,
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.reason = str(reason or "protocol_error")
        self.code = int(code or 1)
        self.protocol_drift = bool(protocol_drift)
        self.status_code = status_code

    def to_error_response(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "code": self.code,
            "message": str(self),
            "data": {"list": []},
        }
        if self.protocol_drift:
            out["protocol_drift"] = True
            out["protocol_drift_reason"] = self.reason
        return out


class PaginationLimitError(AdapterProtocolError):
    """分页达到上限仍有余量时的 Fail-Closed 异常，绝不返回截断列表。"""


def parse_remote_timestamp_ms(
    raw: Any,
    *,
    naive_tz: timezone | None = None,
) -> int:
    """API-4: 统一解析远端时间戳/日期字符串为 UTC 毫秒；拒收 <=0，无时区默认按 UTC+8 转 UTC。"""
    if raw is None or isinstance(raw, bool):
        return 0
    if isinstance(raw, (int, float)):
        if not math.isfinite(raw) or raw <= 0:
            return 0
        return int(raw * 1000) if raw < 1_000_000_000_000 else int(raw)
    text = str(raw).strip()
    if not text:
        return 0
    if text.startswith("-") and text[1:].replace(".", "", 1).isdigit():
        return 0
    if text.replace(".", "", 1).isdigit():
        try:
            num = float(text)
        except ValueError as exc:
            logger.debug("parse_remote_timestamp_ms numeric skip raw=%r: %s", text, exc)
            return 0
        if not math.isfinite(num) or num <= 0:
            return 0
        return int(num * 1000) if num < 1_000_000_000_000 else int(num)
    eff_tz = naive_tz or _DEFAULT_NAIVE_TZ
    iso_norm = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    for candidate in (iso_norm, iso_norm.replace(" ", "T", 1)):
        try:
            dt = datetime.fromisoformat(candidate)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=eff_tz)
            ms = int(dt.astimezone(timezone.utc).timestamp() * 1000)
            return ms if ms > 0 else 0
        except ValueError as exc:
            logger.debug("parse_remote_timestamp_ms iso skip candidate=%r: %s", candidate, exc)
            continue
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y/%m/%d %H:%M:%S", "%Y-%m-%d", "%Y/%m/%d"):
        try:
            part = text[:19] if "%H" in fmt else text[:10]
            dt = datetime.strptime(part, fmt).replace(tzinfo=eff_tz)
            ms = int(dt.astimezone(timezone.utc).timestamp() * 1000)
            return ms if ms > 0 else 0
        except ValueError as exc:
            logger.debug("parse_remote_timestamp_ms strptime skip fmt=%s raw=%r: %s", fmt, text[:19], exc)
            continue
    return 0


def parse_remote_timestamp_s(
    raw: Any,
    *,
    naive_tz: timezone | None = None,
) -> int:
    """API-4: 统一解析远端时间戳为 UTC 秒（复用 parse_remote_timestamp_ms）。"""
    ms = parse_remote_timestamp_ms(raw, naive_tz=naive_tz)
    return ms // 1000 if ms > 0 else 0


def _lookup_dotted_key(obj: dict[str, Any], dotted_key: str) -> tuple[bool, Any]:
    cur: Any = obj
    for seg in dotted_key.split("."):
        if not isinstance(cur, dict) or seg not in cur:
            return False, None
        cur = cur[seg]
    return True, cur


def safe_json_dict(
    resp: Any,
    *,
    required_keys: Sequence[str] = (),
    context: str = "",
) -> dict[str, Any]:
    """API-4: 统一 JSON 字典解析与结构护栏（拦 HTML 风控页、data: null、缺核心键，禁伪造 code=0）。"""
    label = f"[{context}] " if context else ""
    status_code = getattr(resp, "status_code", None)
    if isinstance(resp, dict):
        data = resp
    else:
        headers = getattr(resp, "headers", None) or {}
        ctype = str(headers.get("Content-Type") or headers.get("content-type") or "").lower()
        raw_text = ""
        try:
            raw_text = str(getattr(resp, "text", "") or "")
        except Exception as exc:
            logger.debug("%sread response.text skipped: %s", label, exc)
        stripped = raw_text.lstrip("\ufeff \t\r\n")
        stripped_lower = stripped.lower()
        if (stripped_lower and stripped_lower.startswith(_HTML_RISK_PREFIXES)) or (
            "text/html" in ctype and not stripped.startswith("{")
        ):
            raise AdapterProtocolError(
                f"{label}上游返回 HTML/XML 非 JSON 响应（可能触发风控或会话失效，HTTP {status_code or 0}）",
                reason="html_risk_page",
                code=int(status_code or 502),
                protocol_drift=False,
                status_code=status_code,
            )
        try:
            if raw_text.startswith("\ufeff"):
                import json as _json

                data = _json.loads(stripped)
            else:
                data = resp.json()
        except Exception as exc:
            snippet = raw_text[:200].replace("\r", " ").replace("\n", " ") or "(empty)"
            raise AdapterProtocolError(
                f"{label}响应 JSON 解析失败 (HTTP {status_code or 0}): {snippet}",
                reason="invalid_json",
                code=int(status_code or 500),
                protocol_drift=False,
                status_code=status_code,
            ) from exc

    if not isinstance(data, dict):
        raise AdapterProtocolError(
            f"{label}响应顶层结构异常，期望 dict 实际为 {type(data).__name__}",
            reason="non_dict_json",
            code=1,
            protocol_drift=True,
            status_code=status_code,
        )
    for req_key in required_keys:
        found, val = _lookup_dotted_key(data, str(req_key))
        if not found:
            raise AdapterProtocolError(
                f"{label}protocol_drift: 响应缺少核心字段 {req_key}",
                reason=f"missing_key:{req_key}",
                code=1,
                protocol_drift=True,
                status_code=status_code,
            )
        if val is None:
            raise AdapterProtocolError(
                f"{label}protocol_drift: 响应核心字段 {req_key} 为 null",
                reason=f"null_key:{req_key}",
                code=1,
                protocol_drift=True,
                status_code=status_code,
            )
    return data


class BaseCloudDriveAdapter(ABC):
    """云盘适配器抽象基类"""

    # 网盘类型标识
    DRIVE_TYPE = "base"
    DRIVE_NAME = "基础网盘"
    CONFIG_FORMAT = "raw"
    # 网盘签到附加说明（仅实现 sign_in 的子类按需填写，如夸克需手机 App 参数）
    SIGN_IN_NOTE: str = ""
    # F-067: 离线下载能力标记（子类按支持度覆盖）
    supports_offline: bool = False
    offline_supported_schemes: tuple[str, ...] = ("magnet",)
    # R2-128: 文件移动能力标记（子类实现 move_files 后必须置 True；基类默认不支持并抛 NotImplementedError）
    supports_move: bool = False
    # R2-149 / R2-151: 删除语义与原生回收站能力位（子类按真实行为覆盖）
    # delete_semantics: "recycle" | "permanent" | "unknown"
    delete_semantics: str = "unknown"
    supports_recycle: bool = False
    # v3.1.0: 临时加密分享创建与撤链能力位（子类按真实支持度覆盖；阿里云盘保持 False）
    supports_soft_delete: bool = True
    supports_share_transfer: bool = True
    supports_create_share: bool = False
    default_config: dict[str, Any] = {"cookie": ""}
    config_fields: list[dict[str, Any]] = [
        {
            "key": "cookie",
            "label": "Cookie",
            "description": "登录态原文，按驱动要求填写。",
            "input_type": "textarea",
            "required": True,
            "secret": True,
            "placeholder": "",
        }
    ]

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict[str, Any] | None = None,
        *,
        no_login: bool = False,
    ):
        self.config = self.resolve_runtime_config(config=config, cookie=cookie)
        self.cookie = self.serialize_config(self.config)
        self.index = index + 1
        self.is_active = False
        self.nickname = ""
        self.no_login = bool(no_login)
        self.last_init_error: str | None = None

        min_iv, max_iv = _DEFAULT_DRIVE_RATE_LIMITS.get(
            str(self.DRIVE_TYPE or "").strip().lower(),
            _FALLBACK_DRIVE_RATE_LIMIT,
        )
        ov_interval_ms = self.get_protocol_override("min_interval_ms")
        if isinstance(ov_interval_ms, int) and ov_interval_ms >= 50:
            ov_sec = ov_interval_ms / 1000.0
            min_iv = max(min_iv, ov_sec)
            max_iv = max(max_iv, min_iv)
        self._rate_limit_min_interval = min_iv
        self._rate_limit_max_interval = max_iv
        cookie_text = str(self.cookie or "").strip()
        if cookie_text:
            fp = hashlib.sha256(cookie_text.encode("utf-8", errors="ignore")).hexdigest()[:12]
            self._rate_limit_key = f"{str(self.DRIVE_TYPE or 'base').lower()}:{fp}"
            self._rate_limit_lock, self._global_last_request_box = _get_global_rate_limit_slot(
                self._rate_limit_key
            )
        else:
            self._rate_limit_key = f"{str(self.DRIVE_TYPE or 'base').lower()}:anon:{id(self)}"
            self._rate_limit_lock = threading.Lock()
            self._global_last_request_box = [0.0]
        self._last_request_at = self._global_last_request_box[0]
        self._cookie_persist_lock = threading.Lock()
        self._last_cookie_persist_mono: float | None = None

        self.savepath_fid: Dict[str, str] = {"/": "0"}

    def _throttle_request(self) -> None:
        from app.extensions.runtime.drive_op import (
            get_current_drive_priority,
            get_drive_pacer,
            is_adapter_throttle_bypassed,
        )

        # v2.46.1: 扫盘引擎接管统一令牌桶时跳过适配器内层 sleep，彻底消除双/三重叠睡
        if is_adapter_throttle_bypassed():
            return
        min_iv = max(0.02, float(getattr(self, "_rate_limit_min_interval", 0.1) or 0.1))
        max_iv = max(min_iv, float(getattr(self, "_rate_limit_max_interval", min_iv) or min_iv))
        avg_iv = (min_iv + max_iv) / 2.0
        pacer = get_drive_pacer(
            self._rate_limit_key,
            base_rps=max(0.2, 1.0 / max(avg_iv, 0.05)),
            min_rps=0.1,
            max_rps=max(4.0, 1.0 / max(min_iv, 0.05)),
            jitter_ratio=0.15,
        )
        # 锁外 sleep + 播放高优抢占后台扫盘
        interval_override = random.uniform(min_iv, max_iv)
        pacer.acquire(
            priority=get_current_drive_priority(),
            min_interval_override=interval_override,
        )
        now = time.monotonic()
        self._last_request_at = now
        self._global_last_request_box[0] = now

    def _apply_proxy_to_session(self, sess_obj: Any, *, pool_connections: int = 16, pool_maxsize: int = 32) -> Any:
        """M-09: 统一为适配器持久 Session 装配连接池与单账号独立代理（如已配置）。"""
        if sess_obj is None or not hasattr(sess_obj, "mount"):
            return sess_obj
        from app.extensions.runtime.drive_op import configure_session_pool

        configure_session_pool(sess_obj, pool_connections=pool_connections, pool_maxsize=pool_maxsize)
        proxies = self._build_proxy_dict()
        if proxies:
            sess_obj.trust_env = False
            sess_obj.proxies = proxies
        return sess_obj

    def get_protocol_override(self, field: str, default: Any = None) -> Any:
        """API-5: 读取当前网盘生效的非敏感协议参数热覆写（运行态缓存，零 DB 锁）。"""
        from app.services.lsdir_engine.profiles import get_drive_protocol_override

        ov = get_drive_protocol_override(getattr(self, "DRIVE_TYPE", ""))
        val = ov.get(field)
        return default if val is None else val

    def get_effective_user_agent(self, default: str) -> str:
        val = self.get_protocol_override("user_agent")
        return str(val).strip() if isinstance(val, str) and val.strip() else default

    def get_effective_base_url(self, default: str) -> str:
        val = self.get_protocol_override("base_url")
        return str(val).strip().rstrip("/") if isinstance(val, str) and val.strip() else str(default or "").rstrip("/")

    def get_effective_page_size(self, default: int, *, min_size: int = 1, max_size: int = 5000) -> int:
        val = self.get_protocol_override("page_size")
        if isinstance(val, int) and not isinstance(val, bool):
            return max(min_size, min(max_size, val))
        return max(min_size, min(max_size, int(default)))

    def _get_account_proxy_url(self) -> str:
        from app.core.net_safety import normalize_account_proxy_url

        raw_proxy = str((getattr(self, "config", None) or {}).get("proxy_url") or "").strip()
        return normalize_account_proxy_url(raw_proxy) if raw_proxy else ""

    @classmethod
    def build_proxy_dict_from_url(cls, proxy_url: str | None) -> dict[str, str] | None:
        from app.core.net_safety import normalize_account_proxy_url

        raw = str(proxy_url or "").strip()
        norm = normalize_account_proxy_url(raw) if raw else ""
        return {"http": norm, "https": norm} if norm else None

    def _build_proxy_dict(self, proxy_url: str | None = None) -> dict[str, str] | None:
        if proxy_url is not None:
            return self.build_proxy_dict_from_url(proxy_url)
        norm = self._get_account_proxy_url()
        return {"http": norm, "https": norm} if norm else None

    @classmethod
    def create_proxy_session(cls, proxy_url: str | None = None) -> Any:
        import requests

        sess = requests.Session()
        proxies = cls.build_proxy_dict_from_url(proxy_url)
        if proxies:
            sess.trust_env = False
            sess.proxies = proxies
        return sess

    @classmethod
    def request_with_proxy(
        cls,
        method: str,
        url: str,
        *,
        proxy_url: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """API-4: 供无实例扫码登录等类方法统一发起可选代理请求，杜绝裸 requests 漏配代理。"""
        import requests

        proxies = cls.build_proxy_dict_from_url(proxy_url)
        with requests.Session() as sess:
            if proxies:
                sess.trust_env = False
                sess.proxies = proxies
            return sess.request(method, url, **kwargs)

    def _capture_rotating_cookies(
        self,
        response: Any,
        *,
        cookie_keys: Sequence[str] = ("__puus", "__pus"),
        min_persist_interval_sec: float = 60.0,
    ) -> bool:
        """WP-2: 捕获响应 Set-Cookie 中轮转的新 __puus/__pus，仅值真实变化且节流 >=60s 才落库。"""
        if response is None:
            return False
        target_keys = {str(k).strip() for k in cookie_keys if str(k).strip()}
        if not target_keys:
            return False
        incoming: dict[str, str] = {}
        resp_cookies = getattr(response, "cookies", None)
        if resp_cookies is not None:
            try:
                if isinstance(resp_cookies, dict):
                    for k, v in resp_cookies.items():
                        if k in target_keys and v:
                            incoming[str(k)] = str(v).strip()
                else:
                    for c in resp_cookies:
                        cname = str(getattr(c, "name", "") or "").strip()
                        cval = str(getattr(c, "value", "") or "").strip()
                        if cname in target_keys and cval:
                            incoming[cname] = cval
            except Exception as exc:
                logger.debug("[%s] read response.cookies skipped: %s", self.DRIVE_TYPE, exc)
        headers = getattr(response, "headers", None) or {}
        raw_set_cookies: list[str] = []
        raw_obj = getattr(response, "raw", None)
        raw_headers = getattr(raw_obj, "headers", None) if raw_obj is not None else None
        if raw_headers is not None and hasattr(raw_headers, "getlist"):
            try:
                raw_set_cookies.extend(str(x) for x in raw_headers.getlist("Set-Cookie") if x)
            except Exception as exc:
                logger.debug("[%s] getlist Set-Cookie skipped: %s", self.DRIVE_TYPE, exc)
        if not raw_set_cookies:
            sc = headers.get("Set-Cookie") or headers.get("set-cookie") or ""
            if isinstance(sc, (list, tuple)):
                raw_set_cookies.extend(str(x) for x in sc if x)
            elif sc:
                raw_set_cookies.append(str(sc))
        for header_val in raw_set_cookies:
            for key in target_keys:
                m = re.search(rf"(?:^|,\s*|\s){re.escape(key)}=([^;\s,]+)", header_val)
                if m:
                    val = m.group(1).strip()
                    if val and val.lower() not in ("deleted", "none", "null"):
                        incoming[key] = val
        if not incoming:
            return False

        lock = getattr(self, "_cookie_persist_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._cookie_persist_lock = lock
        with lock:
            current_cookie = str(getattr(self, "cookie", "") or "").strip()
            ordered_keys: list[str] = []
            merged: dict[str, str] = {}
            for chunk in current_cookie.split(";"):
                chunk = chunk.strip()
                if not chunk or "=" not in chunk:
                    continue
                k, v = chunk.split("=", 1)
                k = k.strip()
                if k:
                    if k not in merged:
                        ordered_keys.append(k)
                    merged[k] = v.strip()
            changed = False
            for k, new_v in incoming.items():
                if merged.get(k) != new_v:
                    if k not in merged:
                        ordered_keys.append(k)
                    merged[k] = new_v
                    changed = True
            if not changed:
                return False
            updated_cookie = "; ".join(f"{k}={merged[k]}" for k in ordered_keys if merged.get(k))
            self.cookie = updated_cookie
            if isinstance(getattr(self, "config", None), dict):
                self.config["cookie"] = updated_cookie
            if isinstance(getattr(self, "_cookies_dict", None), dict):
                self._cookies_dict.update(incoming)
            now = time.monotonic()
            last_mono = getattr(self, "_last_cookie_persist_mono", None)
            if last_mono is not None and (now - last_mono) < float(min_persist_interval_sec):
                return False
            self._last_cookie_persist_mono = now

        acc_name = str(getattr(self, "account_name", "") or getattr(self, "_account_name", "") or "").strip() or None
        try:
            from app.extensions.runtime.adapter_credential_store import persist_adapter_runtime_config

            return bool(persist_adapter_runtime_config(self.DRIVE_TYPE, acc_name, self.export_runtime_config()))
        except Exception as exc:
            logger.debug("[%s] rotating cookie persist skipped: %s", self.DRIVE_TYPE, exc)
            return False

    def _request_with_account_proxy(
        self,
        method: str,
        url: str,
        *,
        session: Any = None,
        proxy_url: str | None = None,
        **kwargs: Any,
    ) -> Any:
        """API-4: 统一继承账号 proxy_url 的 HTTP 请求原语，消除临时请求绕过代理宿主机 IP 泄露。"""
        import requests

        proxies = self._build_proxy_dict(proxy_url)
        if session is not None:
            if proxies and not getattr(session, "proxies", None):
                kwargs.setdefault("proxies", proxies)
            return session.request(method, url, **kwargs)
        with requests.Session() as sess:
            if proxies:
                sess.trust_env = False
                sess.proxies = proxies
            return sess.request(method, url, **kwargs)

    def _safe_json_dict(
        self,
        resp: Any,
        *,
        required_keys: Sequence[str] = (),
        context: str = "",
    ) -> dict[str, Any]:
        return safe_json_dict(
            resp,
            required_keys=required_keys,
            context=context or str(getattr(self, "DRIVE_TYPE", "") or ""),
        )

    @staticmethod
    def parse_remote_timestamp_ms(raw: Any, *, naive_tz: timezone | None = None) -> int:
        return parse_remote_timestamp_ms(raw, naive_tz=naive_tz)

    @staticmethod
    def parse_remote_timestamp_s(raw: Any, *, naive_tz: timezone | None = None) -> int:
        return parse_remote_timestamp_s(raw, naive_tz=naive_tz)

    @staticmethod
    def _collect_page_rows(
        raw_items: Sequence[Any],
        *,
        convert_item: Callable[[Any], Optional[dict[str, Any]]],
        fid_getter: Callable[[dict[str, Any]], str],
        seen_fids: set[str],
        merged: list[dict[str, Any]],
        max_items: int,
    ) -> tuple[int, int]:
        added_in_page = 0
        filtered_in_page = 0
        for item in raw_items:
            row = convert_item(item)
            if row is None:
                filtered_in_page += 1
                continue
            fid_key = str(fid_getter(row) or "")
            if fid_key and fid_key in seen_fids:
                continue
            if fid_key:
                seen_fids.add(fid_key)
            merged.append(row)
            added_in_page += 1
            if max_items > 0 and len(merged) >= max_items:
                break
        return added_in_page, filtered_in_page

    def _paginate_by_page(
        self,
        fetch_page: Callable[[int, int], tuple[list[Any], Optional[int], Optional[bool]]],
        *,
        convert_item: Callable[[Any], Optional[dict[str, Any]]],
        fid_getter: Callable[[dict[str, Any]], str] = lambda row: str(row.get("fid") or ""),
        page_size: int = 100,
        start_page: int = 1,
        max_pages: int = 500,
        max_items: int = 0,
        drive_label: str = "",
        on_after_page: Optional[Callable[[], None]] = None,
    ) -> list[dict[str, Any]]:
        """API-4: 页码派通用分页器（内置 seen_fids / added_in_page==0 / 满页 Fail-Closed）。"""
        merged: list[dict[str, Any]] = []
        seen_fids: set[str] = set()
        eff_max_pages = max(1, int(max_pages))
        eff_size = max(1, int(page_size))
        label = drive_label or str(getattr(self, "DRIVE_NAME", "") or getattr(self, "DRIVE_TYPE", ""))
        for idx in range(eff_max_pages):
            page = start_page + idx
            raw_items, total_hint, has_more = fetch_page(page, eff_size)
            if not raw_items:
                break
            added, filtered = self._collect_page_rows(
                raw_items,
                convert_item=convert_item,
                fid_getter=fid_getter,
                seen_fids=seen_fids,
                merged=merged,
                max_items=max_items,
            )
            if max_items > 0 and len(merged) >= max_items:
                return merged[:max_items]
            if added == 0 and filtered == 0:
                break
            if has_more is False:
                break
            if total_hint is not None and total_hint > 0 and len(merged) >= total_hint:
                break
            if has_more is None and (total_hint is None or total_hint <= 0) and len(raw_items) < eff_size:
                break
            if idx + 1 >= eff_max_pages:
                raise PaginationLimitError(
                    f"{label}目录分页达到上限({eff_max_pages}页)仍有余量，拒绝返回截断列表",
                    reason="pagination_limit_exceeded",
                    code=1,
                )
            if on_after_page is not None:
                on_after_page()
        return merged[:max_items] if max_items > 0 else merged

    def _paginate_by_offset(
        self,
        fetch_page: Callable[[int, int], tuple[list[Any], Optional[int], Optional[bool]]],
        *,
        convert_item: Callable[[Any], Optional[dict[str, Any]]],
        fid_getter: Callable[[dict[str, Any]], str] = lambda row: str(row.get("fid") or ""),
        limit: int = 1000,
        start_offset: int = 0,
        max_pages: int = 500,
        max_items: int = 0,
        drive_label: str = "",
    ) -> list[dict[str, Any]]:
        """API-4: offset 派通用分页器（内置 seen_fids / added_in_page==0 / 满页 Fail-Closed）。"""
        merged: list[dict[str, Any]] = []
        seen_fids: set[str] = set()
        offset = max(0, int(start_offset))
        eff_limit = max(1, int(limit))
        eff_max_pages = max(1, int(max_pages))
        label = drive_label or str(getattr(self, "DRIVE_NAME", "") or getattr(self, "DRIVE_TYPE", ""))
        for idx in range(eff_max_pages):
            raw_items, total_hint, has_more = fetch_page(offset, eff_limit)
            if not raw_items:
                break
            added, filtered = self._collect_page_rows(
                raw_items,
                convert_item=convert_item,
                fid_getter=fid_getter,
                seen_fids=seen_fids,
                merged=merged,
                max_items=max_items,
            )
            if max_items > 0 and len(merged) >= max_items:
                return merged[:max_items]
            if added == 0 and filtered == 0:
                break
            offset += len(raw_items)
            if has_more is False:
                break
            if total_hint is not None and total_hint > 0 and len(merged) >= total_hint:
                break
            if has_more is None and len(raw_items) < eff_limit and (total_hint is None or total_hint <= 0 or offset >= total_hint):
                break
            if idx + 1 >= eff_max_pages:
                raise PaginationLimitError(
                    f"{label}目录分页达到上限({eff_max_pages}页)仍有余量，拒绝返回截断列表",
                    reason="pagination_limit_exceeded",
                    code=1,
                )
        return merged[:max_items] if max_items > 0 else merged

    def _paginate_by_cursor(
        self,
        fetch_page: Callable[[str, int], tuple[list[Any], Optional[str], Optional[int], Optional[bool]]],
        *,
        convert_item: Callable[[Any], Optional[dict[str, Any]]],
        fid_getter: Callable[[dict[str, Any]], str] = lambda row: str(row.get("fid") or ""),
        initial_cursor: str = "",
        end_cursors: Sequence[str] = ("", "-1"),
        allow_repeat_cursor: bool = False,
        max_pages: int = 1000,
        max_items: int = 0,
        drive_label: str = "",
    ) -> list[dict[str, Any]]:
        """API-4: 游标派通用分页器（内置 seen_fids / seen_cursors / added_in_page==0 / 满页 Fail-Closed）。"""
        merged: list[dict[str, Any]] = []
        seen_fids: set[str] = set()
        seen_cursors: set[str] = set()
        end_set = set(str(c) for c in end_cursors)
        cursor = str(initial_cursor)
        eff_max_pages = max(1, int(max_pages))
        label = drive_label or str(getattr(self, "DRIVE_NAME", "") or getattr(self, "DRIVE_TYPE", ""))
        for page_idx in range(1, eff_max_pages + 1):
            if cursor and not allow_repeat_cursor:
                seen_cursors.add(cursor)
            raw_items, next_cursor, total_hint, has_more = fetch_page(cursor, page_idx)
            if not raw_items:
                break
            added, filtered = self._collect_page_rows(
                raw_items,
                convert_item=convert_item,
                fid_getter=fid_getter,
                seen_fids=seen_fids,
                merged=merged,
                max_items=max_items,
            )
            if max_items > 0 and len(merged) >= max_items:
                return merged[:max_items]
            if added == 0 and filtered == 0:
                break
            if has_more is False:
                break
            next_str = "" if next_cursor is None else str(next_cursor).strip()
            if next_str in end_set:
                if next_str == "-1" or has_more is not True:
                    break
            if not next_str and total_hint is not None and total_hint > 0 and len(merged) >= total_hint:
                break
            if next_str and not allow_repeat_cursor and next_str in seen_cursors:
                break
            if page_idx >= eff_max_pages:
                raise PaginationLimitError(
                    f"{label}目录分页达到上限({eff_max_pages}页)仍有余量，拒绝返回截断列表",
                    reason="pagination_limit_exceeded",
                    code=500,
                )
            cursor = next_str
        return merged[:max_items] if max_items > 0 else merged

    def _request_with_retry(
        self,
        method: str,
        url: str,
        *,
        session: Any = None,
        attempts: int = 3,
        retry_on: tuple[int, ...] = (429, 500, 502, 503, 504),
        backoff: tuple[float, ...] = (0.6, 1.4),
        jitter: tuple[float, float] | None = None,
        throttle: bool = True,
        should_retry_response: Optional[Callable[[Any], bool]] = None,
        raise_on_retry_exhausted: bool = True,
        **kw,
    ) -> Any:
        """R2-148 / Batch A2 / P1-4 (M-30): 统一可重试 HTTP 请求入口（默认节流与 30s 超时、抖动指数退避、业务码重试）。"""
        import requests

        kw.setdefault("timeout", 30)

        max_attempts = max(1, int(attempts))
        retry_codes = set(int(c) for c in retry_on)
        url_tail = str(url or "").split("?", 1)[0][-80:]
        eff_session = session if session is not None else getattr(self, "_session", None)
        caller = eff_session.request if eff_session is not None else requests.request

        def _compute_delay(attempt_num: int) -> float:
            if jitter is not None:
                lo, hi = float(jitter[0]), float(jitter[1])
                if hi < lo:
                    lo, hi = hi, lo
                return max(0.0, random.uniform(lo, hi) * (2 ** (attempt_num - 1)))
            if backoff:
                return max(0.0, float(backoff[min(attempt_num - 1, len(backoff) - 1)]))
            return 0.6 * attempt_num

        transient_errors = (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.ChunkedEncodingError,
            requests.exceptions.ContentDecodingError,
            requests.exceptions.ProxyError,
        )

        for attempt in range(1, max_attempts + 1):
            if throttle:
                self._throttle_request()
            try:
                resp = caller(method, url, **kw)
            except transient_errors as exc:
                if attempt < max_attempts:
                    delay = _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 网络异常重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs",
                        self.DRIVE_TYPE,
                        url_tail,
                        type(exc).__name__,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                raise

            status_code = getattr(resp, "status_code", None)
            if status_code in retry_codes:
                from app.extensions.runtime.drive_op import (
                    account_health_gatekeeper,
                    get_drive_pacer,
                    parse_retry_after,
                )

                resp_headers = getattr(resp, "headers", None) or {}
                retry_after_sec = parse_retry_after(resp_headers.get("Retry-After"))
                if status_code == 429:
                    get_drive_pacer(self._rate_limit_key).record_rate_limit(retry_after=retry_after_sec)
                    account_health_gatekeeper.record_rate_limit(
                        self._rate_limit_key,
                        cooldown_sec=retry_after_sec or 30.0,
                        reason=f"http_429:{url_tail}",
                    )
                if attempt < max_attempts:
                    delay = retry_after_sec if (retry_after_sec is not None and retry_after_sec <= 30.0) else _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 状态重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs retry_after=%s",
                        self.DRIVE_TYPE,
                        url_tail,
                        status_code,
                        attempt,
                        max_attempts,
                        delay,
                        retry_after_sec,
                    )
                    time.sleep(delay)
                    continue
                if raise_on_retry_exhausted and hasattr(resp, "raise_for_status"):
                    resp.raise_for_status()
                return resp

            if should_retry_response is not None and should_retry_response(resp):
                if attempt < max_attempts:
                    delay = _compute_delay(attempt)
                    logger.warning(
                        "[%s] HTTP 业务限流重试 url_tail=%s status=%s attempt=%d/%d delay=%.2fs",
                        self.DRIVE_TYPE,
                        url_tail,
                        status_code,
                        attempt,
                        max_attempts,
                        delay,
                    )
                    time.sleep(delay)
                    continue
                return resp

            return resp
        raise RuntimeError(f"HTTP 请求重试耗尽 url_tail={url_tail}")

    @classmethod
    def supports_sign_in_capability(cls) -> bool:
        """动态检测子类是否覆写了 sign_in，作为前后端/调度层签到能力的唯一真实来源。"""
        return cls.sign_in is not BaseCloudDriveAdapter.sign_in

    @classmethod
    def get_config_meta(cls) -> dict[str, Any]:
        return {
            "drive_name": getattr(cls, "DRIVE_NAME", getattr(cls, "DRIVE_TYPE", "base")),
            "config_format": getattr(cls, "CONFIG_FORMAT", "raw"),
            "default_config": dict(getattr(cls, "default_config", {}) or {}),
            "config_fields": list(getattr(cls, "config_fields", []) or []),
            "supports_sign_in": cls.supports_sign_in_capability(),
            "sign_in_note": str(getattr(cls, "SIGN_IN_NOTE", "") or ""),
            "supports_soft_delete": bool(getattr(cls, "supports_soft_delete", True)),
            "supports_share_transfer": bool(getattr(cls, "supports_share_transfer", True)),
        }

    @classmethod
    def normalize_config(cls, config: dict[str, Any] | None) -> dict[str, Any]:
        result = dict(getattr(cls, "default_config", {}) or {})
        for key, value in (config or {}).items():
            result[key] = value
        return result

    _NON_CREDENTIAL_CONFIG_KEYS = {
        "lsdir_cache_path",
        "static_lsdir_cache_path",
        "strm_scan_path",
        "strm_output_subdir",
        "302_path",
        "302Path",
        "cas_root_dir",
        "family_id",
        "familyId",
        "scan_rps",
        "scan_concurrency",
        "proxy_url",
        "dl2_weight",
        "dl2_max_qps",
        "dl2_daily_redirect_limit",
        "account_group",
        "account_role",
        "master_account_id",
        "master_playback_policy",
        "offload_mode",
        "replica_cache_dir",
        "replica_quota_gb",
        "storage_space",
        "recycle_password",
        "default_transfer_dir",
        "default_library_root",
        "base_url",
        "mount_whitelist",
        "transport_mode",
        "link_ttl_sec",
    }

    @classmethod
    def sanitize_cookie_header_pairs(
        cls,
        pairs: dict[str, Any],
        *,
        reserved_keys: set[str] | None = None,
    ) -> tuple[dict[str, str], str]:
        """R2-30 + R2-34: 过滤非 Cookie 配置键并保证 HTTP Cookie 头严格满足 latin-1 编码安全。"""
        from urllib.parse import quote

        skip = set(cls._NON_CREDENTIAL_CONFIG_KEYS) | set(reserved_keys or ())
        safe_dict: dict[str, str] = {}
        for raw_k, raw_v in (pairs or {}).items():
            k = str(raw_k or "").strip()
            if not k or k in skip:
                continue
            v = str(raw_v or "").strip()
            if not v:
                continue
            try:
                k.encode("latin-1")
            except UnicodeEncodeError:
                logger.warning("[%s] 跳过含非 ASCII 字符的 Cookie 键名: %r", cls.DRIVE_TYPE, k)
                continue
            try:
                v.encode("latin-1")
                safe_v = v
            except UnicodeEncodeError:
                logger.warning("[%s] Cookie 键 %s 含非 ASCII 字符，已自动 URL 编码防 latin-1 崩溃", cls.DRIVE_TYPE, k)
                safe_v = quote(v, safe="!$&'()*+,-./:;=?@_~")
            safe_dict[k] = safe_v
        header = "; ".join(f"{k}={v}" for k, v in safe_dict.items())
        header = header.encode("latin-1", "ignore").decode("latin-1")
        return safe_dict, header
    _ALT_CREDENTIAL_KEYS = (
        "refresh_token",
        "access_token",
        "query_token",
        "token",
        "ssoncookie",
        "cookiejar",
        "password",
    )

    @classmethod
    def _parse_kv_pairs(cls, raw: str) -> dict[str, str]:
        parsed: dict[str, str] = {}
        for chunk in raw.split(";"):
            chunk = chunk.strip()
            if not chunk or "=" not in chunk:
                continue
            key, value = chunk.split("=", 1)
            parsed[key.strip()] = value.strip()
        return parsed

    @classmethod
    def _looks_like_alt_kv_cookie(cls, raw_cookie: str, config: dict[str, Any], primary_key: str) -> bool:
        first_chunk = raw_cookie.split(";", 1)[0].strip()
        if "=" not in first_chunk:
            return False
        first_key = first_chunk.split("=", 1)[0].strip()
        if not first_key or first_key == primary_key:
            return False
        return first_key in config or first_key in cls._ALT_CREDENTIAL_KEYS

    @classmethod
    def deserialize_cookie(cls, cookie: str | None) -> dict[str, Any]:
        config = cls.normalize_config(None)
        raw_cookie = str(cookie or "").strip()
        if not raw_cookie:
            return config
        primary_key = cls.primary_config_key()
        if getattr(cls, "CONFIG_FORMAT", "raw") == "kv" or cls._looks_like_alt_kv_cookie(raw_cookie, config, primary_key):
            parsed = cls._parse_kv_pairs(raw_cookie)
            for key, default_value in config.items():
                if key not in parsed:
                    continue
                if isinstance(default_value, bool):
                    config[key] = str(parsed[key]).strip().lower() in ("1", "true", "yes", "on")
                elif isinstance(default_value, int) and not isinstance(default_value, bool):
                    try:
                        config[key] = int(parsed[key])
                    except ValueError:
                        config[key] = parsed[key]
                else:
                    config[key] = parsed[key]
            for key, value in parsed.items():
                if key not in config:
                    config[key] = value
            return config
        config[primary_key] = raw_cookie
        return config

    @classmethod
    def resolve_runtime_config(
        cls,
        *,
        config: dict[str, Any] | None = None,
        cookie: str | None = None,
    ) -> dict[str, Any]:
        if config is not None:
            return cls.normalize_config(config)
        return cls.deserialize_cookie(cookie)

    @classmethod
    def _has_alt_credentials(cls, payload: dict[str, Any], primary_key: str) -> bool:
        secret_keys = {
            str(f.get("key") or "")
            for f in (getattr(cls, "config_fields", []) or [])
            if f.get("secret") and str(f.get("key") or "") not in cls._NON_CREDENTIAL_CONFIG_KEYS
        }
        candidate_keys = (set(cls._ALT_CREDENTIAL_KEYS) | secret_keys) - {primary_key}
        return any(cls.keep_value(payload.get(key)) for key in candidate_keys if key in payload)

    @classmethod
    def serialize_config(cls, config: dict[str, Any] | None) -> str:
        payload = cls.normalize_config(config)
        if getattr(cls, "CONFIG_FORMAT", "raw") == "kv":
            parts: list[str] = []
            for key, value in payload.items():
                if key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls.keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        primary_key = cls.primary_config_key()
        primary_value = str(payload.get(primary_key, "") or "").strip()
        if primary_value:
            return primary_value
        # raw 模式主键为空（如夸克/UC TV 扫码仅返回 refresh_token/device_id/query_token）时，
        # 若其它凭据字段非空，则回退为 kv 序列化，避免误判为空配置；空对象仍返回 "" 触发 400 校验。
        if cls._has_alt_credentials(payload, primary_key):
            parts = []
            for key, value in payload.items():
                if key == primary_key or key in cls._NON_CREDENTIAL_CONFIG_KEYS:
                    continue
                if not cls.keep_value(value):
                    continue
                parts.append(f"{key}={str(value).strip() if not isinstance(value, bool) else str(value)}")
            return ";".join(parts)
        return ""

    @classmethod
    def primary_config_key(cls) -> str:
        fields = getattr(cls, "config_fields", []) or []
        if fields and fields[0].get("key"):
            return str(fields[0]["key"])
        defaults = getattr(cls, "default_config", {}) or {}
        if defaults:
            return next(iter(defaults.keys()))
        return "cookie"

    @staticmethod
    def keep_value(value: Any) -> bool:
        if isinstance(value, bool):
            return value
        if isinstance(value, int) and not isinstance(value, bool):
            return True
        return str(value or "").strip() != ""

    # ── F-067: 磁力/离线下载阶段二统一抽象（支持离线的驱动覆写） ──

    def submit_offline(self, urls: list[str], *, save_dir: str = "/离线下载") -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线下载提交")

    def query_offline(self, task_id: str) -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线任务状态查询")

    def list_offline(self) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持离线任务列表")

    # ── F-078: 网盘回收站列表与还原抽象（支持回收站的驱动覆写） ──

    def recycle_list(self, page: int = 1, size: int = 30) -> list[dict[str, Any]]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持查询回收站列表")

    def recycle_restore(self, record_list: list[str]) -> dict[str, Any]:
        raise NotImplementedError(f"{self.DRIVE_NAME} 暂不支持从回收站还原文件")

    @abstractmethod
    def init(self) -> Any:
        """
        初始化账户，验证 cookie 有效性
        Returns:
            成功返回账户信息 dict，失败返回 False
        """
        pass

    @abstractmethod
    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        """
        获取分享令牌，验证资源有效性
        Args:
            pwd_id: 分享ID
            passcode: 提取码
        Returns:
            响应字典，包含 status, data, message 等字段
        """
        pass

    @abstractmethod
    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        """
        获取分享文件详情列表
        Args:
            pwd_id: 分享ID
            stoken: 分享令牌
            pdir_fid: 父目录ID
            _fetch_share: 是否获取分享信息
            fetch_share_full_path: 是否获取完整路径
        Returns:
            响应字典，包含 code, data.list 等字段
        """
        pass

    @abstractmethod
    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        """
        列出目录内容
        Args:
            pdir_fid: 目录ID
            max_items: 最大返回条目数，0 表示不限制（全量加载）
        Returns:
            响应字典，包含 code, data.list 等字段
        """
        pass

    @abstractmethod
    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
    ) -> Dict:
        """
        转存文件到指定目录
        Args:
            fid_list: 文件ID列表
            fid_token_list: 文件token列表
            to_pdir_fid: 目标目录ID
            pwd_id: 分享ID
            stoken: 分享令牌
        Returns:
            响应字典，包含 code, data.task_id 等字段
        """
        pass

    @abstractmethod
    def query_task(self, task_id: str) -> Dict:
        """
        查询转存任务状态
        Args:
            task_id: 任务ID
        Returns:
            响应字典，包含任务状态信息
        """
        pass

    @abstractmethod
    def mkdir(self, dir_path: str) -> Dict:
        """
        创建目录
        Args:
            dir_path: 目录路径
        Returns:
            响应字典，包含 code, data.fid 等字段
        """
        pass

    @abstractmethod
    def rename(self, fid: str, file_name: str) -> Dict:
        """
        重命名文件
        Args:
            fid: 文件ID
            file_name: 新文件名
        Returns:
            响应字典
        """
        pass

    @abstractmethod
    def delete(self, filelist: List[str]) -> Dict:
        """
        删除文件
        Args:
            filelist: 文件ID列表
        Returns:
            响应字典
        """
        pass

    @abstractmethod
    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        """
        根据路径获取文件ID
        Args:
            file_paths: 文件路径列表
        Returns:
            包含 file_path 和 fid 的字典列表
        """
        pass

    @abstractmethod
    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """
        解析分享链接
        Args:
            url: 分享链接
        Returns:
            (pwd_id, passcode, pdir_fid, paths) 元组
        """
        pass

    def unarchive(self, fid: str, to_pdir_fid: str) -> Dict:
        """
        云解压文件（可选实现）
        Args:
            fid: 压缩包文件ID
            to_pdir_fid: 解压到的目录ID
        Returns:
            响应字典，包含 code, data.task_id 等字段
        """
        return {"code": 0, "message": "success", "data": {"task_id": ""}}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        """
        批量移动文件（R2-128: 子类需显式实现并置 supports_move = True；未实现默认抛 NotImplementedError，不再伪造成功）。
        Args:
            fids: 文件ID列表
            to_pdir_fid: 目标目录ID
        Returns:
            响应字典
        """
        raise NotImplementedError(f"{self.DRIVE_NAME or self.DRIVE_TYPE or type(self).__name__} 不支持 move_files，请改用转存直落")

    def get_account_info(self) -> Any:
        """获取账户信息（可选实现）"""
        return False

    def get_account_config(self) -> Dict[str, Any]:
        """获取账号配置/概览信息（用于管理页展示）"""
        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": self.nickname or "",
            "username": "",
            "used_space": None,
            "total_space": None,
            "raw": None,
        }

    def sign_in(self) -> Dict[str, Any]:
        return {"supported": False, "message": "not supported"}

    def export_runtime_config(self) -> dict[str, Any]:
        return self.deserialize_cookie(self.cookie)

    def update_savepath_fid(self, tasklist: List[Dict]) -> bool:
        """
        更新保存路径的 fid 映射
        Args:
            tasklist: 任务列表
        Returns:
            是否成功
        """
        # 通用实现，子类可重写
        import re
        from datetime import datetime

        dir_paths = [
            re.sub(r"/{2,}", "/", f"/{item['savepath']}")
            for item in tasklist
            if not item.get("enddate")
            or (
                datetime.now().date()
                <= datetime.strptime(item["enddate"], "%Y-%m-%d").date()
            )
        ]
        if not dir_paths:
            return False

        dir_paths_exist_arr = self.get_fids(dir_paths)
        dir_paths_exist = [item["file_path"] for item in dir_paths_exist_arr]

        # 创建不存在的目录
        dir_paths_unexist = list(set(dir_paths) - set(dir_paths_exist) - set(["/"]))
        for dir_path in dir_paths_unexist:
            mkdir_return = self.mkdir(dir_path)
            if mkdir_return.get("code") == 0:
                new_dir = mkdir_return["data"]
                dir_paths_exist_arr.append(
                    {"file_path": dir_path, "fid": new_dir["fid"]}
                )
                logger.info("创建文件夹：%s", dir_path)
            else:
                logger.warning("创建文件夹：%s 失败, %s", dir_path, mkdir_return.get("message", "未知错误"))

        # 储存目标目录的fid
        for dir_path in dir_paths_exist_arr:
            self.savepath_fid[dir_path["file_path"]] = dir_path["fid"]

        return True

    @staticmethod
    def _extract_dir_item_fid(item: dict[str, Any]) -> str:
        if not isinstance(item, dict):
            return ""
        for key in ("fid", "file_id", "id", "fileId", "fs_id"):
            value = str(item.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _extract_dir_item_name(item: dict[str, Any]) -> str:
        if not isinstance(item, dict):
            return ""
        for key in ("file_name", "name", "server_filename", "fileName", "title"):
            value = str(item.get(key) or "").strip()
            if value:
                return value
        return ""

    @staticmethod
    def _normalize_saved_name(name: str) -> str:
        text = str(name or "").strip()
        if not text:
            return ""
        return re.sub(r"[^\w\s\.]", "", text)

    def snapshot_dest_dir_items(self, pdir_fid: str, *, max_items: int = 1000) -> dict[str, str]:
        try:
            payload = self.ls_dir(pdir_fid, max_items=max_items) or {}
        except Exception as exc:
            logger.debug("ls_dir fallback failed for pdir_fid=%s: %s", pdir_fid, exc)
            return {}
        if payload.get("code") not in (0, "0", None):
            return {}
        items = ((payload.get("data") or {}).get("list") or [])
        result: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            fid = self._extract_dir_item_fid(item)
            if not fid:
                continue
            result[fid] = self._extract_dir_item_name(item)
        return result

    def align_saved_fids_from_dir(
        self,
        pdir_fid: str,
        file_names: List[str] | None,
        *,
        before_items: dict[str, str] | None = None,
        max_items: int = 1000,
        timeout_seconds: float = 0.0,
        interval_seconds: float = 1.0,
        accept_partial_best: bool = True,
    ) -> list[str]:
        ordered_names = [str(name or "") for name in (file_names or [])]
        if not ordered_names:
            return []

        before_fids = set((before_items or {}).keys())
        best_aligned: list[str] = []
        best_matched = -1
        deadline = time.time() + max(0.0, float(timeout_seconds or 0.0))

        while True:
            current_items = self.snapshot_dest_dir_items(pdir_fid, max_items=max_items)
            if current_items:
                name_to_fids: dict[str, list[str]] = {}
                normalized_name_to_fids: dict[str, list[str]] = {}
                for fid, name in current_items.items():
                    if not fid or fid in before_fids:
                        continue
                    raw_name = str(name or "").strip()
                    if not raw_name:
                        continue
                    name_to_fids.setdefault(raw_name, []).append(fid)
                    normalized = self._normalize_saved_name(raw_name)
                    if normalized:
                        normalized_name_to_fids.setdefault(normalized, []).append(fid)

                aligned: list[str] = []
                used: set[str] = set()
                for file_name in ordered_names:
                    matched_fid = ""
                    raw_name = str(file_name or "").strip()
                    for candidate in name_to_fids.get(raw_name, []):
                        if candidate and candidate not in used:
                            matched_fid = candidate
                            break
                    if not matched_fid:
                        normalized = self._normalize_saved_name(raw_name)
                        for candidate in normalized_name_to_fids.get(normalized, []):
                            if candidate and candidate not in used:
                                matched_fid = candidate
                                break
                    if matched_fid:
                        used.add(matched_fid)
                    aligned.append(matched_fid)

                matched = sum(1 for fid in aligned if fid)
                if matched > best_matched:
                    best_aligned = aligned
                    best_matched = matched
                if matched >= len(ordered_names):
                    return aligned

            if time.time() >= deadline:
                break
            time.sleep(max(0.1, float(interval_seconds or 0.0)))

        if accept_partial_best:
            if best_aligned:
                return best_aligned
            return ["" for _ in ordered_names]
        return []

    def create_share(
        self,
        fids: List[str],
        *,
        expire_days: int = 1,
        password: str = "",
    ) -> Dict[str, Any]:
        """创建短效加密临时分享（供多账号子号 JIT / 分批镜像转存，子类按需实现）。"""
        raise NotImplementedError(f"{self.DRIVE_TYPE} 不支持创建临时分享")

    def delete_share(self, share_id: str) -> Dict[str, Any]:
        """撤销已创建的临时分享（子类按需实现）。"""
        raise NotImplementedError(f"{self.DRIVE_TYPE} 不支持撤销临时分享")
