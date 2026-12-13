# -*- coding: utf-8 -*-
"""
123网盘适配器
基于 123pan 的账号密码登录（Bearer token）与分享页接口实现
"""
import base64
import json
import logging
import math
import random
import re
import threading
import time
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple
import os
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse
from collections import OrderedDict, deque

import requests

from app.extensions.adapters.base_adapter import (
    AdapterProtocolError,
    BaseCloudDriveAdapter,
    PaginationLimitError,
    parse_remote_timestamp_s,
)

_global_config_saver = None
logger = logging.getLogger(__name__)


def set_config_saver(config_path: Any):
    global _global_config_saver
    if callable(config_path):
        _global_config_saver = config_path


_PAN123_DISPATCHER_HOST_SUFFIXES: Tuple[str, ...] = ("123295.com",)
_PAN123_FINAL_EDGE_HOST_SUFFIXES: Tuple[str, ...] = (
    "cjjd19.com",
    "123684.com",
    "123865.com",
    "123912.com",
    "123592.com",
    "123242.com",
)
_PAN123_AUTO_REDIRECT_ZERO_RE = re.compile(r"([?&])auto_redirect=0(?=&|$)")


class Pan123Adapter(BaseCloudDriveAdapter):
    DRIVE_TYPE = "123pan"
    DRIVE_NAME = "123 网盘"
    delete_semantics = "recycle"
    CONFIG_FORMAT = "kv"
    default_config = {
        "username": "",
        "password": "",
        "authorization": "",
        "open_client_id": "",
        "open_client_secret": "",
        "protocol": "web",
        "deviceType": "M2007J20CI",
        "osVersion": "Android_10",
        "loginUuid": "",
        "name": "",
        "debug": False,
        "lsdir_cache_path": "",
        "static_lsdir_cache_path": "",
        "strm_scan_path": "",
        "strm_output_subdir": "",
    }
    config_fields = [
        {
            "key": "username",
            "label": "用户名",
            "description": "123 网盘登录用户名。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "password",
            "label": "密码",
            "description": "123 网盘登录密码；如已填写 authorization 或开放平台凭据可留空。",
            "input_type": "password",
            "required": False,
            "secret": True,
            "placeholder": "",
        },
        {
            "key": "authorization",
            "label": "Authorization",
            "description": "已获取到的 Bearer Token；优先于用户名密码使用。",
            "input_type": "textarea",
            "required": False,
            "secret": True,
            "placeholder": "Bearer ...",
        },
        {
            "key": "open_client_id",
            "label": "开放平台 ClientID（可选）",
            "description": "123 云盘官方开放平台 ClientID；与 ClientSecret 同填后优先走官方 OpenAPI V2 列目录与直链，大幅降低 429 限流。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "可选，123 开放平台 clientID",
        },
        {
            "key": "open_client_secret",
            "label": "开放平台 ClientSecret（可选）",
            "description": "123 云盘官方开放平台 ClientSecret；系统自动缓存并在到期前 5 分钟续期 accessToken，绝不每页重复换取。",
            "input_type": "password",
            "required": False,
            "secret": True,
            "placeholder": "可选，123 开放平台 clientSecret",
        },
        {
            "key": "protocol",
            "label": "协议",
            "description": "请求协议，常用 web。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "web",
        },
        {
            "key": "deviceType",
            "label": "设备型号",
            "description": "可选，覆盖默认设备型号。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "M2007J20CI",
        },
        {
            "key": "osVersion",
            "label": "系统版本",
            "description": "可选，覆盖默认系统版本。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "Android_10",
        },
        {
            "key": "loginUuid",
            "label": "Login UUID",
            "description": "可选，不填时自动生成。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "name",
            "label": "账户别名",
            "description": "可选，用于区分多个 123 网盘账户。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "debug",
            "label": "调试模式",
            "description": "开启后输出更多调试日志。",
            "input_type": "switch",
            "required": False,
            "secret": False,
            "placeholder": "",
        },
        {
            "key": "lsdir_cache_path",
            "label": "缓存路径",
            "description": "定时扫盘的云盘变动目录（云盘内路径）；留空自动沿用上方「默认转存目录」。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/转存目录",
        },
        {
            "key": "static_lsdir_cache_path",
            "label": "静态缓存路径",
            "description": "已整理归档的云盘大库（只首扫一次、日常不反复全扫）；留空自动沿用上方「默认媒体库根目录」。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/媒体库",
        },
        {
            "key": "strm_scan_path",
            "label": "STRM 扫描路径",
            "description": "需要扫描生成 .strm 的云盘目录（支持多行或英文逗号分隔）；留空自动沿用「默认媒体库根目录」→「静态缓存路径」→「动态缓存路径」。",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "/媒体库",
        },
        {
            "key": "strm_output_subdir",
            "label": "STRM 输出子目录（可选）",
            "input_type": "text",
            "required": False,
            "secret": False,
            "placeholder": "留空按全局布局；如填 video 或 123/video",
            "description": "在本地 STRM 根目录（/strm）下为本账号额外套一层相对子目录（例如网盘只扫 /video，这里填 video，本地落盘为 /strm/video/4K/...），不影响网盘直链路径。",
        },
    ]
    DEFAULT_BASE_URL = "https://www.123pan.cn"
    OPEN_API_BASE = "https://open-api.123pan.com"
    supports_move: bool = True

    WEB_APP_VERSION = "3"
    WEB_USER_AGENT = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/122.0.0.0 Safari/537.36"
    )

    ANDROID_APP_VERSION = "61"
    ANDROID_X_APP_VERSION = "2.4.0"
    ANDROID_DEVICE_BRAND = "Xiaomi"
    _RESOLVE_DIR_CACHE_TTL_SECONDS = 120.0
    _RESOLVE_DIR_CACHE_MAXSIZE = 256

    def __init__(
        self,
        cookie: str = "",
        index: int = 0,
        config: dict | None = None,
        account_name: str = "",
        no_login: bool = False,
    ):
        super().__init__(cookie, index, config=config, no_login=no_login)
        self._api_base = self.DEFAULT_BASE_URL
        self._share_local = threading.local()
        self._share_base = self.DEFAULT_BASE_URL
        self._last_share_key = ""
        self._last_share_url = ""
        self._share_session_ready_key = ""

        self._cookie_kv = {str(k): v for k, v in self.config.items()}
        self._user_name = self._cookie_kv.get("username") or self._cookie_kv.get("userName")
        self._password = self._cookie_kv.get("password") or self._cookie_kv.get("passWord")
        self._authorization = self._cookie_kv.get("authorization") or self._cookie_kv.get("Authorization") or ""
        self._open_client_id = str(self._cookie_kv.get("open_client_id") or "").strip()
        self._open_client_secret = str(self._cookie_kv.get("open_client_secret") or "").strip()
        self._open_access_token = str(self._cookie_kv.get("open_access_token") or "").strip()
        self._open_token_expires_at = float(self._parse_time_to_ts(self._cookie_kv.get("open_token_expires_at")) or 0)
        self._open_token_lock = threading.Lock()
        self._web_login_lock = threading.Lock()
        self._protocol = (self._cookie_kv.get("protocol") or "web").lower()

        self._device_type = self._cookie_kv.get("deviceType") or self._cookie_kv.get("devicetype") or "M2007J20CI"
        self._os_version = self._cookie_kv.get("osVersion") or self._cookie_kv.get("osversion") or "Android_10"
        self._login_uuid = self._cookie_kv.get("loginUuid") or self._cookie_kv.get("loginuuid") or str(uuid.uuid4())
        self._account_name = (
            self._cookie_kv.get("name")
            or self._cookie_kv.get("account_name")
            or account_name
            or self._user_name
            or f"123pan用户{self.index}"
        )
        self._debug = (
            str(self._cookie_kv.get("debug", "")).strip().lower() in ("1", "true", "yes", "on")
            or os.environ.get("CLOUD_AUTO_SAVE_123PAN_DEBUG", "").strip() == "1"
        )

        self._session = self._apply_proxy_to_session(requests.Session(), pool_connections=16, pool_maxsize=32)
        self._session.headers.update(self._build_headers())
        self._open_session = self._apply_proxy_to_session(requests.Session(), pool_connections=16, pool_maxsize=32)
        if self._debug:
            logger.setLevel(logging.DEBUG)
        logger.info(f"[123pan] adapter init: account={self._account_name}, protocol={self._protocol}")
        self._share_path_cache: Dict[str, List[Dict[str, str]]] = {}
        self._resolve_dir_cache_lock = threading.Lock()
        self._resolve_dir_cache: OrderedDict[str, Tuple[float, List[Dict[str, Any]]]] = OrderedDict()

    def _parse_cookie_kv(self, cookie: str) -> Dict[str, str]:
        result: Dict[str, str] = {}
        if not cookie:
            return result
        for kv in cookie.split(";"):
            kv = kv.strip()
            if not kv or "=" not in kv:
                continue
            k, v = kv.split("=", 1)
            k = k.strip()
            v = v.strip()
            if k:
                result[k] = v
        return result

    def _safe_kv(self, data: Any) -> Any:
        if not isinstance(data, dict):
            return data
        redacted = {}
        for k, v in data.items():
            lk = str(k).lower()
            if lk in (
                "password",
                "passwd",
                "pass",
                "authorization",
                "cookie",
                "token",
                "refresh_token",
                "pwd",
                "sharepwd",
                "open_client_secret",
                "open_access_token",
                "clientsecret",
                "accesstoken",
            ):
                redacted[k] = "***"
            else:
                redacted[k] = v
        return redacted

    def _summarize_response(self, resp: Any) -> Dict[str, Any]:
        if not isinstance(resp, dict):
            return {"type": type(resp).__name__}
        if "code" in resp:
            code = resp.get("code")
            msg = resp.get("message")
            data = resp.get("data") or {}
        else:
            code = resp.get("info", {}).get("code")
            msg = resp.get("info", {}).get("message")
            data = resp.get("info", {}).get("data") or {}
        summary: Dict[str, Any] = {"code": code, "message": msg}
        if isinstance(data, dict):
            if "InfoList" in data and isinstance(data.get("InfoList"), list):
                summary["InfoList_len"] = len(data.get("InfoList") or [])
                summary["Next"] = data.get("Next")
            if "Info" in data and isinstance(data.get("Info"), dict):
                info = data.get("Info") or {}
                summary["Info_FileId"] = info.get("FileId")
                summary["Info_FileName"] = info.get("FileName")
                summary["Info_Type"] = info.get("Type")
        return summary

    _CN_TZ = timezone(timedelta(hours=8))

    def _parse_time_to_ts(self, v: Any) -> int:
        return parse_remote_timestamp_s(v, naive_tz=self._CN_TZ)

    def _build_headers(self) -> Dict[str, str]:
        # M-13: 不在 self._session.headers 中长期挂载 authorization/Authorization，避免污染 _share_request 或 CDN 探活
        if getattr(self, "_protocol", "web") == "android":
            return {
                "content-type": "application/json",
                "LoginUuid": self._login_uuid,
                "user-agent": f"123pan/v{self.ANDROID_X_APP_VERSION}({self._os_version};{self.ANDROID_DEVICE_BRAND})",
                "accept-encoding": "gzip",
                "osversion": self._os_version,
                "platform": "android",
                "devicetype": self._device_type,
                "devicename": self.ANDROID_DEVICE_BRAND,
                "host": urlparse(self._api_base).netloc,
                "app-version": self.ANDROID_APP_VERSION,
                "x-app-version": self.ANDROID_X_APP_VERSION,
            }
        return {
            "content-type": "application/json",
            "LoginUuid": self._login_uuid,
            "Accept": "*/*",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "App-Version": self.WEB_APP_VERSION,
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "Pragma": "no-cache",
            "Referer": f"{self._api_base}/",
            "User-Agent": self.WEB_USER_AGENT,
            "platform": "web",
        }

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_data: Any = None,
        base_url: Optional[str] = None,
        headers: Optional[Dict[str, str]] = None,
        timeout: Any = (10, 25),
        include_auth: bool = True,
    ) -> Dict:
        # v2.54.0: _request_with_retry 内已统一调用 _throttle_request()，移除此处重复限速避免 123 吞吐折半
        url = path
        if not url.startswith("http://") and not url.startswith("https://"):
            base = base_url or self._api_base
            url = f"{base}{path}"
        req_headers = dict(headers or {})
        if include_auth and self._authorization:
            if not any(str(k).lower() == "authorization" for k in req_headers):
                req_headers["Authorization"] = self._authorization
        start = time.time()
        try:
            resp = self._request_with_retry(
                method,
                url,
                session=self._session,
                params=params,
                json=json_data,
                headers=req_headers or None,
                timeout=timeout,
            )
            data = resp.json()
            cost_ms = int((time.time() - start) * 1000)
            if self._debug:
                logger.debug(
                    f"[123pan] api {method} {url} cost={cost_ms}ms "
                    f"auth={'Y' if bool(self._authorization) else 'N'} "
                    f"params={self._safe_kv(params) if params else None} "
                    f"json={self._safe_kv(json_data) if isinstance(json_data, dict) else ('<json>' if json_data else None)} "
                    f"resp={self._summarize_response(data)}"
                )
            if isinstance(data, dict) and "code" in data and data.get("code") not in (0, 200):
                logger.warning(f"[123pan] api nonzero: {method} {path} -> {self._summarize_response(data)}")
            return data
        except Exception as e:
            cost_ms = int((time.time() - start) * 1000)
            logger.warning(f"[123pan] api error: {method} {url} cost={cost_ms}ms err={e}")
            return {"code": 500, "message": f"请求失败: {e}", "data": None}

    def _share_request(self, method: str, path: str, *, params: Optional[Dict[str, Any]] = None) -> Dict:
        url = f"{self._share_base}{path}"
        self._prepare_share_session()
        headers = {
            "User-Agent": self.WEB_USER_AGENT,
            "Referer": self._last_share_url or f"{self._share_base}/s/{self._last_share_key or ''}",
        }
        start = time.time()
        try:
            resp = self._request_with_retry(
                method,
                url,
                session=self._session,
                params=params,
                headers=headers,
                timeout=30,
            )
            data = resp.json()
            cost_ms = int((time.time() - start) * 1000)
            if self._debug:
                logger.debug(
                    f"[123pan] share {method} {url} cost={cost_ms}ms params={self._safe_kv(params) if params else None} "
                    f"resp={self._summarize_response(data)}"
                )
            if isinstance(data, dict) and data.get("info", {}).get("code") not in (0, 200):
                logger.warning(f"[123pan] share nonzero: {method} {path} -> {self._summarize_response(data)}")
            return data
        except Exception as e:
            cost_ms = int((time.time() - start) * 1000)
            logger.warning(f"[123pan] share error: {method} {url} cost={cost_ms}ms err={e}")
            return {"info": {"code": 500, "message": f"请求失败: {e}", "data": None}}

    def _prepare_share_session(self):
        share_url = str(self._last_share_url or "").strip()
        if not share_url:
            return
        ready_key = f"{self._share_base}|{share_url}"
        if self._share_session_ready_key == ready_key:
            return
        headers = {
            "User-Agent": self.WEB_USER_AGENT,
            "Referer": share_url,
        }
        try:
            self._session.get(share_url, headers=headers, timeout=30)
            self._session.get(
                "https://yun.123pan.cn/api/user/token/verify",
                params={"flag": "true", "redirect_url": share_url},
                headers=headers,
                timeout=30,
            )
            self._share_session_ready_key = ready_key
            if self._debug:
                logger.debug(f"[123pan] share session prepared: base={self._share_base} share_url={share_url}")
        except Exception as e:
            logger.warning(f"[123pan] share session prepare failed: share_url={share_url} err={e}")

    @property
    def _share_base(self) -> str:
        return str(getattr(self._share_local, "share_base", self.DEFAULT_BASE_URL) or self.DEFAULT_BASE_URL)

    @_share_base.setter
    def _share_base(self, val: str) -> None:
        self._share_local.share_base = str(val or self.DEFAULT_BASE_URL)

    @property
    def _last_share_key(self) -> str:
        return str(getattr(self._share_local, "last_share_key", "") or "")

    @_last_share_key.setter
    def _last_share_key(self, val: str) -> None:
        self._share_local.last_share_key = str(val or "")

    @property
    def _last_share_url(self) -> str:
        return str(getattr(self._share_local, "last_share_url", "") or "")

    @_last_share_url.setter
    def _last_share_url(self, val: str) -> None:
        self._share_local.last_share_url = str(val or "")

    @property
    def _share_session_ready_key(self) -> str:
        return str(getattr(self._share_local, "share_session_ready_key", "") or "")

    @_share_session_ready_key.setter
    def _share_session_ready_key(self, val: str) -> None:
        self._share_local.share_session_ready_key = str(val or "")

    def _save_cookie_string(self):
        global _global_config_saver
        # P1-4 (M-27) / v2.50.0 (m-05): 优先 persist_adapter_runtime_config，已落库成功时不再重复调 _global_config_saver 防双写 DB
        real_account_name = str(getattr(self, "account_name", None) or self._account_name or "").strip()
        persisted = False
        try:
            from app.extensions.runtime.adapter_credential_store import persist_adapter_runtime_config

            persisted = bool(
                persist_adapter_runtime_config(
                    self.DRIVE_TYPE,
                    real_account_name or None,
                    self.export_runtime_config(),
                )
            )
        except Exception as persist_exc:
            logger.debug("[123pan] persist_adapter_runtime_config skipped: %s", persist_exc)
        if persisted or not _global_config_saver:
            return
        cookie_str = self._format_cookie_string()
        try:
            updated = _global_config_saver(cookie_str, real_account_name)
            if self._debug:
                logger.debug(f"[123pan] persist cookie to db: updated={updated} account={real_account_name}")
        except Exception as e:
            logger.warning(f"[123pan] persist cookie to db failed: account={real_account_name} err={e}")

    def _format_cookie_string(self) -> str:
        parts: List[str] = []
        if self._account_name:
            parts.append(f"name={self._account_name}")
        if self._user_name:
            parts.append(f"username={self._user_name}")
        if self._password:
            parts.append(f"password={self._password}")
        if self._authorization:
            parts.append(f"authorization={self._authorization}")
        if self._protocol:
            parts.append(f"protocol={self._protocol}")
        if self._device_type:
            parts.append(f"deviceType={self._device_type}")
        if self._os_version:
            parts.append(f"osVersion={self._os_version}")
        if self._login_uuid:
            parts.append(f"loginUuid={self._login_uuid}")
        return ";".join(parts)

    def _set_authorization(self, authorization: str):
        self._authorization = authorization or ""
        # M-13: 仅按请求透传 Authorization，确保 self._session.headers 不持有全局 Authorization 防止并发覆盖与外泄
        if getattr(self, "_session", None) is not None and hasattr(self._session, "headers"):
            self._session.headers.pop("authorization", None)
            self._session.headers.pop("Authorization", None)

    def export_runtime_config(self) -> Dict[str, Any]:
        cfg = dict(self.config or {})
        if self._user_name:
            cfg["username"] = self._user_name
        if self._password:
            cfg["password"] = self._password
        if self._authorization:
            cfg["authorization"] = self._authorization
        if self._open_client_id:
            cfg["open_client_id"] = self._open_client_id
        if self._open_client_secret:
            cfg["open_client_secret"] = self._open_client_secret
        if self._open_access_token:
            cfg["open_access_token"] = self._open_access_token
        if self._open_token_expires_at > 0:
            cfg["open_token_expires_at"] = int(self._open_token_expires_at)
        if self._protocol:
            cfg["protocol"] = self._protocol
        if self._device_type:
            cfg["deviceType"] = self._device_type
        if self._os_version:
            cfg["osVersion"] = self._os_version
        if self._login_uuid:
            cfg["loginUuid"] = self._login_uuid
        self.config = cfg
        return cfg

    @staticmethod
    def _mask_mobile(mobile: str) -> str:
        s = str(mobile or "").strip()
        if len(s) < 7:
            return s
        return f"{s[:3]}****{s[-4:]}"

    def _login(self) -> Dict:
        if not self._user_name or not self._password:
            logger.warning(f"[123pan] login skipped: missing username/password account={self._account_name}")
            return {"code": 401, "message": "用户名或密码为空", "data": None}
        prev_auth = self._authorization
        with self._web_login_lock:
            # 并发双检：等待锁期间若已被其他并发线程登录成功，直接复用新 Authorization 避免重复登录竞态
            if self._authorization and self._authorization != prev_auth:
                return {"code": 200, "message": "ok", "data": {"token": self._authorization.removeprefix("Bearer ").strip()}}
            # M-13: 接入跨进程令牌刷新锁，防止 :8000 / :8001 双进程并发登录互相顶号
            from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

            real_account_name = str(getattr(self, "account_name", None) or self._account_name or "").strip() or None
            with token_refresh_lock_context(self.DRIVE_TYPE, real_account_name) as latest_cfg:
                if isinstance(latest_cfg, dict):
                    db_auth = str(latest_cfg.get("authorization") or latest_cfg.get("Authorization") or "").strip()
                    if db_auth and db_auth != prev_auth:
                        self._set_authorization(db_auth)
                        return {"code": 200, "message": "ok", "data": {"token": db_auth.removeprefix("Bearer ").strip()}}
                    if latest_cfg.get("__lock_timeout__"):
                        logger.warning("[123pan] Web 登录跨进程锁超时，跳过并发登录 account=%s", self._account_name)
                        return {"code": 429, "message": "登录锁竞争超时，请稍后重试", "data": None}
                payload = {"type": 1, "passport": self._user_name, "password": self._password}
                res = self._request(
                    "POST",
                    "https://login.123pan.com/api/user/sign_in",
                    json_data=payload,
                    timeout=30,
                    include_auth=False,
                )
                if res.get("code") not in (0, 200) or not (res.get("data") or {}).get("token"):
                    fallback = self._request(
                        "POST",
                        "/b/api/user/sign_in",
                        json_data=payload,
                        timeout=30,
                        include_auth=False,
                    )
                    if fallback.get("code") in (0, 200) and (fallback.get("data") or {}).get("token"):
                        res = fallback
                if res.get("code") in (0, 200) and (res.get("data") or {}).get("token"):
                    token = res["data"]["token"]
                    self._set_authorization(f"Bearer {token}")
                    self._save_cookie_string()
                    logger.info(f"[123pan] login ok: account={self._account_name}")
                else:
                    self._invalidate_resolve_dir_cache()
                    logger.warning(f"[123pan] login failed: account={self._account_name} resp={self._summarize_response(res)}")
                return res

    # ----------------------------------------------------------------
    #  v2.30.0: 123 云盘手机号 + 短信验证码登录
    # ----------------------------------------------------------------

    def start_sms_login(self, phone: str = "") -> Dict[str, Any]:
        """初始化 123 云盘手机号短信验证码登录会话。"""
        target_phone = str(phone or self._user_name or "").strip()
        self._auth_state = {
            "method": "sms",
            "stage": "sms_login",
            "phone": target_phone,
        }
        return {
            "mobile": self._mask_mobile(target_phone) if target_phone else "",
            "raw_phone": target_phone,
            "stage": "sms_login",
            "cooldown_seconds": 60,
            "editable_phone": True,
            "hint": "输入 123 云盘绑定手机号发送短信验证码；若触发官方人机滑块风控，请先在浏览器登录 www.123pan.com 解除风控或改用账密/Authorization。",
        }

    def send_sms(self, phone: str = "") -> Dict[str, Any]:
        """123 云盘官方网页发短信强制要求人机滑块风控且无公开无盾端点，不再盲猜失效接口，明确引导账密/Authorization 登录。"""
        del phone
        raise RuntimeError(
            "123 云盘官方短信验证码接口强制要求网页人机滑块校验，服务端暂不支持直发短信；"
            "请直接使用「账号密码」或浏览器 Authorization 凭据登录。"
        )

    def submit_sms(self, sms_code: str) -> Any:
        """提交 123 云盘短信验证码完成登录并保存 Bearer Authorization。"""
        state = getattr(self, "_auth_state", None)
        if not isinstance(state, dict) or state.get("method") != "sms":
            raise RuntimeError("短信会话已失效，请重新发起短信登录")
        target_phone = str(state.get("phone") or self._user_name or "").strip()
        code_clean = str(sms_code or "").strip()
        if not target_phone:
            raise RuntimeError("请先输入手机号并发送短信验证码")
        if not code_clean:
            raise RuntimeError("请输入短信验证码")

        payload = {
            "type": 2,
            "passport": target_phone,
            "verificationCode": code_clean,
            "code": code_clean,
        }
        res = self._request("POST", "https://login.123pan.com/api/user/sign_in", json_data=payload, timeout=25)
        if res.get("code") not in (0, 200) or not (res.get("data") or {}).get("token"):
            fallback = self._request("POST", "/b/api/user/sign_in", json_data=payload, timeout=25)
            if fallback.get("code") in (0, 200) and (fallback.get("data") or {}).get("token"):
                res = fallback
        token = str(((res.get("data") or {}).get("token")) or "").strip() if isinstance(res, dict) else ""
        if res.get("code") not in (0, 200) or not token:
            msg = str((res or {}).get("message") or "短信验证码错误或已过期")
            raise RuntimeError(f"123 云盘短信登录失败：{msg}")

        self._user_name = target_phone
        self._set_authorization(f"Bearer {token}")
        self._save_cookie_string()
        self.export_runtime_config()
        self.is_active = True
        self._auth_state = None
        return True

    def get_account_info(self) -> Any:
        res = self._request("GET", "/b/api/user/info", timeout=30)
        if res.get("code") in (401, 403):
            res = self._request("GET", "/api/user/info", timeout=30)
        if res.get("code") == 0 and isinstance(res.get("data"), dict):
            return res["data"]
        return False

    def get_account_config(self) -> Dict[str, Any]:
        """获取 123 网盘账户配置/容量信息"""
        account_info: Dict[str, Any] = {}
        try:
            # v2.50.0 (m-05): 纯 OpenAPI 账号跳过无意义的 Web /user/info 探测
            if self._has_web_credentials() and self._ensure_login():
                account_info = self.get_account_info() or {}
        except Exception:
            account_info = {}

        nickname = (
            account_info.get("Nickname")
            or account_info.get("NickName")
            or self.nickname
            or self._account_name
            or f"123pan用户{self.index}"
        )
        if nickname:
            self.nickname = nickname

        username = (
            account_info.get("Passport")
            or account_info.get("Mail")
            or self._user_name
            or nickname
        )

        used_space = None
        total_space = None
        try:
            if account_info.get("SpaceUsed") is not None:
                used_space = int(account_info.get("SpaceUsed") or 0)
        except Exception:
            used_space = None
        try:
            permanent = int(account_info.get("SpacePermanent") or 0)
            temp = int(account_info.get("SpaceTemp") or 0)
            if permanent or temp:
                total_space = permanent + temp
        except Exception:
            total_space = None

        member_type = ""
        member_status: Dict[str, Any] = {}
        try:
            is_vip = bool(account_info.get("Vip"))
            vip_level = account_info.get("VipLevel")
            vip_expire = account_info.get("VipExpire")
            if is_vip:
                member_type = "VIP"
                member_status = {
                    "is_vip": True,
                    "vip_level": vip_level,
                    "vip_expire": vip_expire,
                }
            else:
                member_status = {"is_vip": False}
        except Exception:
            member_type = ""
            member_status = {}

        return {
            "drive_type": self.DRIVE_TYPE,
            "drive_name": self.DRIVE_NAME,
            "nickname": nickname,
            "username": username,
            "used_space": used_space,
            "total_space": total_space,
            "member_type": member_type,
            "member_status": member_status,
            "raw": {
                "account_info": account_info or None,
                "member_info": account_info or None,
            },
        }

    # ----------------------------------------------------------------
    #  v2.47.0: 123 云盘官方 Open API V2（Token 内存+持久化复用 / V2 列表 / download_info）
    # ----------------------------------------------------------------

    def _has_openapi_credentials(self) -> bool:
        cid = str(getattr(self, "_open_client_id", "") or "").strip()
        csec = str(getattr(self, "_open_client_secret", "") or "").strip()
        tok = str(getattr(self, "_open_access_token", "") or "").strip()
        return bool((cid and csec) or tok)

    def _has_web_credentials(self) -> bool:
        return bool(
            getattr(self, "_authorization", "")
            or (getattr(self, "_user_name", "") and getattr(self, "_password", ""))
        )

    def _ensure_open_api_token(self, *, force_refresh: bool = False, failed_token: str = "") -> str:
        """v2.50.0 (M-09/M-12): 接入跨进程 token_refresh_lock_context + failed_token 双检，去除重复 _throttle_request 叠睡。"""
        with self._open_token_lock:
            now = time.time()
            if (
                not force_refresh
                and self._open_access_token
                and (self._open_token_expires_at <= 0 or now < self._open_token_expires_at - 300.0)
            ):
                return self._open_access_token
            if force_refresh and failed_token and self._open_access_token and self._open_access_token != failed_token:
                return self._open_access_token
            if not (self._open_client_id and self._open_client_secret):
                return "" if force_refresh else self._open_access_token

            from app.extensions.runtime.adapter_credential_store import token_refresh_lock_context

            real_account_name = str(getattr(self, "account_name", None) or self._account_name or "").strip() or None
            with token_refresh_lock_context(self.DRIVE_TYPE, real_account_name) as latest_cfg:
                if isinstance(latest_cfg, dict):
                    db_tok = str(latest_cfg.get("open_access_token") or "").strip()
                    try:
                        db_exp = float(latest_cfg.get("open_token_expires_at") or 0.0)
                    except (TypeError, ValueError):
                        db_exp = 0.0
                    if db_tok and db_tok != failed_token and (db_exp <= 0 or time.time() < db_exp - 300.0):
                        if db_tok != self._open_access_token or not force_refresh:
                            self._open_access_token = db_tok
                            if db_exp > 0:
                                self._open_token_expires_at = db_exp
                            return self._open_access_token
                    if latest_cfg.get("__lock_timeout__"):
                        logger.warning("[123pan] OpenAPI access_token 跨进程锁超时，跳过并发刷新 account=%s", self._account_name)
                        return "" if force_refresh else self._open_access_token

                try:
                    resp = self._request_with_retry(
                        "POST",
                        f"{self.OPEN_API_BASE}/api/v1/access_token",
                        session=self._open_session,
                        headers={
                            "Platform": "open_platform",
                            "Content-Type": "application/json",
                        },
                        json={
                            "clientID": self._open_client_id,
                            "clientSecret": self._open_client_secret,
                        },
                        timeout=(10, 20),
                    )
                    payload = resp.json()
                except Exception as exc:
                    self._invalidate_resolve_dir_cache()
                    logger.warning("[123pan] OpenAPI access_token request failed account=%s err=%s", self._account_name, exc)
                    return "" if force_refresh else self._open_access_token

                data = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), dict) else {}
                token = str(data.get("accessToken") or "").strip()
                if isinstance(payload, dict) and payload.get("code") in (0, 200) and token:
                    self._open_access_token = token
                    exp_ts = self._parse_time_to_ts(data.get("expiredAt"))
                    self._open_token_expires_at = float(exp_ts) if exp_ts > now else (now + 7 * 86400)
                    self._save_cookie_string()
                    logger.info("[123pan] OpenAPI access_token refreshed account=%s", self._account_name)
                    return self._open_access_token

                self._invalidate_resolve_dir_cache()
                logger.warning(
                    "[123pan] OpenAPI access_token failed account=%s resp=%s",
                    self._account_name,
                    self._summarize_response(payload),
                )
                return "" if force_refresh else self._open_access_token

    def _openapi_request(
        self,
        method: str,
        path: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        json_data: Any = None,
        timeout: Any = (10, 25),
    ) -> Dict[str, Any]:
        token = self._ensure_open_api_token(force_refresh=False)
        if not token:
            return {"code": 401, "message": "123 OpenAPI accessToken 不可用", "data": None}

        url = path if path.startswith(("http://", "https://")) else f"{self.OPEN_API_BASE}{path}"
        refreshed_once = False
        while True:
            headers = {
                "Platform": "open_platform",
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
            try:
                resp = self._request_with_retry(
                    method,
                    url,
                    session=self._open_session,
                    params=params,
                    json=json_data,
                    headers=headers,
                    timeout=timeout,
                )
                status_code = int(getattr(resp, "status_code", 200) or 200)
                data = resp.json()
            except Exception as exc:
                logger.warning("[123pan] OpenAPI %s %s error: %s", method, path, exc)
                return {"code": 500, "message": f"123 OpenAPI 请求失败: {exc}", "data": None}

            is_auth_fail = status_code == 401 or (isinstance(data, dict) and data.get("code") == 401)
            if is_auth_fail and not refreshed_once and self._open_client_id and self._open_client_secret:
                refreshed_once = True
                # v2.54.0: 透传 failed_token=token 触发内存与跨进程 DB 双检，杜绝 50 并发 401 重复刷新令牌风暴
                new_tok = self._ensure_open_api_token(force_refresh=True, failed_token=token)
                if new_tok:
                    token = new_tok
                    continue
            return data if isinstance(data, dict) else {"code": 500, "message": "123 OpenAPI 响应格式异常", "data": None}

    def _convert_openapi_v2_item(self, item: Dict[str, Any]) -> Dict[str, Any]:
        is_dir = int(item.get("type", 0) or 0) == 1
        updated_at = self._parse_time_to_ts(item.get("updateAt") or item.get("createAt"))
        return {
            "fid": str(item.get("fileId", "0")),
            "file_name": str(item.get("filename") or item.get("fileName") or ""),
            "file_type": 0 if is_dir else 1,
            "dir": is_dir,
            "size": int(item.get("size") or 0),
            "updated_at": updated_at,
            "obj_category": 0,
            "etag": str(item.get("etag") or ""),
            "s3_key_flag": "",
            "raw_type": int(item.get("type", 0) or 0),
        }

    def _ls_dir_openapi_v2(self, parent_id: int, max_items: int = 0) -> Optional[Dict[str, Any]]:
        """调用 123 官方 OpenAPI V2 `/api/v2/file/list`（复用 API-4 游标分页器，过滤 trashed==1）。"""
        page_limit = self.get_effective_page_size(100, max_size=100)
        early_box: Dict[str, Any] = {"res": None}

        def _fetch(cursor: str, page_idx: int) -> tuple[list[Any], Optional[str], Optional[int], Optional[bool]]:
            params: Dict[str, Any] = {"parentFileId": int(parent_id), "limit": page_limit}
            if cursor and cursor.isdigit() and int(cursor) > 0:
                params["lastFileId"] = int(cursor)
            resp = self._openapi_request("GET", "/api/v2/file/list", params=params, timeout=(10, 25))
            if resp.get("code") != 0:
                err_code = resp.get("code", 500)
                err_msg = str(resp.get("message") or "")
                non_fallback = err_code in (429,) or any(tok in err_msg.lower() for tok in ("频繁", "限流", "rate", "too many"))
                if page_idx == 1 and self._has_web_credentials() and not non_fallback:
                    logger.warning("[123pan] OpenAPI V2 ls_dir failed parent=%s code=%s msg=%s, falling back to Web API", parent_id, err_code, err_msg)
                    early_box["res"] = None
                else:
                    early_box["res"] = {"code": err_code, "message": f"123 OpenAPI V2 第 {page_idx} 页列出目录失败: {err_msg}", "data": {"list": []}}
                raise StopIteration()
            data_obj = resp.get("data")
            if not isinstance(data_obj, dict) or "fileList" not in data_obj or not isinstance(data_obj.get("fileList"), list):
                raise AdapterProtocolError(
                    f"protocol_drift: 123 OpenAPI V2 第 {page_idx} 页缺少 data.fileList 列表字段",
                    reason="missing_fileList",
                    code=1,
                    protocol_drift=True,
                )
            raw_last = data_obj.get("lastFileId")
            try:
                next_last = int(raw_last) if raw_last is not None else -1
            except (TypeError, ValueError):
                next_last = -1
            next_cursor = str(next_last) if next_last > 0 else "-1"
            return data_obj["fileList"], next_cursor, None, (next_last > 0)

        def _conv(item: Any) -> Optional[Dict[str, Any]]:
            if not isinstance(item, dict) or int(item.get("trashed", 0) or 0) == 1:
                return None
            return self._convert_openapi_v2_item(item)

        try:
            converted = self._paginate_by_cursor(
                _fetch,
                convert_item=_conv,
                initial_cursor="",
                end_cursors=("", "-1", "0"),
                allow_repeat_cursor=False,
                max_pages=1000,
                max_items=max_items,
                drive_label="123 OpenAPI V2",
            )
        except StopIteration:
            return early_box["res"]
        except AdapterProtocolError as exc:
            return exc.to_error_response()
        return {"code": 0, "message": "ok", "data": {"list": converted}, "metadata": {"_total": len(converted), "_api": "openapi_v2"}}

    def _get_downurl_openapi_v2(self, fid_int: int) -> str:
        """通过 123 官方 OpenAPI `/api/v1/file/download_info` 获取直链。"""
        res = self._openapi_request("GET", "/api/v1/file/download_info", params={"fileId": int(fid_int)}, timeout=25)
        if res.get("code") not in (0, 200):
            raise RuntimeError(str(res.get("message") or f"123 OpenAPI download_info 失败(code={res.get('code')})"))
        data_obj = res.get("data") if isinstance(res.get("data"), dict) else {}
        dl_url = str(data_obj.get("downloadUrl") or data_obj.get("DownloadUrl") or "").strip()
        if not dl_url:
            raise RuntimeError("123 OpenAPI 未返回 downloadUrl")
        return dl_url

    def init(self) -> Any:
        info = None
        if self._authorization:
            if self._debug:
                logger.debug(f"[123pan] init: try existing authorization account={self._account_name}")
            info = self.get_account_info()
        if not info and self._user_name and self._password:
            logger.info(f"[123pan] init: relogin account={self._account_name}")
            login_res = self._login()
            if login_res.get("code") in (0, 200):
                info = self.get_account_info()
        if info:
            self.is_active = True
            self.nickname = info.get("Nickname") or info.get("NickName") or self._account_name
            logger.info(f"[123pan] init ok: account={self._account_name} nickname={self.nickname}")
            return info
        if self._has_openapi_credentials():
            tok = self._ensure_open_api_token(force_refresh=False)
            if tok:
                self.is_active = True
                self.nickname = self.nickname or self._account_name
                logger.info(f"[123pan] init ok via OpenAPI V2: account={self._account_name}")
                return {"Nickname": self.nickname, "openapi": True}
        logger.warning(f"[123pan] init failed: account={self._account_name}")
        return False

    def _ensure_login(self) -> bool:
        """确保 Web 通道已持有有效 Authorization；双凭据账号回退 Web 时绝不因 OpenAPI 凭据短路跳过 _login()。"""
        if self.is_active and self._authorization:
            return True
        if self._authorization:
            info = self.get_account_info()
            if info:
                self.is_active = True
                self.nickname = info.get("Nickname") or info.get("NickName") or self.nickname or self._account_name
                return True
        if self._user_name and self._password:
            logger.info(f"[123pan] ensure_login: acquiring web authorization account={self._account_name}")
            login_res = self._login()
            if login_res.get("code") in (0, 200) and self._authorization:
                self.is_active = True
                return True
        self._invalidate_resolve_dir_cache()
        logger.warning(f"[123pan] ensure_login failed: account={self._account_name}")
        return False

    def extract_url(self, url: str) -> Tuple[Optional[str], str, Any, List]:
        """解析 123 云盘分享链接（保留短链 UserID 域名解析，核心字段委托单一真相源 extract_share_url_for_adapter）。"""
        from app.services.resource_share_identity import extract_share_url_for_adapter, sanitize_share_url

        raw_url = sanitize_share_url(url)
        parsed = urlparse(raw_url)
        netloc = str(parsed.netloc or "").strip().lower()
        short_match = re.search(r"^/(?:s|ps)/([^/?#]+)", parsed.path or "")
        if parsed.scheme and short_match and re.fullmatch(r"(?:www\.)?(?:123865|123864|123912|123684|123685|123952|123592|123565|123242|123pan)\.(?:com|cn)", netloc):
            short_share_key = short_match.group(1).split(".")[0]
            try:
                resp = self._session.get(
                    "https://www.123pan.cn/gsb/s/share-key",
                    params={"shareKey": short_share_key},
                    headers={
                        "User-Agent": self.WEB_USER_AGENT,
                        "Accept": "application/json, text/plain, */*",
                        "Referer": f"{parsed.scheme}://{parsed.netloc}{parsed.path}",
                    },
                    timeout=15,
                )
                share_key_data = resp.json()
                user_id = ((share_key_data.get("info") or {}).get("data") or {}).get("UserID")
                if user_id:
                    suffix = f"?{parsed.query}" if parsed.query else ""
                    if parsed.fragment:
                        suffix += f"#{parsed.fragment}"
                    raw_url = f"https://{user_id}.share.123pan.cn/123pan/{short_share_key}{suffix}"
                    parsed = urlparse(raw_url)
            except Exception as e:
                logger.warning(f"[123pan] resolve share uid failed: url={raw_url} err={e}")
        if parsed.scheme and parsed.netloc:
            self._share_base = f"{parsed.scheme}://{parsed.netloc}" if re.search(r"\.share\.(?:123pan|123865|123864|123684|123685|123952|123912|123592|123565|123242)\.(?:com|cn)$", parsed.netloc.lower()) else "https://www.123pan.cn"
        share_key, passcode, pdir_fid, paths = extract_share_url_for_adapter(
            raw_url, drive_type="123", default_pdir_fid=0, pdir_fid_as_int=True
        )
        self._last_share_key = share_key or ""
        if self._debug:
            logger.debug(f"[123pan] extract_url: base={self._share_base} share_key={share_key} pwd_present={'Y' if bool(passcode) else 'N'}")
        return share_key, passcode, pdir_fid, paths

    def get_stoken(self, pwd_id: str, passcode: str = "") -> Dict:
        info = self._share_request("GET", f"/gsb/s/{pwd_id}")
        if info.get("info", {}).get("code") != 0:
            return {"status": 404, "message": info.get("info", {}).get("message", "分享不存在"), "data": {}}
        has_pwd = bool(info.get("info", {}).get("data", {}).get("HasPwd"))
        if not has_pwd:
            return {"status": 200, "data": {"stoken": "None"}}
        if not passcode:
            return {"status": 400, "message": "提取码不能为空", "data": {}}
        chk = self._share_request("GET", "/gsb/s/pwd-check", params={"shareKey": pwd_id, "pwd": passcode})
        if chk.get("info", {}).get("code") == 0:
            return {"status": 200, "data": {"stoken": passcode}}
        return {"status": 403, "message": chk.get("info", {}).get("message", "提取码错误"), "data": {}}

    def _share_list(self, share_key: str, share_pwd: str, parent_file_id: int) -> List[Dict]:
        list_merge: List[Dict] = []
        seen_fids: set[str] = set()
        next_val: Any = 0
        max_pages = 500
        for page in range(1, max_pages + 1):
            params = {
                "limit": 100,
                "next": next_val if next_val not in ("", None) else 0,
                "orderBy": "file_name",
                "orderDirection": "asc",
                "shareKey": share_key,
                "ParentFileId": parent_file_id,
                "Page": page,
                "event": "homeListFile",
                "operateType": 1,
            }
            if share_pwd:
                params["SharePwd"] = share_pwd
            resp = self._request("GET", "/b/api/share/get", params=params, base_url=self._share_base, timeout=30)
            if resp.get("code") != 0:
                raise RuntimeError(resp.get("message", "获取分享列表失败"))
            data = resp.get("data") or {}
            info_list = data.get("InfoList") or []
            if not info_list:
                break
            added_in_page = 0
            for it in info_list:
                fid_key = str(it.get("FileId") or "") if isinstance(it, dict) else ""
                if fid_key and fid_key in seen_fids:
                    continue
                if fid_key:
                    seen_fids.add(fid_key)
                list_merge.append(it)
                added_in_page += 1
            if added_in_page == 0:
                break
            next_val = data.get("Next")
            if next_val in ("-1", -1, None):
                break
            if page >= max_pages:
                raise RuntimeError(f"123云盘分享目录分页达到上限({max_pages}页)仍有余量，拒绝返回截断列表")
        if self._debug:
            logger.debug(f"[123pan] share_list done: share_key={share_key} parent={parent_file_id} count={len(list_merge)}")
        return list_merge

    def _get_share_full_path(self, share_key: str, share_pwd: str, target_dir_fid: int) -> List[Dict[str, str]]:
        cache_key = f"{self._share_base}|{share_key}|{share_pwd}|{target_dir_fid}"
        cached = self._share_path_cache.get(cache_key)
        if cached is not None:
            return cached

        if target_dir_fid in (0, "0", None):
            self._share_path_cache[cache_key] = []
            return []

        try:
            target_dir_fid_int = int(target_dir_fid)
        except Exception:
            self._share_path_cache[cache_key] = []
            return []

        visited_dirs = set()
        parent_map: Dict[int, int] = {}
        name_map: Dict[int, str] = {}

        q = deque([0])
        visited_dirs.add(0)
        list_calls = 0
        max_list_calls = 300

        while q and list_calls < max_list_calls:
            cur = q.popleft()
            try:
                items = self._share_list(share_key, share_pwd, cur)
                list_calls += 1
            except Exception as exc:
                logger.debug("[123pan] share_list bfs skip fid=%s err=%s", cur, exc)
                continue

            for it in items:
                try:
                    fid = int(it.get("FileId", 0))
                except Exception as exc:
                    logger.debug("[123pan] parse share FileId failed: %s", exc)
                    continue
                if fid <= 0:
                    continue
                if fid not in name_map:
                    name_map[fid] = it.get("FileName", "") or ""
                if fid not in parent_map:
                    parent_map[fid] = cur

                if fid == target_dir_fid_int:
                    path_nodes: List[Dict[str, str]] = []
                    node = fid
                    guard = 0
                    while node in parent_map and guard < 200:
                        path_nodes.append({"fid": str(node), "file_name": name_map.get(node, "")})
                        node = parent_map.get(node, 0)
                        guard += 1
                        if node == 0:
                            break
                    path_nodes.reverse()
                    self._share_path_cache[cache_key] = path_nodes
                    return path_nodes

                is_dir = int(it.get("Type", 0)) == 1
                if is_dir and fid not in visited_dirs:
                    visited_dirs.add(fid)
                    q.append(fid)

        if self._debug:
            logger.debug(
                f"[123pan] share_full_path not found: share_key={share_key} target={target_dir_fid_int} "
                f"calls={list_calls}"
            )
        self._share_path_cache[cache_key] = []
        return []

    def get_detail(
        self,
        pwd_id: str,
        stoken: str,
        pdir_fid: str,
        _fetch_share: int = 0,
        fetch_share_full_path: int = 0,
    ) -> Dict:
        if stoken == "None":
            stoken = ''
        try:
            parent_id = int(pdir_fid or 0)
        except Exception:
            parent_id = 0
        try:
            info_list = self._share_list(pwd_id, stoken, parent_id)
        except Exception as e:
            return {"code": 500, "message": str(e), "data": {"list": []}}

        converted = [self._convert_share_item(i) for i in info_list]
        full_path = []
        if fetch_share_full_path and parent_id not in (0, "0"):
            try:
                full_path = self._get_share_full_path(pwd_id, stoken, parent_id)
            except Exception:
                full_path = []
        return {
            "code": 0,
            "message": "ok",
            "data": {
                "list": converted,
                "full_path": full_path,
            },
            "metadata": {"_total": len(converted)},
        }

    def _convert_share_item(self, item: Dict) -> Dict:
        is_dir = int(item.get("Type", 0)) == 1
        fid = str(item.get("FileId", "0"))
        file_name = item.get("FileName", "")
        updated_at = self._parse_time_to_ts(item.get("UpdateAt") or item.get("CreateAt") or item.get("TrashedAt"))
        token = {
            "file_id": item.get("FileId"),
            "type": item.get("Type", 0),
            "etag": item.get("Etag", ""),
            "size": item.get("Size", 0),
            "file_name": file_name,
        }
        return {
            "fid": fid,
            "file_name": file_name,
            "file_type": 0 if is_dir else 1,
            "dir": is_dir,
            "size": item.get("Size", 0),
            "updated_at": updated_at,
            "share_fid_token": json.dumps(token, ensure_ascii=False),
            "obj_category": 0,
        }

    def ls_dir(self, pdir_fid: str, max_items: int = 0, **kwargs) -> Dict:
        try:
            parent_id = int(pdir_fid or 0)
        except Exception:
            parent_id = 0

        if self._has_openapi_credentials():
            open_res = self._ls_dir_openapi_v2(parent_id, max_items=max_items)
            if open_res is not None:
                return open_res

        if not self._ensure_login():
            return {"code": 401, "message": "未登录或登录失败", "data": {"list": []}}

        endpoint_state: Dict[str, Optional[str]] = {"path": None}
        page_limit = self.get_effective_page_size(100, max_size=100)

        def _fetch(cursor: str, page_idx: int) -> tuple[list[Any], Optional[str], Optional[int], Optional[bool]]:
            params = {
                "driveId": "0",
                "limit": str(page_limit),
                "next": cursor or "0",
                "orderBy": "file_id",
                "orderDirection": "desc",
                "parentFileId": str(parent_id),
                "trashed": "false",
                "SearchData": "",
                "Page": str(page_idx),
                "OnlyLookAbnormalFile": "0",
                "event": "homeListFile",
                "operateType": "4",
                "inDirectSpace": "false",
            }
            if endpoint_state["path"] is None:
                resp = self._request("GET", "/b/api/file/list/new", params=params, timeout=(10, 25))
                if resp.get("code") == 0:
                    endpoint_state["path"] = "/b/api/file/list/new"
                else:
                    err_code = resp.get("code")
                    err_msg = str(resp.get("message") or "").lower()
                    non_fallback = err_code in (401, 403, 429) or any(
                        tok in err_msg for tok in ("频繁", "限流", "rate", "too many", "timeout", "timed out", "未登录", "token")
                    )
                    if not non_fallback:
                        resp = self._request("GET", "/api/file/list/new", params=params, timeout=(10, 25))
                        if resp.get("code") == 0:
                            endpoint_state["path"] = "/api/file/list/new"
            else:
                resp = self._request("GET", endpoint_state["path"], params=params, timeout=(10, 25))
            if resp.get("code") != 0:
                raise AdapterProtocolError(
                    f"第 {page_idx} 页列出目录失败: {resp.get('message', '')}",
                    reason="api_error",
                    code=int(resp.get("code", 500) or 500),
                )
            data_obj = resp.get("data")
            if not isinstance(data_obj, dict) or "InfoList" not in data_obj or not isinstance(data_obj.get("InfoList"), list):
                raise AdapterProtocolError(
                    f"protocol_drift: 123 Web 第 {page_idx} 页缺少 data.InfoList 列表字段",
                    reason="missing_InfoList",
                    code=1,
                    protocol_drift=True,
                )
            info_list = data_obj["InfoList"]
            raw_next = data_obj.get("Next") if data_obj.get("Next") is not None else data_obj.get("next")
            next_val = str(raw_next).strip() if raw_next is not None else ""
            raw_total = data_obj.get("Total") if data_obj.get("Total") is not None else data_obj.get("total")
            try:
                total_hint = int(raw_total) if raw_total is not None else 0
            except (TypeError, ValueError):
                total_hint = 0
            if next_val == "-1":
                return info_list, "-1", total_hint, False
            if not next_val:
                has_more = (total_hint > 0) or (len(info_list) >= page_limit)
                return info_list, ("0" if has_more else "-1"), total_hint, (None if total_hint > 0 else has_more)
            return info_list, (next_val if next_val not in ("", "0") else "0"), total_hint, True

        try:
            converted = self._paginate_by_cursor(
                _fetch,
                convert_item=self._convert_dir_item,
                initial_cursor="0",
                end_cursors=("-1",),
                allow_repeat_cursor=True,
                max_pages=1000,
                max_items=max_items,
                drive_label="123云盘",
            )
        except AdapterProtocolError as exc:
            return exc.to_error_response()

        if self._debug:
            logger.debug("[123pan] ls_dir ok: pdir_fid=%s count=%d", pdir_fid, len(converted))
        return {"code": 0, "message": "ok", "data": {"list": converted}, "metadata": {"_total": len(converted)}}

    def _convert_dir_item(self, item: Dict) -> Dict:
        is_dir = int(item.get("Type", 0)) == 1
        updated_at = self._parse_time_to_ts(item.get("UpdateAt") or item.get("CreateAt") or item.get("TrashedAt"))
        return {
            "fid": str(item.get("FileId", "0")),
            "file_name": item.get("FileName", ""),
            "file_type": 0 if is_dir else 1,
            "dir": is_dir,
            "size": item.get("Size", 0),
            "updated_at": updated_at,
            "obj_category": 0,
            "etag": str(item.get("Etag") or ""),
            "s3_key_flag": str(item.get("S3KeyFlag") or ""),
            "raw_type": int(item.get("Type", 0) or 0),
        }

    @staticmethod
    def _sign_path_123(raw_url: str, *, os_name: str = "web", version: str = "3") -> str:
        """对齐 OpenList drivers/123/util.go signPath：为 123pan /b/api 接口附加时间与 CRC32 签名参数。"""
        table = "adefghlmyijnopkqrstubcvwsz"
        parsed = urlparse(raw_url)
        rnd = str(int(round(1e7 * random.random())))
        cst = timezone(timedelta(hours=8))
        now = datetime.now(cst)
        ts = str(int(now.timestamp()))
        now_digits = now.strftime("%Y%m%d%H%M")
        mapped = "".join(table[ord(ch) - 48] for ch in now_digits)
        time_sign = str(zlib.crc32(mapped.encode("ascii")) & 0xFFFFFFFF)
        data = "|".join([ts, rnd, parsed.path, os_name, version, time_sign])
        data_sign = str(zlib.crc32(data.encode("utf-8")) & 0xFFFFFFFF)
        qs = parse_qs(parsed.query, keep_blank_values=True)
        qs[time_sign] = [f"{ts}-{rnd}-{data_sign}"]
        new_query = urlencode(qs, doseq=True)
        return urlunparse(parsed._replace(query=new_query))

    @staticmethod
    def _is_valid_http_url(url: str) -> bool:
        s = str(url or "").strip()
        if not s or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in s):
            return False
        parsed = urlparse(s)
        return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc) and not any(
            ch.isspace() for ch in parsed.netloc
        )

    @staticmethod
    def _decode_123_download_params(download_url: str) -> str:
        """健壮解包 123 download_info 返回的 ?params=<base64> 包装链。

        兼容 parse_qs 把未转义 '+' 转空格、缺失 '=' padding 与 URL-safe '-_' 变体；
        仅在解码结果是合法无控制字符的 http/https URL 时采纳，否则安全回退原 download_url。
        """
        raw_url = str(download_url or "").strip()
        if not raw_url:
            return raw_url
        parsed = urlparse(raw_url)
        params_vals = parse_qs(parsed.query).get("params") or []
        if not params_vals or not params_vals[0]:
            return raw_url
        raw_param = str(params_vals[0]).replace(" ", "+")
        cleaned = re.sub(r"\s+", "", raw_param)
        if not cleaned:
            return raw_url
        padded = cleaned + ("=" * ((-len(cleaned)) % 4))
        decoders = (
            (base64.urlsafe_b64decode, base64.b64decode)
            if ("-" in padded or "_" in padded)
            else (base64.b64decode, base64.urlsafe_b64decode)
        )
        for decode_fn in decoders:
            try:
                decoded_bytes = decode_fn(padded.encode("ascii"))
                decoded = decoded_bytes.decode("utf-8").strip()
                if Pan123Adapter._is_valid_http_url(decoded):
                    return decoded
            except Exception as exc:
                logger.debug("[123pan] base64 decode params attempt skipped: %s", exc)
        return raw_url

    _PAN123_DISPATCHER_HOST_SUFFIXES = _PAN123_DISPATCHER_HOST_SUFFIXES
    _PAN123_FINAL_EDGE_HOST_SUFFIXES = _PAN123_FINAL_EDGE_HOST_SUFFIXES
    _PAN123_AUTO_REDIRECT_ZERO_RE = _PAN123_AUTO_REDIRECT_ZERO_RE

    @staticmethod
    def _host_matches_suffix(host: str, suffixes: Tuple[str, ...]) -> bool:
        h = str(host or "").strip().lower().rstrip(".")
        if not h:
            return False
        return any(h == sfx or h.endswith("." + sfx) for sfx in suffixes)

    @classmethod
    def _is_123_final_edge_url(cls, url: str) -> bool:
        s = str(url or "").strip()
        if not s:
            return False
        p = urlparse(s)
        qs = parse_qs(p.query)
        if any(str(v).strip() for v in (qs.get("xmfcid") or [])):
            return True
        return cls._host_matches_suffix(p.hostname or "", cls._PAN123_FINAL_EDGE_HOST_SUFFIXES)

    @classmethod
    def _is_123_wrapper_url(cls, url: str) -> bool:
        s = str(url or "").strip()
        if not s:
            return False
        if cls._is_123_final_edge_url(s):
            return False
        p = urlparse(s)
        qs = parse_qs(p.query)
        if "params" in qs:
            return True
        if any(str(v).strip() == "0" for v in (qs.get("auto_redirect") or [])):
            return True
        return "/b/api/file/download_info" in (p.path or "").lower()

    @classmethod
    def _is_123_dispatcher_url(cls, url: str) -> bool:
        s = str(url or "").strip()
        if not s:
            return False
        p = urlparse(s)
        if not cls._host_matches_suffix(p.hostname or "", cls._PAN123_DISPATCHER_HOST_SUFFIXES):
            return False
        if "/b/api/file/download_info" in (p.path or "").lower():
            return False
        qs = parse_qs(p.query)
        return "params" not in qs

    @classmethod
    def _rewrite_123_dispatcher_auto_redirect(cls, url: str) -> str:
        s = str(url or "").strip()
        if not s or "?" not in s:
            return s
        before_frag, hash_sep, frag = s.partition("#")
        base_part, q_sep, query_part = before_frag.partition("?")
        if not q_sep or not query_part:
            return s
        rewritten_q = re.sub(r"(^|&)auto_redirect=0(?=&|$)", r"\1auto_redirect=1", query_part)
        return f"{base_part}?{rewritten_q}{hash_sep}{frag}"

    def _is_real_requests_get(self) -> bool:
        get_fn = getattr(self._session, "get", None)
        return bool(
            isinstance(self._session, requests.Session)
            and getattr(get_fn, "__func__", None) is requests.Session.get
        )

    def _assert_safe_public_123_url(self, target_url: str, label: str) -> str:
        from app.core.net_safety import validate_outbound_url

        try:
            return validate_outbound_url(
                target_url,
                allow_private_networks=False,
                allow_loopback=False,
                resolve_dns=self._is_real_requests_get(),
            )
        except ValueError as exc:
            raise RuntimeError(f"123 CDN {label}地址安全校验失败: {exc}") from exc

    def _probe_123_download_url(self, candidate_url: str, *, user_agent: str = "") -> str:
        """对 123 包装/候选直链执行有界多跳（最多 4 跳）Fail-Closed + SSRF 校验探测，严禁吞掉 4xx/5xx/JSON/HTML 错页或内网地址。"""
        from app.core.net_safety import mask_secrets
        from app.core.playback_contract import strip_cross_origin_redirect_headers

        _assert_safe_public_url = self._assert_safe_public_123_url

        def _read_bounded_bytes(resp_obj: Any, limit: int) -> bytes:
            iter_fn = getattr(resp_obj, "iter_content", None)
            if callable(iter_fn):
                chunks: list[bytes] = []
                total = 0
                for chunk in iter_fn(chunk_size=min(4096, limit)):
                    if not chunk:
                        continue
                    if isinstance(chunk, str):
                        chunk = chunk.encode("utf-8", errors="ignore")
                    take = limit - total
                    if take <= 0:
                        break
                    chunks.append(chunk[:take])
                    total += min(len(chunk), take)
                    if total >= limit:
                        break
                return b"".join(chunks)
            raw_content = getattr(resp_obj, "content", b"")
            if isinstance(raw_content, bytes):
                return raw_content[:limit]
            raw_text = getattr(resp_obj, "text", "")
            return str(raw_text or "").encode("utf-8", errors="ignore")[:limit]

        suppress_headers: Dict[str, Any] = {
            "Authorization": None,
            "authorization": None,
            "content-type": None,
            "Content-Type": None,
            "platform": None,
            "App-Version": None,
            "app-version": None,
            "x-app-version": None,
            "LoginUuid": None,
            "Cache-Control": None,
            "Pragma": None,
            "osversion": None,
            "devicetype": None,
            "devicename": None,
            "host": None,
        }
        active_headers: Dict[str, str] = {
            "Referer": f"{self._api_base}/",
            "User-Agent": str(user_agent or self.WEB_USER_AGENT),
            "Range": "bytes=0-0",
            "Accept-Encoding": "identity",
        }
        current_url = _assert_safe_public_url(candidate_url, "探测入口")

        for _hop in range(4):
            if _hop > 0:
                current_url = _assert_safe_public_url(current_url, f"第 {_hop + 1} 跳")
            probe_headers: Dict[str, Any] = {**suppress_headers, **active_headers}
            try:
                probe_resp = self._session.get(
                    current_url,
                    headers=probe_headers,
                    allow_redirects=False,
                    stream=True,
                    timeout=(8, 15),
                )
            except Exception as exc:
                raise RuntimeError(f"123 CDN 直链探测异常: {mask_secrets(str(exc))[:240]}") from exc

            try:
                status_code = int(getattr(probe_resp, "status_code", 0) or 0)
                resp_headers = getattr(probe_resp, "headers", None) or {}
                if status_code in (301, 302, 303, 307, 308):
                    loc = str(resp_headers.get("Location") or resp_headers.get("location") or "").strip()
                    if not loc:
                        raise RuntimeError("123 CDN 3xx 跳转缺少有效 Location")
                    resolved = urljoin(current_url, loc).strip()
                    if not self._is_valid_http_url(resolved):
                        raise RuntimeError("123 CDN 3xx 跳转缺少有效 Location")
                    next_url = _assert_safe_public_url(resolved, "3xx 跳转")
                    if not self._is_123_wrapper_url(next_url):
                        return next_url
                    active_headers = strip_cross_origin_redirect_headers(active_headers, current_url, next_url)
                    current_url = next_url
                    continue

                if status_code >= 400:
                    raw_snippet = _read_bounded_bytes(probe_resp, 4096).decode("utf-8", errors="ignore").strip()
                    snippet = mask_secrets(raw_snippet)[:240]
                    raise RuntimeError(f"123 CDN 直链探测被拒绝（HTTP {status_code}）: {snippet}")

                if 200 <= status_code < 300:
                    ct = str(resp_headers.get("Content-Type") or resp_headers.get("content-type") or "").strip()
                    ct_low = ct.lower()
                    cr = str(resp_headers.get("Content-Range") or resp_headers.get("content-range") or "").strip().lower()
                    is_text_like = any(tok in ct_low for tok in ("json", "html", "text", "xml"))
                    if status_code == 206 or cr.startswith("bytes ") or not is_text_like:
                        return current_url

                    raw_text = _read_bounded_bytes(probe_resp, 65536).decode("utf-8", errors="ignore").strip()
                    parsed_json: Any = None
                    if raw_text.startswith("{") or "json" in ct_low:
                        try:
                            parsed_json = json.loads(raw_text)
                        except (ValueError, TypeError) as exc:
                            logger.debug("[123pan] probe response json decode failed: %s", exc)
                    if isinstance(parsed_json, dict):
                        data_obj = parsed_json.get("data") if isinstance(parsed_json.get("data"), dict) else {}
                        redir = str(
                            data_obj.get("redirect_url")
                            or data_obj.get("RedirectUrl")
                            or parsed_json.get("redirect_url")
                            or parsed_json.get("RedirectUrl")
                            or ""
                        ).strip()
                        if redir and self._is_valid_http_url(redir):
                            next_url = _assert_safe_public_url(redir, "JSON redirect_url ")
                            if not self._is_123_wrapper_url(next_url):
                                return next_url
                            active_headers = strip_cross_origin_redirect_headers(active_headers, current_url, next_url)
                            current_url = next_url
                            continue
                        j_code = parsed_json.get("code")
                        j_msg = mask_secrets(str(parsed_json.get("message") or parsed_json.get("msg") or raw_text))[:240]
                        raise RuntimeError(f"123 直链解包失败（code={j_code}）: {j_msg}")
                    raise RuntimeError(f"123 直链探测返回非媒体响应（HTTP {status_code}, content-type={ct}）")

                raise RuntimeError(f"123 CDN 直链探测返回异常状态码（HTTP {status_code}）")
            finally:
                close_fn = getattr(probe_resp, "close", None)
                if callable(close_fn):
                    close_fn()

        raise RuntimeError("123 CDN 直链解包跳数超限")

    def get_download_url_by_fid(
        self,
        file_id: str,
        user_agent: str = "",
        *,
        file_meta: Optional[Dict[str, Any]] = None,
    ) -> str:
        """v2.30.0 / v2.47.0 / v2.61.2: 获取 123 云盘直链（优先 OpenAPI，回退 Web download_info + 严格 Fail-Closed 探测）。"""
        fid_str = str(file_id or "").strip()
        if not fid_str:
            raise RuntimeError("file_id 不能为空")
        try:
            fid_int = int(fid_str)
        except ValueError as exc:
            raise RuntimeError(f"非法的 123 文件 ID：{fid_str}") from exc

        def _is_non_fallback_123_err(err_text: str, code_val: Any = None) -> bool:
            low = str(err_text or "").lower()
            if str(code_val or "") in ("401", "403", "429"):
                return True
            return any(
                kw in low
                for kw in (
                    "429",
                    "今日流量",
                    "流量已达上限",
                    "流量不足",
                    "日流量",
                    "今日下载",
                    "配额",
                    "超出每日",
                    "quota",
                    "traffic",
                    "限流",
                    "频控",
                    "频繁",
                    "风控",
                    "rate limit",
                    "too many requests",
                )
            )

        if self._has_openapi_credentials():
            try:
                open_url = self._get_downurl_openapi_v2(fid_int)
                if open_url:
                    unpacked_open = self._decode_123_download_params(open_url)
                    if self._is_123_dispatcher_url(unpacked_open):
                        rewritten = self._rewrite_123_dispatcher_auto_redirect(unpacked_open)
                        return self._assert_safe_public_123_url(rewritten, "调度直链")
                    if self._is_123_wrapper_url(unpacked_open):
                        return self._probe_123_download_url(unpacked_open, user_agent=user_agent)
                    return unpacked_open
            except Exception as exc:
                if "地址安全校验失败" in str(exc):
                    raise
                if _is_non_fallback_123_err(str(exc)):
                    raise RuntimeError(f"123 OpenAPI 触发限流或流量配额上限: {exc}") from exc
                if not self._has_web_credentials():
                    raise RuntimeError(f"123 OpenAPI 获取直链失败: {exc}") from exc
                logger.warning("[123pan] OpenAPI download_info failed fid=%s, falling back to Web API: %s", fid_int, exc)

        if not self._ensure_login():
            raise RuntimeError("123 云盘未登录或 Authorization 已失效")

        meta = dict(file_meta or {})
        body = {
            "driveId": 0,
            "etag": str(meta.get("etag") or ""),
            "fileId": fid_int,
            "fileName": str(meta.get("file_name") or ""),
            "s3keyFlag": str(meta.get("s3_key_flag") or ""),
            "size": int(meta.get("size") or 0),
            "type": int(meta.get("raw_type") or 0),
        }
        signed_url = self._sign_path_123("https://yun.123pan.com/b/api/file/download_info")
        res = self._request("POST", signed_url, json_data=body, timeout=25)
        if not isinstance(res, dict) or res.get("code") not in (0, 200):
            first_msg = str((res or {}).get("message") or "")
            first_code = (res or {}).get("code") if isinstance(res, dict) else None
            if _is_non_fallback_123_err(first_msg, first_code):
                raise RuntimeError(f"123 获取下载信息触发限流/流量上限（code={first_code}）: {first_msg}")
            # 非限流/配额错误才回退当前 _api_base
            alt_url = self._sign_path_123(f"{self._api_base}/b/api/file/download_info")
            res = self._request("POST", alt_url, json_data=body, timeout=25)
        if not isinstance(res, dict) or res.get("code") not in (0, 200):
            raise RuntimeError(str((res or {}).get("message") or f"123 获取下载信息失败（code={(res or {}).get('code')}）"))

        download_url = str(((res.get("data") or {}).get("DownloadUrl")) or "").strip()
        if not download_url:
            raise RuntimeError("123 云盘未返回 DownloadUrl")

        candidate_url = self._decode_123_download_params(download_url)
        if self._is_123_dispatcher_url(candidate_url):
            rewritten = self._rewrite_123_dispatcher_auto_redirect(candidate_url)
            return self._assert_safe_public_123_url(rewritten, "调度直链")
        if self._is_123_final_edge_url(candidate_url):
            return self._assert_safe_public_123_url(candidate_url, "边缘直链")
        return self._probe_123_download_url(candidate_url, user_agent=user_agent)

    def _ensure_resolve_dir_cache_state(
        self,
    ) -> Tuple[threading.Lock, OrderedDict[str, Tuple[float, List[Dict[str, Any]]]]]:
        lock = getattr(self, "_resolve_dir_cache_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._resolve_dir_cache_lock = lock
        cache = getattr(self, "_resolve_dir_cache", None)
        if cache is None:
            cache = OrderedDict()
            self._resolve_dir_cache = cache
        return lock, cache

    def _invalidate_resolve_dir_cache(self, parent_fid: Optional[str] = None) -> None:
        lock, cache = self._ensure_resolve_dir_cache_state()
        with lock:
            if parent_fid is None:
                cache.clear()
            else:
                cache.pop(str(parent_fid), None)

    def _ls_dir_cached_with_meta(
        self,
        parent_fid: str,
        *,
        force_refresh: bool = False,
    ) -> Tuple[List[Dict[str, Any]], bool]:
        """线程安全短 TTL 目录缓存（120s / 256 项），仅缓存 code == 0 有效目录列表。"""
        pid = str(parent_fid or "0").strip() or "0"
        lock, cache = self._ensure_resolve_dir_cache_state()
        now = time.monotonic()
        if not force_refresh:
            with lock:
                entry = cache.get(pid)
                if entry is not None:
                    expires_at, items = entry
                    if now < expires_at:
                        cache.move_to_end(pid)
                        return [dict(it) for it in items], True
                    cache.pop(pid, None)
        listing = self.ls_dir(pid, max_items=0)
        if int((listing or {}).get("code", 1)) != 0:
            raise RuntimeError(str((listing or {}).get("message") or "123 列目录失败"))
        raw_items = (((listing or {}).get("data") or {}).get("list") or [])
        snapshot = [dict(it) for it in raw_items if isinstance(it, dict)]
        with lock:
            cache[pid] = (time.monotonic() + self._RESOLVE_DIR_CACHE_TTL_SECONDS, snapshot)
            cache.move_to_end(pid)
            while len(cache) > self._RESOLVE_DIR_CACHE_MAXSIZE:
                cache.popitem(last=False)
        return [dict(it) for it in snapshot], False

    def _ls_dir_cached(self, parent_fid: str, *, force_refresh: bool = False) -> List[Dict[str, Any]]:
        items, _ = self._ls_dir_cached_with_meta(parent_fid, force_refresh=force_refresh)
        return items

    def resolve_download_by_path(
        self,
        file_path: str,
        user_agent: str = "",
        *,
        known_parent_fid: str = "",
    ) -> Dict[str, Any]:
        """v2.30.0 / v2.61.3: 优先用 known_parent_fid 单层定位，未命中再逐级缓存定位 123 文件并取直链。"""
        if not self._has_openapi_credentials() and not self._ensure_login():
            raise RuntimeError("123 云盘未登录或 Authorization 已失效")
        normalized = re.sub(r"/{2,}", "/", f"/{str(file_path or '').strip()}").rstrip("/")
        if normalized in ("", "/"):
            raise RuntimeError("目标路径为根目录，非可播放文件")
        segments = [seg for seg in normalized.split("/") if seg]
        target_name = segments[-1]
        target_item: Optional[Dict[str, Any]] = None

        known_pid = str(known_parent_fid or "").strip()
        if known_pid:
            try:
                items, from_cache = self._ls_dir_cached_with_meta(known_pid)
                matched = next(
                    (it for it in items if str(it.get("file_name") or "") == target_name and not it.get("dir")),
                    None,
                )
                if matched is None and from_cache:
                    items, _ = self._ls_dir_cached_with_meta(known_pid, force_refresh=True)
                    matched = next(
                        (it for it in items if str(it.get("file_name") or "") == target_name and not it.get("dir")),
                        None,
                    )
                if matched is not None:
                    target_item = matched
            except Exception as exc:
                low_err = str(exc or "").lower()
                if any(tok in low_err for tok in ("401", "403", "429", "频繁", "限流", "风控", "token", "登录")):
                    raise
                logger.debug(
                    "[123pan] known_parent_fid=%s fast resolve miss for %s, falling back to path walk: %s",
                    known_pid,
                    normalized,
                    exc,
                )

        if target_item is None:
            parent_id = "0"
            for idx, seg in enumerate(segments):
                is_last = idx == len(segments) - 1
                items, from_cache = self._ls_dir_cached_with_meta(parent_id)
                matched = next((it for it in items if str(it.get("file_name") or "") == seg), None)
                if matched is None and from_cache:
                    items, _ = self._ls_dir_cached_with_meta(parent_id, force_refresh=True)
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
        url = self.get_download_url_by_fid(fid, user_agent=user_agent, file_meta=target_item)
        return {
            "fid": fid,
            "url": url,
            "file_name": str(target_item.get("file_name") or ""),
            "size": int(target_item.get("size") or 0),
            "headers": {
                "Referer": f"{self._api_base}/",
                "User-Agent": str(user_agent or self.WEB_USER_AGENT),
            },
        }

    def _mkdir_under(self, parent_fid: int, name: str) -> Dict:
        if self._has_openapi_credentials():
            resp = self._openapi_request(
                "POST",
                "/upload/v1/file/mkdir",
                json_data={"name": name, "parentID": int(parent_fid)},
                timeout=30,
            )
            if resp.get("code") == 0:
                data_obj = resp.get("data") if isinstance(resp.get("data"), dict) else {}
                dir_id = (
                    data_obj.get("dirID")
                    or data_obj.get("dirId")
                    or data_obj.get("fileID")
                    or data_obj.get("fileId")
                    or 0
                )
                return {
                    "code": 0,
                    "message": "ok",
                    "data": {"Info": {"FileId": int(dir_id or 0)}, "dirID": int(dir_id or 0)},
                }
            err_code = resp.get("code", 500)
            err_msg = str(resp.get("message") or "")
            non_fallback = err_code in (429,) or any(
                tok in err_msg.lower() for tok in ("频繁", "限流", "rate", "too many")
            )
            if not self._has_web_credentials() or non_fallback:
                return {
                    "code": err_code,
                    "message": err_msg or "123 OpenAPI 创建目录失败",
                    "data": resp.get("data"),
                }
            logger.warning(
                "[123pan] OpenAPI mkdir failed parent=%s name=%s code=%s msg=%s, falling back to Web API",
                parent_fid,
                name,
                err_code,
                err_msg,
            )
        if not self._ensure_login():
            return {"code": 401, "message": "未登录或登录失败", "data": None}
        payload = {
            "driveId": 0,
            "etag": "",
            "fileName": name,
            "parentFileId": parent_fid,
            "size": 0,
            "type": 1,
            "duplicate": 1,
            "NotReuse": True,
            "event": "newCreateFolder",
            "operateType": 1,
        }
        return self._request("POST", "/a/api/file/upload_request", json_data=payload, timeout=30)

    def mkdir(self, dir_path: str) -> Dict:
        dir_path = re.sub(r"/{2,}", "/", f"/{dir_path}".strip())
        if dir_path in ("/", ""):
            return {"code": 0, "data": {"fid": "0"}}
        parts = [p for p in dir_path.split("/") if p]
        current_fid = 0
        current_path = ""
        for name in parts:
            current_path = f"{current_path}/{name}" if current_path else f"/{name}"
            cached = self.savepath_fid.get(current_path)
            if cached:
                try:
                    current_fid = int(cached)
                    continue
                except Exception as exc:
                    logger.debug("[123pan] parse cached fid failed path=%s err=%s", current_path, exc)
            children = self.ls_dir(str(current_fid), max_items=2000)
            found = None
            if children.get("code") == 0:
                for it in children.get("data", {}).get("list", []):
                    if it.get("dir") and it.get("file_name") == name:
                        found = it
                        break
            if found:
                current_fid = int(found["fid"])
                self.savepath_fid[current_path] = str(current_fid)
                continue
            created = self._mkdir_under(current_fid, name)
            if created.get("code") != 0:
                return {"code": created.get("code", 500), "message": created.get("message", "创建目录失败")}
            data_obj = created.get("data") if isinstance(created.get("data"), dict) else {}
            info = data_obj.get("Info") if isinstance(data_obj.get("Info"), dict) else {}
            raw_new_id = info.get("FileId") or data_obj.get("dirID") or data_obj.get("dirId") or 0
            current_fid = int(raw_new_id or 0)
            if current_fid <= 0:
                return {"code": 500, "message": "创建目录成功但未返回有效目录 ID"}
            self.savepath_fid[current_path] = str(current_fid)
            self._invalidate_resolve_dir_cache()
        return {"code": 0, "message": "ok", "data": {"fid": str(current_fid)}}

    def rename(self, fid: str, file_name: str) -> Dict:
        try:
            fid_int = int(fid)
        except (TypeError, ValueError) as exc:
            return {"code": 400, "message": f"123网盘文件 ID 格式无效: {exc}", "data": None}

        if self._has_openapi_credentials():
            resp = self._openapi_request(
                "PUT",
                "/api/v1/file/name",
                json_data={"fileId": fid_int, "fileName": file_name},
                timeout=30,
            )
            if resp.get("code") == 0:
                self.savepath_fid.clear()
                self._invalidate_resolve_dir_cache()
                return {"code": 0, "message": "ok", "data": resp.get("data")}
            err_code = resp.get("code", 500)
            err_msg = str(resp.get("message") or "")
            non_fallback = err_code in (429,) or any(
                tok in err_msg.lower() for tok in ("频繁", "限流", "rate", "too many")
            )
            if not self._has_web_credentials() or non_fallback:
                return {
                    "code": err_code,
                    "message": err_msg or "123 OpenAPI 重命名失败",
                    "data": resp.get("data"),
                }
            logger.warning(
                "[123pan] OpenAPI rename failed fid=%s code=%s msg=%s, falling back to Web API",
                fid_int,
                err_code,
                err_msg,
            )

        if not self._ensure_login():
            return {"code": 401, "message": "未登录或登录失败", "data": None}
        payload = {
            "driveId": 0,
            "fileId": fid_int,
            "fileName": file_name,
            "event": "fileRename",
            "operateType": 1,
        }
        resp = self._request("POST", "/b/api/file/rename", json_data=payload, timeout=30)
        if resp.get("code") == 0:
            self.savepath_fid.clear()
            self._invalidate_resolve_dir_cache()
            return {"code": 0, "message": "ok", "data": resp.get("data")}
        return {"code": resp.get("code", 500), "message": resp.get("message", "重命名失败"), "data": resp.get("data")}

    def move_files(self, fids: List[str], to_pdir_fid: str) -> Dict:
        """批量移动文件/文件夹（支持 123 OpenAPI `/api/v1/file/move` 与 Web 通道 `/b/api/file/mod_pid` 双通道）。"""
        raw_ids = [str(f).strip() for f in (fids or []) if str(f).strip()]
        if not raw_ids:
            return {"code": 400, "message": "待移动文件列表为空", "data": None}
        try:
            int_fids = [int(f) for f in raw_ids]
            target_pid = int(str(to_pdir_fid or "0").strip() or "0")
        except (TypeError, ValueError) as exc:
            return {"code": 400, "message": f"123网盘文件或目录 ID 格式无效: {exc}", "data": None}

        batch_size = 100
        # 1) 优先尝试官方 OpenAPI（若已配置 client_id/client_secret 或 open_access_token）
        if self._has_openapi_credentials():
            openapi_ok = True
            moved_any = False
            last_open_data: Any = None
            for idx in range(0, len(int_fids), batch_size):
                chunk = int_fids[idx : idx + batch_size]
                resp = self._openapi_request(
                    "POST",
                    "/api/v1/file/move",
                    json_data={"fileIDs": chunk, "toParentFileID": target_pid},
                    timeout=30,
                )
                if resp.get("code") == 0:
                    moved_any = True
                    last_open_data = resp.get("data")
                    continue
                err_code = resp.get("code", 500)
                err_msg = str(resp.get("message") or "")
                non_fallback = err_code in (429,) or any(
                    tok in err_msg.lower() for tok in ("频繁", "限流", "rate", "too many")
                )
                if idx == 0 and self._has_web_credentials() and not non_fallback:
                    logger.warning(
                        "[123pan] OpenAPI move_files failed code=%s msg=%s, falling back to Web API",
                        err_code,
                        err_msg,
                    )
                    openapi_ok = False
                    break
                if moved_any:
                    self.savepath_fid.clear()
                    self._invalidate_resolve_dir_cache()
                return {
                    "code": err_code,
                    "message": err_msg or "123 OpenAPI 移动文件失败",
                    "data": resp.get("data"),
                }
            if openapi_ok:
                self.savepath_fid.clear()
                self._invalidate_resolve_dir_cache()
                return {"code": 0, "message": "ok", "data": last_open_data}

        # 2) Web Cookie / Token 通道：/b/api/file/mod_pid（失败且非风控时回退 /a/api/file/mod_pid）
        if not self._ensure_login():
            return {"code": 401, "message": "未登录或登录失败", "data": None}
        web_moved_any = False
        last_web_data: Any = None
        for idx in range(0, len(int_fids), batch_size):
            chunk = int_fids[idx : idx + batch_size]
            payload = {
                "driveId": 0,
                "fileIdList": [{"FileId": fid_int} for fid_int in chunk],
                "parentFileId": target_pid,
                "event": "fileMove",
                "operatePlace": 1,
                "RequestSource": None,
            }
            resp = self._request("POST", "/b/api/file/mod_pid", json_data=payload, timeout=30)
            if resp.get("code") != 0:
                err_code = resp.get("code", 500)
                err_msg = str(resp.get("message") or "")
                is_rate_or_auth = err_code in (401, 403, 429) or any(
                    tok in err_msg.lower() for tok in ("频繁", "限流", "rate", "too many", "token", "登录")
                )
                if not is_rate_or_auth:
                    if self._debug:
                        logger.debug("[123pan] move_files fallback to /a/api/file/mod_pid, last=%s", self._summarize_response(resp))
                    resp = self._request("POST", "/a/api/file/mod_pid", json_data=payload, timeout=30)
            if resp.get("code") != 0:
                if web_moved_any:
                    self.savepath_fid.clear()
                    self._invalidate_resolve_dir_cache()
                return {
                    "code": resp.get("code", 500),
                    "message": resp.get("message", "移动文件失败"),
                    "data": resp.get("data"),
                }
            web_moved_any = True
            last_web_data = resp.get("data")
        self.savepath_fid.clear()
        self._invalidate_resolve_dir_cache()
        return {"code": 0, "message": "ok", "data": last_web_data}

    def delete(self, filelist: List[str]) -> Dict:
        """移入回收站（支持 123 OpenAPI `/api/v1/file/trash` 与 Web `/a/api/file/trash` 双通道，每批 100 条）。"""
        raw_ids = [str(f).strip() for f in (filelist or []) if str(f).strip()]
        if not raw_ids:
            return {"code": 400, "message": "待删除文件列表为空", "data": None}
        try:
            int_fids = [int(f) for f in raw_ids]
        except (TypeError, ValueError) as exc:
            return {"code": 400, "message": f"123网盘文件 ID 格式无效: {exc}", "data": None}

        batch_size = 100
        # 1) R-M2: 优先尝试官方 OpenAPI /api/v1/file/trash（纯 OpenAPI 账号无需 Web Authorization）
        if self._has_openapi_credentials():
            openapi_ok = True
            trashed_any = False
            last_open_data: Any = None
            for idx in range(0, len(int_fids), batch_size):
                chunk = int_fids[idx : idx + batch_size]
                resp = self._openapi_request(
                    "POST",
                    "/api/v1/file/trash",
                    json_data={"fileIDs": chunk},
                    timeout=30,
                )
                if resp.get("code") == 0:
                    trashed_any = True
                    last_open_data = resp.get("data")
                    continue
                err_code = resp.get("code", 500)
                err_msg = str(resp.get("message") or "")
                non_fallback = err_code in (429,) or any(
                    tok in err_msg.lower() for tok in ("频繁", "限流", "rate", "too many")
                )
                if idx == 0 and self._has_web_credentials() and not non_fallback:
                    logger.warning(
                        "[123pan] OpenAPI delete failed code=%s msg=%s, falling back to Web API",
                        err_code,
                        err_msg,
                    )
                    openapi_ok = False
                    break
                if trashed_any:
                    self.savepath_fid.clear()
                    self._invalidate_resolve_dir_cache()
                return {
                    "code": err_code,
                    "message": err_msg or "123 OpenAPI 删除文件失败",
                    "data": resp.get("data"),
                }
            if openapi_ok:
                self.savepath_fid.clear()
                self._invalidate_resolve_dir_cache()
                return {"code": 0, "message": "ok", "data": last_open_data}

        # 2) Web 通道：/a/api/file/trash（非鉴权/风控失败回退 /b/api/file/trash）
        if not self._ensure_login():
            return {"code": 401, "message": "未登录或登录失败", "data": None}
        web_trashed_any = False
        last_web_data: Any = None
        for idx in range(0, len(int_fids), batch_size):
            chunk = int_fids[idx : idx + batch_size]
            payload = {
                "driveId": 0,
                "fileTrashInfoList": [{"FileId": fid_int} for fid_int in chunk],
                "operation": True,
            }
            resp = self._request("POST", "/a/api/file/trash", json_data=payload, timeout=30)
            if resp.get("code") != 0:
                err_code = resp.get("code", 500)
                err_msg = str(resp.get("message") or "")
                is_rate_or_auth = err_code in (401, 403, 429) or any(
                    tok in err_msg.lower() for tok in ("频繁", "限流", "rate", "too many", "token", "登录")
                )
                if not is_rate_or_auth:
                    if self._debug:
                        logger.debug(f"[123pan] delete fallback to /b/api/file/trash, last={self._summarize_response(resp)}")
                    resp = self._request("POST", "/b/api/file/trash", json_data=payload, timeout=30)
            if resp.get("code") != 0:
                if web_trashed_any:
                    self.savepath_fid.clear()
                    self._invalidate_resolve_dir_cache()
                return {"code": resp.get("code", 500), "message": resp.get("message", "删除失败"), "data": resp.get("data")}
            web_trashed_any = True
            last_web_data = resp.get("data")
        self.savepath_fid.clear()
        self._invalidate_resolve_dir_cache()
        return {"code": 0, "message": "ok", "data": last_web_data}

    def _reuse_file(self, parent_fid: int, file_name: str, etag: str, size: int) -> Dict:
        if not self._ensure_login():
            return {"code": 401, "message": "未登录或登录失败", "data": None}
        if not etag:
            return {"code": 400, "message": "缺少 etag，无法执行秒传复用", "data": None}
        payload = {
            "driveId": 0,
            "etag": etag,
            "fileName": file_name,
            "parentFileId": parent_fid,
            "size": int(size),
            "type": 0,
            "duplicate": 0,
        }
        return self._request("POST", "/b/api/file/upload_request", json_data=payload, timeout=60)

    def _save_share_tree(
        self,
        share_key: str,
        share_pwd: str,
        share_file_id: int,
        share_file_name: str,
        share_is_dir: bool,
        share_etag: str,
        share_size: int,
        to_parent_fid: int,
        created_top_fids: List[str],
    ):
        if share_is_dir:
            created = self._mkdir_under(to_parent_fid, share_file_name)
            if created.get("code") != 0:
                raise RuntimeError(created.get("message", "创建目录失败"))
            info = (created.get("data") or {}).get("Info") or {}
            new_dir_id = int(info.get("FileId", 0))
            created_top_fids.append(str(new_dir_id))

            children = self._share_list(share_key, share_pwd, share_file_id)
            for child in children:
                is_dir = int(child.get("Type", 0)) == 1
                self._save_share_tree(
                    share_key=share_key,
                    share_pwd=share_pwd,
                    share_file_id=int(child.get("FileId", 0)),
                    share_file_name=child.get("FileName", ""),
                    share_is_dir=is_dir,
                    share_etag=child.get("Etag", ""),
                    share_size=int(child.get("Size", 0)),
                    to_parent_fid=new_dir_id,
                    created_top_fids=created_top_fids,
                )
            return

        reuse = self._reuse_file(to_parent_fid, share_file_name, share_etag, share_size)
        if reuse.get("code") != 0:
            raise RuntimeError(reuse.get("message", "转存失败"))
        info = (reuse.get("data") or {}).get("Info") or {}
        new_file_id = info.get("FileId")
        if new_file_id is not None:
            created_top_fids.append(str(new_file_id))

    def save_file(
        self,
        fid_list: List[str],
        fid_token_list: List[str],
        to_pdir_fid: str,
        pwd_id: str,
        stoken: str,
        file_names: List[str] | None = None,
    ) -> Dict:
        if not self._ensure_login():
            return {"code": 401, "message": "未登录或登录失败", "data": None}
        try:
            to_parent = int(to_pdir_fid or 0)
        except Exception:
            to_parent = 0

        before_items = self.snapshot_dest_dir_items(str(to_parent), max_items=1000) if file_names else {}
        created_top_fids: List[str] = []
        if self._debug:
            logger.debug(
                f"[123pan] save_file start: share_key={pwd_id} items={len(fid_list)} to_pdir_fid={to_pdir_fid}"
            )
        for fid, token_str in zip(fid_list, fid_token_list):
            try:
                token = json.loads(token_str) if token_str else {}
            except Exception:
                token = {}
            share_file_id = int(token.get("file_id") or fid or 0)
            share_type = int(token.get("type", 0))
            share_is_dir = share_type == 1
            share_file_name = token.get("file_name") or ""
            share_etag = token.get("etag") or ""
            share_size = int(token.get("size") or 0)
            if not share_file_name:
                continue

            try:
                self._save_share_tree(
                    share_key=pwd_id,
                    share_pwd=stoken,
                    share_file_id=share_file_id,
                    share_file_name=share_file_name,
                    share_is_dir=share_is_dir,
                    share_etag=share_etag,
                    share_size=share_size,
                    to_parent_fid=to_parent,
                    created_top_fids=created_top_fids,
                )
            except Exception as e:
                if created_top_fids:
                    self._invalidate_resolve_dir_cache()
                return {"code": 500, "message": str(e), "data": None}

            time.sleep(random.uniform(0.05, 0.15))

        if file_names:
            matched_count = sum(1 for fid in created_top_fids if str(fid or "").strip())
            if len(created_top_fids) != len(file_names) or matched_count < len(file_names):
                aligned = self.align_saved_fids_from_dir(
                    str(to_parent),
                    file_names,
                    before_items=before_items,
                    max_items=1000,
                    timeout_seconds=15,
                    interval_seconds=0.5,
                    accept_partial_best=True,
                )
                if sum(1 for fid in aligned if str(fid or "").strip()) >= matched_count:
                    created_top_fids = aligned

        self._invalidate_resolve_dir_cache()
        if self._debug:
            logger.debug(f"[123pan] save_file done: created={len(created_top_fids)}")
        return {"code": 0, "message": "ok", "data": {"_sync": True, "save_as_top_fids": created_top_fids}}

    def query_task(self, task_id: str) -> Dict:
        return {"code": 0, "message": "ok", "data": {"save_as": {"save_as_top_fids": []}}}

    def get_fids(self, file_paths: List[str]) -> List[Dict]:
        if not self._has_openapi_credentials() and not self._ensure_login():
            return []
        results: List[Dict] = []
        for p in file_paths:
            p = re.sub(r"/{2,}", "/", f"/{p}".strip())
            if p in ("/", ""):
                results.append({"file_path": "/", "fid": "0"})
                continue
            if p in self.savepath_fid:
                results.append({"file_path": p, "fid": self.savepath_fid[p]})
                continue
            parts = [x for x in p.split("/") if x]
            current_fid = 0
            current_path = ""
            ok = True
            for part_idx, name in enumerate(parts):
                is_last = part_idx == len(parts) - 1
                current_path = f"{current_path}/{name}" if current_path else f"/{name}"
                cached = self.savepath_fid.get(current_path)
                if cached:
                    try:
                        current_fid = int(cached)
                        continue
                    except Exception as exc:
                        logger.debug("[123pan] parse cached fid failed path=%s err=%s", current_path, exc)
                children = self.ls_dir(str(current_fid), max_items=2000)
                if children.get("code") != 0:
                    ok = False
                    break
                found = None
                for it in children.get("data", {}).get("list", []):
                    if it.get("file_name") != name:
                        continue
                    if it.get("dir"):
                        found = it
                        break
                    if is_last and found is None:
                        found = it
                if not found:
                    ok = False
                    break
                current_fid = int(found["fid"])
                if found.get("dir"):
                    self.savepath_fid[current_path] = str(current_fid)
            if ok:
                results.append({"file_path": p, "fid": str(current_fid)})
        return results
