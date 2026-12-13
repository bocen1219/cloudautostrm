"""v3.3.0 WP-2.1: TMDB Episode Groups 薄路由（零 Depends(get_db) 跨外网 I/O，守棘轮）。"""

from __future__ import annotations

import asyncio
from typing import Any

from fastapi import APIRouter, Depends, Path as FastAPIPath
import requests

from app.core.deps import require_permissions_scoped
from app.core.net_safety import scrub_sensitive_text
from app.core.permissions import TASK_READ
from app.db.session import session_scope
from app.services.monitor_organize.episode_groups import (
    _read_tmdb_key_and_lang,
    _resolve_engine_id,
    fetch_tv_episode_groups_with_key,
)

router = APIRouter()


def _fetch_episode_groups_scoped(tmdb_id: int) -> dict[str, Any]:
    with session_scope() as db:
        configured, api_key, language = _read_tmdb_key_and_lang(db)
        engine_id = _resolve_engine_id(db)
    if not configured or not api_key:
        return {"tmdb_id": int(tmdb_id), "configured": False, "groups": []}
    try:
        groups = fetch_tv_episode_groups_with_key(
            engine_id=engine_id,
            tmdb_id=int(tmdb_id),
            api_key=api_key,
            language=language,
        )
    except (requests.RequestException, RuntimeError, OSError) as exc:
        return {
            "tmdb_id": int(tmdb_id),
            "configured": True,
            "groups": [],
            "error": scrub_sensitive_text(str(exc), max_len=160) or "TMDB 剧集组查询失败",
        }
    return {"tmdb_id": int(tmdb_id), "configured": True, "groups": groups}


@router.get(
    "/tmdb/tv/{tmdb_id}/episode-groups",
    dependencies=[Depends(require_permissions_scoped(TASK_READ))],
)
async def get_tmdb_tv_episode_groups(
    tmdb_id: int = FastAPIPath(..., ge=1),
) -> dict[str, Any]:
    return await asyncio.to_thread(_fetch_episode_groups_scoped, int(tmdb_id))
