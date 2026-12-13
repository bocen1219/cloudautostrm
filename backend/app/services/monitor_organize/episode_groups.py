"""v3.3.0 WP-2.1: TMDB Episode Group（剧集组）服务端拉取、缓存与标准季结构转换。

复用 tmdb_cache 出站代理、接入 outbound_probe_coordinator，并提供测试缓存重置函数。
"""

from __future__ import annotations

import logging
import re
import threading
from typing import Any

from cachetools import TTLCache
import requests
from sqlalchemy.orm import Session

from app.core.outbound import build_proxies
from app.services.outbound_probe_coordinator import outbound_probe_coordinator

logger = logging.getLogger(__name__)

TMDB_API_BASE = "https://api.themoviedb.org/3"
VALID_EPISODE_GROUP_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

_CACHE_LOCK = threading.Lock()
_GROUPS_LIST_CACHE: TTLCache[tuple[str, int], list[dict[str, Any]]] = TTLCache(maxsize=512, ttl=6 * 3600)
_GROUP_SEASONS_CACHE: TTLCache[tuple[str, str], list[dict[str, Any]]] = TTLCache(maxsize=512, ttl=24 * 3600)


def is_valid_episode_group_id(group_id: str | None) -> bool:
    s = str(group_id or "").strip()
    return bool(s and VALID_EPISODE_GROUP_ID_RE.fullmatch(s))


def clear_episode_group_cache_for_tests() -> None:
    with _CACHE_LOCK:
        _GROUPS_LIST_CACHE.clear()
        _GROUP_SEASONS_CACHE.clear()


def _resolve_engine_id(db: Session | None) -> str:
    if db is None:
        return "none"
    try:
        bind = db.get_bind()
        return str(getattr(bind, "url", id(bind)))
    except Exception:
        return "default"


def _read_tmdb_key_and_lang(db: Session) -> tuple[bool, str, str]:
    from app.services.tmdb_cache import _get_runtime_tmdb_config

    configured, api_key, language, _poster_lang = _get_runtime_tmdb_config(db)
    return configured, api_key, language or "zh-CN"


def _tmdb_get_json(path: str, *, api_key: str, language: str) -> dict[str, Any]:
    url = f"{TMDB_API_BASE}{path}"
    proxies = build_proxies("tmdb", target_url=url)
    resp = requests.get(
        url,
        params={"api_key": api_key, "language": language},
        proxies=proxies,
        timeout=(8, 15),
        allow_redirects=False,
    )
    if resp.status_code == 404:
        return {}
    if resp.status_code >= 400:
        err = RuntimeError(f"TMDB 上游返回 HTTP {resp.status_code}（{path}）")
        setattr(err, "status_code", int(resp.status_code))
        ra = resp.headers.get("Retry-After")
        if ra:
            try:
                setattr(err, "retry_after_seconds", float(ra))
            except (TypeError, ValueError) as exc:
                logger.debug("ignore invalid Retry-After header %r: %s", ra, exc)
        raise err
    data = resp.json()
    return data if isinstance(data, dict) else {}


def fetch_tv_episode_groups_with_key(
    *,
    engine_id: str,
    tmdb_id: int,
    api_key: str,
    language: str = "zh-CN",
) -> list[dict[str, Any]]:
    tid = int(tmdb_id)
    if tid <= 0 or not api_key:
        return []
    ck = (engine_id, tid)
    with _CACHE_LOCK:
        hit = _GROUPS_LIST_CACHE.get(ck)
    if hit is not None:
        return [dict(x) for x in hit]

    def _call() -> list[dict[str, Any]]:
        body = _tmdb_get_json(f"/tv/{tid}/episode_groups", api_key=api_key, language=language)
        raw_list = body.get("results") or []
        out: list[dict[str, Any]] = []
        for g in raw_list:
            if not isinstance(g, dict):
                continue
            gid = str(g.get("id") or "").strip()
            if not is_valid_episode_group_id(gid):
                continue
            out.append(
                {
                    "id": gid,
                    "name": str(g.get("name") or "").strip(),
                    "type": int(g.get("type") or 0),
                    "episode_count": int(g.get("episode_count") or 0),
                    "group_count": int(g.get("group_count") or 0),
                    "description": str(g.get("description") or "").strip(),
                }
            )
        return out

    items = outbound_probe_coordinator.execute(
        domain="tmdb_episode_groups",
        source_key="tmdb",
        request_key=f"tv_groups:{tid}:{language}",
        single_flight=True,
        fn=_call,
    )
    with _CACHE_LOCK:
        _GROUPS_LIST_CACHE[ck] = [dict(x) for x in items]
    return items


