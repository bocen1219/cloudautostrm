"""预览分享快速通道（Hermes 自用补丁）。

仅保留无缓存的加速：139 等适配器实现 ``build_preview_stoken`` 时，预览链路直接
在本地构造 stoken，跳过只为校验链接而发起的 ``get_stoken`` 请求。
不缓存分享目录详情，也不缓存目标目录列表，保证每次预览都读实时数据。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


def preview_share_stoken(adapter: Any, pwd_id: str, passcode: str = "") -> str:
    """返回预览用 stoken；适配器支持本地构造时跳过 get_stoken，其余回退。"""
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
