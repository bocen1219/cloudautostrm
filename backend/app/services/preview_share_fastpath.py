"""预览分享快速通道（Hermes 自用补丁）。

1. 云盘适配器若实现 ``build_preview_stoken``（如 139 / 115 的 stoken 可在本地构造），
   预览链路直接使用本地 stoken，跳过只为校验链接而发起的 ``get_stoken`` 请求。
2. 分享目录详情做 60 秒短 TTL 缓存，连续点击预览 / 重复打开同一分享时不再重复请求分享接口。
   仅作用于预览服务，不影响追剧任务执行和正式转存链路。
"""
from __future__ import annotations

import logging
import threading
import time
from typing import Any

logger = logging.getLogger(__name__)

_PREVIEW_DETAIL_TTL_SECONDS = 60.0
_PREVIEW_DETAIL_CACHE_MAX_ENTRIES = 256
_PREVIEW_DETAIL_CACHE: dict[tuple[str, str, str, str], tuple[float, dict[str, Any]]] = {}
_PREVIEW_DETAIL_CACHE_LOCK = threading.Lock()


def clear_preview_share_cache() -> None:
    with _PREVIEW_DETAIL_CACHE_LOCK:
        _PREVIEW_DETAIL_CACHE.clear()


def preview_share_stoken(adapter: Any, pwd_id: str, passcode: str = "") -> str:
    """返回预览用 stoken；139/115 由适配器本地构造，其余网盘回退 get_stoken。"""
    builder = getattr(adapter, "build_preview_stoken", None)
    if callable(builder):
        try:
            token = builder(pwd_id, passcode or "")
        except Exception as exc:  # pragma: no cover - 防御性日志
            logger.debug("build_preview_stoken failed pwd_id=%s: %s", pwd_id, exc)
            token = None
        if token:
            return str(token)
    token_response = adapter.get_stoken(pwd_id, passcode or "")
    stoken = ((token_response or {}).get("data") or {}).get("stoken")
    if not stoken:
        from app.core.errors import bad_request

        raise bad_request(
            "TASK_SHARE_TOKEN_FAILED",
            str((token_response or {}).get("message") or "获取分享 token 失败"),
        )
    return str(stoken)


def preview_share_detail(
    adapter: Any,
    *,
    drive_type: str,
    pwd_id: str,
    passcode: str,
    stoken: str,
    pdir_fid: str = "",
) -> dict[str, Any]:
    """带 60 秒缓存的分享目录详情；错误响应向上抛 TASK_SHARE_TOKEN_FAILED。"""
    key = (
        str(drive_type or ""),
        str(pwd_id or ""),
        str(passcode or ""),
        str(pdir_fid or ""),
    )
    now = time.monotonic()
    with _PREVIEW_DETAIL_CACHE_LOCK:
        hit = _PREVIEW_DETAIL_CACHE.get(key)
        if hit is not None and hit[0] > now:
            return hit[1]

    detail = adapter.get_detail(pwd_id, stoken, pdir_fid or "")
    detail = detail if isinstance(detail, dict) else {}
    data = detail.get("data") if isinstance(detail.get("data"), dict) else {}
    raw_items = (data.get("list") if isinstance(data, dict) else None) or []
    code = detail.get("code")
    code_ok = code is None or str(code).strip() in ("", "0", "200")
    if not code_ok and not raw_items:
        from app.core.errors import bad_request

        raise bad_request("TASK_SHARE_TOKEN_FAILED", str(detail.get("message") or "获取分享目录失败"))

    expires_at = now + _PREVIEW_DETAIL_TTL_SECONDS
    with _PREVIEW_DETAIL_CACHE_LOCK:
        if len(_PREVIEW_DETAIL_CACHE) >= _PREVIEW_DETAIL_CACHE_MAX_ENTRIES:
            for stale_key, (exp, _val) in list(_PREVIEW_DETAIL_CACHE.items()):
                if exp <= now:
                    _PREVIEW_DETAIL_CACHE.pop(stale_key, None)
            if len(_PREVIEW_DETAIL_CACHE) >= _PREVIEW_DETAIL_CACHE_MAX_ENTRIES:
                _PREVIEW_DETAIL_CACHE.pop(next(iter(_PREVIEW_DETAIL_CACHE)), None)
        _PREVIEW_DETAIL_CACHE[key] = (expires_at, detail)
    return detail
