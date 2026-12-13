# -*- coding: utf-8 -*-
"""OpenList 路径安全规范化、严格挂载白名单匹配与 URL 防回环校验（纯函数模块）。"""
from __future__ import annotations

import ipaddress
import json
import logging
from typing import Any, Sequence
from urllib.parse import unquote, urlparse

from app.extensions.plugins.openlist import validate_openlist_outbound_url

logger = logging.getLogger(__name__)

_SELF_LOOP_FIRST_SEGS = frozenset({"dav", "dl2", "api"})


def _has_bad_chars(raw: str) -> bool:
    return "\\" in raw or "\x00" in raw or any(ord(ch) < 32 or ord(ch) == 127 for ch in raw)


def _sanitize_openlist_path(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    cur = text
    for _ in range(4):
        if _has_bad_chars(cur) or any(seg in ("..", ".") for seg in cur.split("/")):
            return None
        decoded = unquote(cur)
        if decoded == cur:
            break
        cur = decoded
    if _has_bad_chars(cur) or any(seg in ("..", ".") for seg in cur.split("/")):
        return None
    segs = [seg for seg in text.split("/") if seg]
    return "/" if not segs else "/" + "/".join(segs)


def parse_raw_whitelist(raw: Any) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return []
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    return [str(x).strip() for x in parsed if str(x or "").strip()]
            except Exception as exc:
                logger.debug("parse_raw_whitelist json fallback: %s", exc)
        return [p.strip() for p in s.replace("\r", "\n").replace(",", "\n").split("\n") if p.strip()]
    if isinstance(raw, (list, tuple, set)):
        return [str(x).strip() for x in raw if str(x or "").strip()]
    raise ValueError("mount_whitelist 必须为路径列表或换行分隔字符串")


def normalize_openlist_whitelist(raw: Any, *, allow_root_scan: bool = False) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in parse_raw_whitelist(raw):
        norm = _sanitize_openlist_path(item)
        if norm is None:
            raise ValueError(f"非法白名单路径: {item!r}")
        if norm not in seen:
            seen.add(norm)
            cleaned.append(norm)
    if "/" in cleaned:
        if len(cleaned) > 1:
            raise ValueError("白名单中禁止同时混入根目录 '/' 与其他路径")
        if not allow_root_scan:
            raise ValueError("禁止在白名单中配置根目录 '/'，如需全根扫描请显式开启 allow_root_scan")
    return cleaned


def validate_and_match_openlist_whitelist(
    path: str,
    whitelist: Sequence[str] | str | None,
    *,
    for_listing: bool = False,
    allow_root_scan: bool = False,
) -> tuple[bool, str]:
    """INV-60: 纯函数白名单校验——解码前后双重防穿越、精确段边界匹配、支持多层祖先导航。"""
    norm_path = _sanitize_openlist_path(path)
    if norm_path is None:
        return False, "invalid_path"
    try:
        entries = normalize_openlist_whitelist(whitelist, allow_root_scan=allow_root_scan)
    except ValueError as exc:
        return False, f"invalid_whitelist:{exc}"
    if not entries:
        return (True, "root_scan") if allow_root_scan else (False, "empty_whitelist")
    if entries == ["/"]:
        return True, "root_scan"
    p_segs = [seg for seg in norm_path.split("/") if seg]
    is_ancestor = False
    for entry in entries:
        e_segs = [seg for seg in entry.split("/") if seg]
        if len(p_segs) >= len(e_segs) and p_segs[: len(e_segs)] == e_segs:
            return True, ("exact" if len(p_segs) == len(e_segs) else "descendant")
        if for_listing and len(p_segs) < len(e_segs) and e_segs[: len(p_segs)] == p_segs:
            is_ancestor = True
    return (True, "ancestor") if is_ancestor else (False, "outside_whitelist")


def openlist_ancestor_children(path: str, whitelist: Sequence[str]) -> list[str]:
    p_segs = [seg for seg in (_sanitize_openlist_path(path) or "/").split("/") if seg]
    return sorted({
        e_segs[len(p_segs)]
        for entry in whitelist
        for e_segs in ([seg for seg in entry.split("/") if seg],)
        if len(p_segs) < len(e_segs) and e_segs[: len(p_segs)] == p_segs
    })


def is_local_or_private_host(hostname: str) -> bool:
    host = str(hostname or "").strip().lower().strip("[]")
    if not host:
        return False
    if host in {"localhost", "host.docker.internal"} or host.endswith(".local"):
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError as exc:
        logger.debug("openlist hostname is not literal ip host=%s: %s", host, exc)
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return bool(ip.is_private or ip.is_loopback or ip.is_link_local)


def validate_openlist_service_url(raw_url: str, *, is_raw_download: bool = False) -> str:
    safe_url = validate_openlist_outbound_url(str(raw_url or "").strip())
    parsed = urlparse(safe_url)
    first_seg = next((seg.lower() for seg in (parsed.path or "").split("/") if seg), "")
    if first_seg in _SELF_LOOP_FIRST_SEGS:
        if not is_raw_download or first_seg in {"dav", "dl2"} or is_local_or_private_host(parsed.hostname or ""):
            raise ValueError(f"安全限制：禁止指向本实例保留路径 /{first_seg} 以防止自挂载递归回环")
    return safe_url if is_raw_download else safe_url.rstrip("/")
