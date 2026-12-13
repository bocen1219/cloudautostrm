# -*- coding: utf-8 -*-
"""光鸭云盘协议辅助函数（JSON 载荷提取、严格空目录判定、手机号 E.164 规范化与错误解析）。"""

from __future__ import annotations

import re
from hashlib import md5
from secrets import token_hex
from typing import Any

import requests


def generate_did() -> str:
    return md5(token_hex(16).encode("utf-8")).hexdigest()


def generate_traceparent() -> str:
    return f"00-{token_hex(16)}-{token_hex(8)}-01"


def _deep_get(payload: Any, *keys: str) -> Any:
    if not isinstance(payload, dict):
        return None
    for key in keys:
        if key in payload and payload.get(key) is not None:
            return payload.get(key)
    return None


def _extract_message(payload: Any, default: str = "") -> str:
    if isinstance(payload, dict):
        for key in ("message", "msg", "errorMessage", "error_message", "detail"):
            value = payload.get(key)
            if value is not None and str(value).strip():
                return str(value).strip()
    return default


def _extract_data(payload: Any) -> Any:
    if isinstance(payload, dict) and "data" in payload:
        return payload.get("data")
    return payload


def _extract_items(payload: Any) -> list[dict[str, Any]]:
    data = _extract_data(payload)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    for key in ("list", "items", "records", "rows", "fileList", "file_list", "files", "resList", "res_list"):
        value = data.get(key)
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    for key in ("list", "items", "records", "rows", "fileList", "file_list", "resList", "res_list"):
        value = payload.get(key) if isinstance(payload, dict) else None
        if isinstance(value, list):
            return [item for item in value if isinstance(item, dict)]
    return []


def _to_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return bool(value)
    return str(value or "").strip().lower() in {"1", "true", "yes", "y", "folder", "dir", "directory"}


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _clean_text(value: Any) -> str:
    return str(value or "").strip()


def _normalize_phone_e164(phone: str) -> str:
    """对齐 OpenList guangyapan 协议：大陆 11 位手机号规范为 '+86 1xxxxxxxxxx'。"""
    raw = _clean_text(phone).replace(" ", "")
    if not raw:
        return ""
    if raw.startswith("+"):
        return f"+86 {raw[3:]}" if (raw.startswith("+86") and len(raw) > 3) else raw
    digits = re.sub(r"\D+", "", raw)
    if digits.startswith("86") and len(digits) > 11:
        digits = digits[2:]
    return f"+86 {digits}" if len(digits) == 11 else _clean_text(phone)


def _parse_account_json(response: requests.Response, fallback: str) -> dict[str, Any]:
    """解析光鸭 account 接口 JSON，4xx/5xx 或显式 error 时抛中文可读 RuntimeError 而非裸 HTTPError。"""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    if response.status_code >= 400 or (isinstance(payload, dict) and payload.get("error")):
        err_msg = ""
        if isinstance(payload, dict):
            err_msg = _clean_text(
                payload.get("error_description") or payload.get("message") or payload.get("msg") or payload.get("error")
            )
        raise RuntimeError(f"光鸭云盘：{err_msg or _clean_text((response.text or '')[:180]) or f'HTTP {response.status_code}'}")
    if not isinstance(payload, dict):
        raise RuntimeError(fallback)
    return payload


def _has_explicit_failure(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return False
    for key in ("code", "status", "result"):
        if key not in payload:
            continue
        value = payload.get(key)
        if key == "result" and isinstance(value, (dict, list)):
            continue
        if isinstance(value, bool):
            if value is False:
                return True
            continue
        if isinstance(value, (int, float)):
            if int(value) not in (0, 200):
                return True
            continue
        text = str(value or "").strip().lower()
        if text and text not in {"0", "200", "ok", "success", "true"}:
            return True
    return False


def _is_success(payload: Any) -> bool:
    if not isinstance(payload, dict):
        return bool(payload)
    if _has_explicit_failure(payload):
        return False
    if payload.get("success") is False or payload.get("ok") is False:
        return False
    scalar_status_keys = [
        k
        for k in ("code", "status", "result")
        if k in payload and not (k == "result" and isinstance(payload.get(k), (dict, list)))
    ]
    if scalar_status_keys:
        for key in scalar_status_keys:
            value = payload.get(key)
            if isinstance(value, bool):
                if value is True:
                    continue
                return False
            if isinstance(value, (int, float)) and int(value) in (0, 200):
                continue
            if str(value or "").strip().lower() in {"0", "200", "ok", "success", "true"}:
                continue
            return False
        return True
    if payload.get("success") is True or payload.get("ok") is True:
        return True
    for key in ("msg", "message"):
        value = payload.get(key)
        if str(value or "").strip().lower() in {"success", "ok"}:
            return True
    if (
        ("data" in payload and payload.get("data") is not None)
        or isinstance(payload.get("result"), (dict, list))
    ) and not _extract_message(payload):
        return True
    return False


def _payload_summary(payload: Any) -> str:
    if not isinstance(payload, dict):
        return str(type(payload).__name__)
    data = _extract_data(payload)
    data_keys = list(data.keys())[:8] if isinstance(data, dict) else []
    return (
        f"keys={list(payload.keys())[:8]} "
        f"data_type={type(data).__name__} "
        f"data_keys={data_keys} "
        f"message={_extract_message(payload)[:80]}"
    )


def _extract_items_strict(payload: Any) -> list[dict[str, Any]]:
    """严格提取光鸭列表字段：缺有效 list 键或 data 为非预期类型时抛 ProtocolDriftError，不伪装空目录（空分页 omitempty 除外）。"""
    from app.extensions.runtime.drive_op import ProtocolDriftError

    data = _extract_data(payload)
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        for key in ("list", "items", "records", "rows", "fileList", "file_list", "files", "resList", "res_list"):
            if key in data:
                value = data.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
                raise ProtocolDriftError(
                    f"光鸭云盘列目录 data.{key} 类型非 list",
                    drive_type="guangya",
                    reason="invalid_items_type",
                )
        total_raw = _deep_get(data, "total", "totalCount", "count")
        has_more_raw = _deep_get(data, "hasMore", "hasNext", "more")
        if (total_raw is not None and _to_int(total_raw, -1) == 0) or (
            has_more_raw is False and any(k in data for k in ("page", "pageSize", "pageNo", "pageNum"))
        ):
            return []
        if len(data) == 0 and isinstance(payload, dict) and not _has_explicit_failure(payload):
            code_val = payload.get("code")
            msg_val = str(payload.get("msg") or payload.get("message") or "").strip().lower()
            if (code_val is not None and str(code_val).strip() in {"0", "200"}) or msg_val in {"success", "ok"}:
                return []
    if isinstance(payload, dict):
        for key in ("list", "items", "records", "rows", "fileList", "file_list", "resList", "res_list"):
            if key in payload:
                value = payload.get(key)
                if isinstance(value, list):
                    return [item for item in value if isinstance(item, dict)]
                raise ProtocolDriftError(
                    f"光鸭云盘列目录 {key} 类型非 list",
                    drive_type="guangya",
                    reason="invalid_items_type",
                )
    raise ProtocolDriftError(
        f"光鸭云盘列目录响应缺少 list/items/records/rows/fileList/files 列表字段（{_payload_summary(payload)}）",
        drive_type="guangya",
        reason="missing_items",
    )