def fetch_tv_episode_groups(db: Session, *, tmdb_id: int) -> list[dict[str, Any]]:
    """查询指定 TMDB TV 剧集的全部 Episode Groups（6h TTL 缓存）。"""
    configured, api_key, language = _read_tmdb_key_and_lang(db)
    if not configured or not api_key:
        return []
    return fetch_tv_episode_groups_with_key(
        engine_id=_resolve_engine_id(db),
        tmdb_id=int(tmdb_id),
        api_key=api_key,
        language=language,
    )


def convert_episode_group_payload_to_seasons(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """将 TMDB `/3/tv/episode_group/{group_id}` 响应转为标准 `seasons_full` 结构（`season_number = group.order`）。"""
    raw_groups = payload.get("groups") or []
    if not isinstance(raw_groups, list):
        return []
    sorted_groups = sorted(
        (g for g in raw_groups if isinstance(g, dict)),
        key=lambda g: int(g.get("order") or 0),
    )
    seasons: list[dict[str, Any]] = []
    for idx, grp in enumerate(sorted_groups, start=1):
        order_raw = grp.get("order")
        season_num = int(order_raw) if (isinstance(order_raw, int) and order_raw >= 1) else idx
        raw_eps = grp.get("episodes") if isinstance(grp.get("episodes"), list) else []
        norm_eps: list[dict[str, Any]] = []
        for ep_idx, ep in enumerate(raw_eps, start=1):
            if not isinstance(ep, dict):
                continue
            ep_order = ep.get("order")
            ep_num = (int(ep_order) + 1) if isinstance(ep_order, int) and ep_order >= 0 else ep_idx
            norm_eps.append(
                {
                    "episode_number": ep_num,
                    "season_number": season_num,
                    "name": str(ep.get("name") or "").strip(),
                    "air_date": str(ep.get("air_date") or "").strip(),
                    "original_season_number": ep.get("season_number"),
                    "original_episode_number": ep.get("episode_number"),
                }
            )
        if not norm_eps:
            continue
        seasons.append(
            {
                "season_number": season_num,
                "name": str(grp.get("name") or f"Season {season_num}").strip(),
                "episode_count": len(norm_eps),
                "air_date": norm_eps[0].get("air_date") or "",
                "episodes": norm_eps,
            }
        )
    return seasons


def fetch_tv_episode_group_seasons(db: Session, *, group_id: str) -> list[dict[str, Any]] | None:
    """拉取单个 TMDB Episode Group 并转为标准 `seasons_full`（24h TTL 缓存，严格校验 ID 防路径注入）。"""
    gid = str(group_id or "").strip()
    if not is_valid_episode_group_id(gid):
        raise ValueError(f"非法 TMDB episode_group_id：{gid!r}")
    configured, api_key, language = _read_tmdb_key_and_lang(db)
    if not configured or not api_key:
        return None
    ck = (_resolve_engine_id(db), gid)
    with _CACHE_LOCK:
        hit = _GROUP_SEASONS_CACHE.get(ck)
    if hit is not None:
        return [dict(x) for x in hit]

    def _call() -> list[dict[str, Any]]:
        body = _tmdb_get_json(f"/tv/episode_group/{gid}", api_key=api_key, language=language)
        return convert_episode_group_payload_to_seasons(body)

    seasons = outbound_probe_coordinator.execute(
        domain="tmdb_episode_groups",
        source_key="tmdb",
        request_key=f"ep_group:{gid}:{language}",
        single_flight=True,
        fn=_call,
    )
    if seasons:
        with _CACHE_LOCK:
            _GROUP_SEASONS_CACHE[ck] = [dict(x) for x in seasons]
        return seasons
    return None
