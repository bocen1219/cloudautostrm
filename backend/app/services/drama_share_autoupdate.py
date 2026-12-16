from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.deadline import remaining_seconds, run_with_deadline
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.extensions.runtime.guessit_fallback import guessit_title_episode_numbers
from app.models.drive_account import DriveAccount
from app.schemas.task_browse import SharePreviewBatchIn, SharePreviewBatchItemOut
from app.services.drama_content_guard import (
    estimate_expected_aired_episodes,
    evaluate_share_content_mismatch,
    resolve_dynamic_initial_min_files,
)
from app.services.library_episode_dedup import extract_episode_signature
from app.services.outbound_probe_coordinator import outbound_probe_coordinator
from app.services.resource_search import ensure_default_sources, fetch_task_suggestions
from app.services.resource_share_identity import (
    adjust_multi_season_title_progress,
    build_season_aware_search_queries,
    derive_target_season_for_task,
    extract_explicit_target_season,
    extract_max_tmdb_season,
    is_foreign_explicit_season_candidate,
    resolve_explicit_season_candidate_progress,
)
from app.services.savepath_reanchor import reanchor_task_savepath_for_drive
from app.services.share_preview_batch import preview_share_batch
from app.services.task_share_links import replace_active_link
from app.services.title_match import extract_progress, share_identity_conflicts, title_matches_names
from app.services.drama_update_progress import resolve_saved_task_progress
from app.services.title_vector_match import is_vector_fallback_enabled, vector_recall
from app.services.tmdb_cache import get_tmdb_detail_cached

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class _TMDBContext:
    names: list[str]
    detail: dict[str, Any] | None


@dataclass(slots=True)
class _ResolvedCandidate:
    shareurl: str
    taskname: str
    datetime_value: str
    preview: SharePreviewBatchItemOut
    season: int
    episode: int
    size: int


@dataclass(slots=True)
class _PreparedSuggestion:
    suggestion: dict[str, Any]
    shareurl: str
    taskname: str
    datetime_value: str
    season: int | None
    episode: int | None


def _task_extra(task: Any) -> dict[str, Any]:
    raw = getattr(task, "extra_json", None)
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except Exception as exc:
        logger.debug("parse json object failed: %s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def _dedupe_preserve_order(values: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for raw in values:
        value = str(raw or "").strip()
        if not value or value in seen:
            continue
        seen.add(value)
        out.append(value)
    return out


def _is_auto_update_enabled(task: Any) -> bool:
    extra = _task_extra(task)
    if bool(extra.get("auto_update_115_shareurl")):
        return True
    auto_search = extra.get("auto_search")
    if isinstance(auto_search, dict) and bool(auto_search.get("enabled")):
        return True
    return False


def _get_auto_search_cfg(task: Any) -> dict[str, Any]:
    extra = _task_extra(task)
    raw = extra.get("auto_search")
    if isinstance(raw, dict):
        return raw
    return {}


def _pick_drive_type(db: Session, task: Any) -> str | None:
    account_name = str(getattr(task, "account_name", "") or "").strip()
    if account_name:
        row = db.execute(select(DriveAccount.drive_type).where(DriveAccount.name == account_name)).scalars().first()
        if row:
            dt = str(row or "").strip()
            return dt or None
    detected = AdapterRegistry.detect_drive_type(str(getattr(task, "shareurl", "") or ""))
    return str(detected or "").strip() or None


def _list_enabled_drive_types(db: Session) -> list[str]:
    """F-064 / F-073: 当未指定账号与 preferred_drives 时，按账号优先级收集所有可用网盘类型。"""
    rows = (
        db.execute(
            select(DriveAccount.drive_type)
            .where(DriveAccount.enabled.is_(True))
            .order_by(DriveAccount.priority.asc(), DriveAccount.is_default.desc(), DriveAccount.id.asc())
        )
        .scalars()
        .all()
    )
    out: list[str] = []
    for raw in rows:
        dt = str(raw or "").strip().lower()
        if dt and dt not in out:
            out.append(dt)
    return out


def is_115_auto_update_task(db: Session, task: Any, *, respect_toggle: bool = True) -> bool:
    """兼容旧名称，同时支持 F-064/F-073 全网盘追剧自动搜源（extra.auto_search.enabled）。"""
    if str(getattr(task, "task_type", "") or "") != "drama":
        return False
    auto_search = _get_auto_search_cfg(task)
    is_generic_auto = bool(auto_search.get("enabled"))
    drive_type = _pick_drive_type(db, task)
    if not is_generic_auto:
        if drive_type != "115":
            return False
        if respect_toggle and not bool(_task_extra(task).get("auto_update_115_shareurl")):
            return False
        if str(getattr(task, "tmdb_media_type", "") or "").strip().lower() != "tv":
            return False
        try:
            return int(getattr(task, "tmdb_id", 0) or 0) > 0
        except Exception as exc:
            logger.debug("check task tmdb_id failed: %s", exc)
            return False
    # F-064 / F-073: 全网盘任务级自动搜源（未指定账号/驱动时自动回落到全部已启用账号驱动）
    if drive_type or (auto_search.get("preferred_drives") or []):
        return True
    return bool(_list_enabled_drive_types(db))


def _load_tmdb_context(db: Session, task: Any) -> _TMDBContext | None:
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except Exception as exc:
        logger.debug("parse task tmdb_id failed: %s", exc)
        return None
    if tmdb_id <= 0:
        return None
    raw_mt = str(getattr(task, "tmdb_media_type", "") or "").strip().lower()
    eff_mt = "movie" if raw_mt == "movie" else "tv"
    configured, detail, _update_weekdays, _episode_weekdays, _row = get_tmdb_detail_cached(
        db,
        media_type=eff_mt,
        tmdb_id=tmdb_id,
    )
    if not configured or not isinstance(detail, dict):
        return None
    if eff_mt == "movie":
        raw_names = [
            str(detail.get("title") or "").strip(),
            str(detail.get("original_title") or "").strip(),
            str(detail.get("name") or "").strip(),
            str(detail.get("original_name") or "").strip(),
        ]
    else:
        raw_names = [
            str(detail.get("name") or "").strip(),
            str(detail.get("original_name") or "").strip(),
        ]
    names = _dedupe_preserve_order(raw_names)
    if not names:
        return None
    return _TMDBContext(names=names, detail=detail)


def _rewrite_shareurl_with_fid(shareurl: str, fid: str | None) -> str:
    url = str(shareurl or "").strip()
    f = str(fid or "").strip()
    if any(h in url.lower() for h in ("yun.139.com", "caiyun.139.com", "mcloud.139.com")) or ("cloud.189.cn" in url.lower() and ("#/t/" in url or "#/s/" in url)):
        parsed = urlsplit(url)
        if parsed.fragment:
            frag_path, frag_query = (parsed.fragment.split("?", 1) + [""])[:2]
            frag_pairs = [(k, v) for k, v in parse_qsl(frag_query, keep_blank_values=True) if str(k).lower() != "fid"]
            if f and f not in ("0", "root"):
                frag_pairs.append(("fid", f))
            rebuilt_fragment = frag_path if not frag_pairs else f"{frag_path}?{urlencode(frag_pairs)}"
            return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, parsed.query, rebuilt_fragment)).strip()
        query_pairs = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if str(k).lower() != "fid"]
        if f and f not in ("0", "root"):
            query_pairs.append(("fid", f))
        return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, urlencode(query_pairs), parsed.fragment)).strip()
    if not f or f == "0":
        return url.split("#")[0].strip()
    if f in url:
        return url
    return f"{url.split('#')[0].strip()}#/list/share/{f}"


def _extract_season_episode_from_title(title: str) -> tuple[int | None, int | None]:
    return extract_progress(str(title or ""))


def _resolve_title_progress(title: str, *, tv_seasons: list[dict[str, Any]] | None = None) -> tuple[int | None, int | None]:
    season, episode = _extract_season_episode_from_title(title)
    if season is not None and episode is not None:
        return season, episode
    guessed_season, guessed_episode = guessit_title_episode_numbers(
        title,
        tv_seasons=tv_seasons,
        trace_tag="shareurl_autoupdate",
    )
    if guessed_season is not None or guessed_episode is not None:
        return guessed_season, guessed_episode
    return season, episode


def _title_matches_tmdb_names(title: str, names: list[str]) -> bool:
    return title_matches_names(str(title or ""), names)


def _preview_by_shareurl(
    db: Session,
    shareurls: list[str],
    *,
    on_progress: Any = None,
    max_workers: int = 6,
    per_item_timeout_s: float = 5.0,
    total_budget_s: float | None = 45.0,
) -> tuple[dict[str, SharePreviewBatchItemOut], bool]:
    if not shareurls:
        return {}, False
    out, changed = preview_share_batch(
        db,
        SharePreviewBatchIn(shareurls=shareurls, account_name=None),
        on_progress=on_progress,
        max_workers=max_workers,
        per_item_timeout_s=per_item_timeout_s,
        total_budget_s=total_budget_s,
    )
    mapping: dict[str, SharePreviewBatchItemOut] = {}
    for row in out.items or []:
        url = str(getattr(row, "shareurl", "") or "").strip()
        if url:
            mapping[url] = row
    return mapping, bool(changed)


def _pick_int(value: Any) -> int | None:
    try:
        number = int(value)
    except Exception as exc:
        logger.debug("parse positive int failed: %s", exc)
        return None
    return number if number > 0 else None


def _pick_datetime_value(value: str | None) -> int:
    text = str(value or "").strip()
    if not text:
        return 0
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return int(datetime.strptime(text, fmt).timestamp())
        except Exception as exc:
            logger.debug("parse timestamp format %s failed: %s", fmt, exc)
            continue
    try:
        return int(datetime.fromisoformat(text).timestamp())
    except Exception as exc:
        logger.debug("parse iso timestamp failed: %s", exc)
        return 0


from app.services.drama_quality_policy import detect_resolution_rank


def _resolve_current_progress(
    current_preview: SharePreviewBatchItemOut | None,
    *,
    global_words: Any = None,
) -> tuple[int | None, int | None]:
    """T4 (R2-111): 优先复用 library_episode_dedup.extract_episode_signature（支持沉浸/加更/抢鲜/上下/第N期）与全局偏移词。"""
    if current_preview is None or getattr(current_preview, "ok", True) is False:
        return None, None
    best_key: tuple[int, int] | None = None
    latest = getattr(current_preview, "latest_video", None)
    names_to_scan: list[str] = []
    if latest is not None and getattr(latest, "name", None):
        names_to_scan.append(str(getattr(latest, "name", "") or ""))
    for sample in (getattr(current_preview, "sample_names", None) or []):
        s_txt = str(sample or "").strip()
        if s_txt and s_txt not in names_to_scan:
            names_to_scan.append(s_txt)

    from app.services.drama_episode_slot import apply_global_ep_offset_to_slot

    for nm in names_to_scan:
        try:
            sig = extract_episode_signature(nm)
            ep = sig.get("episode")
            if ep is not None and int(ep) > 0:
                sn = int(sig["season"]) if sig.get("season") is not None else 1
                if global_words:
                    adj_sn, adj_ep = apply_global_ep_offset_to_slot(nm, "", sn, int(ep), global_words=global_words)
                    sn, ep = int(adj_sn or sn), int(adj_ep or ep)
                key = (sn, int(ep))
                if best_key is None or key > best_key:
                    best_key = key
        except Exception as exc:
            logger.debug("extract_episode_signature failed name=%s err=%s", nm, exc)

    if best_key is not None:
        return best_key

    season = _pick_int(getattr(latest, "season", None))
    episode = _pick_int(getattr(latest, "episode", None))
    return season, episode


def extract_share_quality_metrics(
    preview: SharePreviewBatchItemOut | None,
    *,
    shareurl: str = "",
    fallback_title: str = "",
    season: int | None = None,
    episode: int | None = None,
    updated_ts: int = 0,
) -> dict[str, Any]:
    """T4 (R2-111): 提取单个分享源的多维质量指标，用于多维打分与降级守门。"""
    latest = getattr(preview, "latest_video", None) if preview is not None else None
    latest_name = str(getattr(latest, "name", "") or "") if latest is not None else ""
    sample_names = list(getattr(preview, "sample_names", None) or []) if preview is not None else []
    files = int(getattr(preview, "video_count", None) or 0) if preview is not None else 0
    if files <= 0 and latest is not None:
        files = 1
    total_bytes = int(getattr(preview, "total_bytes", None) or 0) if preview is not None else 0
    max_file_size = int(getattr(preview, "max_file_size", None) or 0) if preview is not None else 0
    latest_size = int(_pick_int(getattr(latest, "size", None)) or 0) if latest is not None else 0
    if max_file_size <= 0:
        max_file_size = latest_size
    if total_bytes <= 0:
        total_bytes = max_file_size

    p_season, p_ep = _resolve_current_progress(preview)
    eff_season = int(season or p_season or 0) if (season or p_season) else None
    eff_ep = int(episode or p_ep or 0) if (episode or p_ep) else None
    max_ep_label = f"S{eff_season:02d}E{eff_ep:02d}" if (eff_season is not None and eff_ep is not None) else None

    res_rank, res_label = detect_resolution_rank(" ".join([fallback_title, latest_name, *sample_names[:5]]))
    return {
        "shareurl": shareurl or (str(getattr(preview, "shareurl", "") or "") if preview is not None else ""),
        "files": files,
        "bytes": total_bytes,
        "max_file_size": max_file_size,
        "season": eff_season,
        "episode": eff_ep,
        "max_ep": max_ep_label,
        "resolution_rank": res_rank,
        "resolution": res_label,
        "updated_ts": int(updated_ts or 0),
    }


def evaluate_share_candidate_upgrade(
    current: dict[str, Any],
    candidate: dict[str, Any],
    *,
    allow_downgrade: bool = False,
    expected_episodes: int | None = None,
    media_type: str = "tv",
) -> tuple[bool, str, dict[str, Any]]:
    """T4 (R2-111): 多维换链守门 —— 覆盖集数 → 容量/单集大小 → 分辨率 → 更新时间。

    返回 `(should_switch, reason, diff)`；命中降级守卫时返回 `(False, "skip_downgrade", diff)`。
    """
    cur_files = int(current.get("files") or 0)
    new_files = int(candidate.get("files") or 0)
    cur_bytes = int(current.get("bytes") or 0)
    new_bytes = int(candidate.get("bytes") or 0)
    cur_single = int(current.get("max_file_size") or 0)
    new_single = int(candidate.get("max_file_size") or 0)
    cur_res = int(current.get("resolution_rank") or 1)
    new_res = int(candidate.get("resolution_rank") or 1)
    cur_se = (
        (int(current["season"]), int(current["episode"]))
        if current.get("season") is not None and current.get("episode") is not None
        else None
    )
    new_se = (
        (int(candidate["season"]), int(candidate["episode"]))
        if candidate.get("season") is not None and candidate.get("episode") is not None
        else None
    )

    diff = {
        "old": {
            "shareurl": current.get("shareurl") or "",
            "files": cur_files,
            "bytes": cur_bytes,
            "max_file_size": cur_single,
            "max_ep": current.get("max_ep"),
            "resolution": current.get("resolution") or "unknown",
        },
        "new": {
            "shareurl": candidate.get("shareurl") or "",
            "files": new_files,
            "bytes": new_bytes,
            "max_file_size": new_single,
            "max_ep": candidate.get("max_ep"),
            "resolution": candidate.get("resolution") or "unknown",
        },
        "reason": "",
    }

    # 1. 降级硬守卫（allow_downgrade=False 默认开启）
    is_initial_zero_link = cur_files <= 0 and cur_bytes <= 0 and cur_se is None
    # v2.61.3 (WP-2.2): 115 单集多链合法单集增量更新判定（严格 new_se > cur_se + >=150 MiB + 单集体积/分辨率护栏）
    is_single_ep_increment = bool(
        not is_initial_zero_link
        and new_files == 1
        and new_se is not None
        and cur_se is not None
        and new_se > cur_se
        and (new_bytes == 0 or new_bytes >= 150 * 1024 * 1024)
        and (cur_single <= 0 or new_single <= 0 or new_single >= cur_single * 0.8 or new_res > cur_res)
        and not (cur_res >= 3 and new_res >= 0 and new_res != 1 and new_res < cur_res)
    )
    if not allow_downgrade:
        # R2-121 (v2.22): 仅当任务尚无主链（零链接首次搜源）时启用绝对质量门槛（min_files>=10 或 min_bytes>=5 GiB，配置可调），低于则转 needs_manual 不自动采纳
        if is_initial_zero_link:
            from app.core.settings import settings as _app_settings

            min_files = max(1, int(getattr(_app_settings, "drama_initial_search_min_files", 10) or 10))
            min_bytes = max(0, int(getattr(_app_settings, "drama_initial_search_min_bytes", 5 * 1024 * 1024 * 1024) or 0))
            effective_min_files = (
                resolve_dynamic_initial_min_files(
                    min_files,
                    expected_episodes=expected_episodes,
                    media_type=media_type,
                )
                if (expected_episodes is not None or str(media_type or "").strip().lower() == "movie")
                else min_files
            )
            if new_bytes > 0 and new_bytes < 200 * 1024 * 1024:
                diff["reason"] = f"needs_manual: 首次搜源体积过小（{new_bytes} < 200 MiB）"
                return False, "needs_manual", diff
            if new_se is not None and new_se[1] >= 4 and new_files == 1:
                diff["reason"] = f"needs_manual: 宣称已至 {candidate.get('max_ep')} 但仅含 1 个视频文件"
                return False, "needs_manual", diff
            if effective_min_files < min_files and new_files > 0 and new_bytes > 0:
                avg_bytes = new_bytes / new_files
                if avg_bytes < 80 * 1024 * 1024:
                    diff["reason"] = (
                        f"needs_manual: 新剧动态门槛命中但均集体积过小"
                        f"（avg={int(avg_bytes)} < 80 MiB，疑似预告片/广告）"
                    )
                    return False, "needs_manual", diff
            if (new_files > 0 or new_bytes > 0) and (new_files < effective_min_files and new_bytes < min_bytes):
                diff["reason"] = (
                    f"needs_manual: 零链接首次搜源未达绝对质量下限"
                    f"（files={new_files} < {effective_min_files} 且 bytes={new_bytes} < {min_bytes}，请人工确认）"
                )
                return False, "needs_manual", diff
        if not is_single_ep_increment:
            if cur_files > 0 and new_files > 0 and new_files < cur_files * 0.5:
                diff["reason"] = f"skip_downgrade: 文件数大幅缩水（{new_files} < {cur_files} * 0.5）"
                return False, "skip_downgrade", diff
            if cur_bytes > 0 and new_bytes > 0 and new_bytes < cur_bytes * 0.5:
                diff["reason"] = f"skip_downgrade: 总容量大幅缩水（{new_bytes} < {cur_bytes} * 0.5）"
                return False, "skip_downgrade", diff
            if cur_files > 0 and new_files > 0 and new_files < cur_files:
                diff["reason"] = f"skip_downgrade: 覆盖集数低于当前主链（{new_files} < {cur_files}）"
                return False, "skip_downgrade", diff
        if cur_single > 0 and new_single > 0 and new_single < cur_single * 0.8 and new_res <= cur_res:
            diff["reason"] = f"skip_downgrade: 单集容量低于当前 80%（{new_single} < {int(cur_single * 0.8)}）"
            return False, "skip_downgrade", diff
        if cur_res >= 3 and new_res >= 0 and new_res != 1 and new_res < cur_res:
            diff["reason"] = f"skip_downgrade: 分辨率降级（{candidate.get('resolution')} < {current.get('resolution')}）"
            return False, "skip_downgrade", diff

    # 2. 必须有实质提升（更新集数 / 更多文件 / 更高分辨率且容量达标 / 同档更完整）
    if cur_se is not None and new_se is not None:
        if new_se[0] > cur_se[0] + 1:
            diff["reason"] = f"skip_cross_season_jump: 禁止跨多季跳变（{current.get('max_ep')} -> {candidate.get('max_ep')}）"
            return False, "skip_cross_season_jump", diff
        if new_se > cur_se:
            tag = "upgrade_single_episode" if is_single_ep_increment else "upgrade_episode"
            diff["reason"] = f"{tag}: {current.get('max_ep')} -> {candidate.get('max_ep')}"
            return True, tag, diff
        if new_se < cur_se:
            diff["reason"] = f"not_higher_episode: {candidate.get('max_ep')} < {current.get('max_ep')}"
            return False, "no_better_candidate", diff

    if cur_files > 0 and new_files > cur_files:
        diff["reason"] = f"upgrade_coverage: 文件数 {cur_files} -> {new_files}"
        return True, "upgrade_coverage", diff

    if new_res > cur_res and (cur_bytes <= 0 or new_bytes >= cur_bytes * 0.8):
        diff["reason"] = f"upgrade_resolution: {current.get('resolution')} -> {candidate.get('resolution')}"
        return True, "upgrade_resolution", diff

    if cur_se is None and new_se is not None:
        diff["reason"] = f"upgrade_initial: {candidate.get('max_ep')}"
        return True, "upgrade_initial", diff

    diff["reason"] = "no_better_candidate"
    return False, "no_better_candidate", diff


def build_pending_episode_share_queue(
    candidates: list[dict[str, Any]],
    *,
    library_existing_episodes: Any = None,
    baseline_se: tuple[int, int] | None = None,
    max_items: int = 12,
    now_utc: datetime | None = None,
    latest_primary: bool = False,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]], bool]:
    """v2.61.3 (WP-2.2 / INV-17): 多集单文件候选取并集并升序排队列；同轮存在覆盖最新集的全包候选时全包严格优先。

    返回 `(primary_item, pending_queue_items, full_pack_won)`。
    """
    existing_se: set[tuple[int, int]] = set()
    for item in (library_existing_episodes or ()):
        if isinstance(item, (list, tuple)):
            if len(item) >= 3 and str(item[0]) == "se":
                s1, s2 = str(item[1]).strip(), str(item[2]).strip()
                if s1.isdigit() and s2.isdigit():
                    existing_se.add((int(s1), int(s2)))
            elif len(item) == 2:
                s1, s2 = str(item[0]).strip(), str(item[1]).strip()
                if s1.isdigit() and s2.isdigit():
                    existing_se.add((int(s1), int(s2)))
        elif isinstance(item, str):
            m = re.search(r"S(\d+)E(\d+)", item, re.I)
            if m:
                existing_se.add((int(m.group(1)), int(m.group(2))))

    full_packs: list[dict[str, Any]] = []
    single_eps: list[dict[str, Any]] = []
    for cand in (candidates or []):
        if not isinstance(cand, dict):
            continue
        url = str(cand.get("url") or cand.get("shareurl") or "").strip()
        if not url:
            continue
        raw_sn = str(cand.get("season") or "").strip()
        raw_ep = str(cand.get("episode") or "").strip()
        if not (raw_sn.isdigit() and raw_ep.isdigit()):
            continue
        sn, ep = int(raw_sn), int(raw_ep)
        if sn <= 0 or ep <= 0:
            continue
        files_cnt = int(cand.get("files") or 0)
        norm = {
            **cand,
            "url": url,
            "season": sn,
            "episode": ep,
            "files": files_cnt,
            "resolution_rank": int(cand.get("resolution_rank") or 1),
            "bytes": int(cand.get("bytes") or 0),
            "health_score": int(cand.get("health_score") or 0),
        }
        if files_cnt >= 3:
            full_packs.append(norm)
        elif files_cnt == 1:
            single_eps.append(norm)

    max_single_se = max(((c["season"], c["episode"]) for c in single_eps), default=None)
    if full_packs:
        best_pack = max(
            full_packs,
            key=lambda c: (
                c["season"],
                c["episode"],
                c["resolution_rank"],
                c["files"],
                c["bytes"],
                c["health_score"],
            ),
        )
        if max_single_se is None or (best_pack["season"], best_pack["episode"]) >= max_single_se:
            return best_pack, [], True

    grouped: dict[tuple[int, int], dict[str, Any]] = {}
    for c in single_eps:
        se = (c["season"], c["episode"])
        if se in existing_se:
            continue
        if baseline_se is not None and se <= baseline_se:
            continue
        prev = grouped.get(se)
        rank_cur = (c["resolution_rank"], c["bytes"], c["health_score"])
        if prev is None or rank_cur > (prev["resolution_rank"], prev["bytes"], prev["health_score"]):
            grouped[se] = c

    if not grouped:
        return None, [], False

    cap = max(1, min(12, int(max_items or 12)))
    ordered = [grouped[k] for k in sorted(grouped.keys())][:cap]
    if latest_primary:
        ordered.insert(0, ordered.pop())  # 115 主链保留最新集，其余缺集仍按升序补存
    primary = ordered[0]
    if len(ordered) == 1:
        return primary, [], False

    now_iso = (now_utc or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ")
    pending: list[dict[str, Any]] = [
        {
            "url": str(item["url"]),
            "passcode": str(item.get("passcode") or ""),
            "season": int(item["season"]),
            "episode": int(item["episode"]),
            "title": str(item.get("title") or item.get("taskname") or ""),
            "queued_at": now_iso,
        }
        for item in ordered[1:]
    ]
    return primary, pending, False


def _resolve_candidate(
    *,
    suggestion: dict[str, Any],
    preview: SharePreviewBatchItemOut | None,
    fallback_season: int | None,
    tv_seasons: list[dict[str, Any]] | None = None,
    media_type: str = "tv",
    explicit_target_season: int | None = None,
    max_tmdb_season: int | None = None,
) -> _ResolvedCandidate | None:
    if preview is None or not bool(getattr(preview, "ok", False)):
        return None
    latest = getattr(preview, "latest_video", None)
    if int(getattr(preview, "video_count", None) or 0) <= 0 and latest is None and not (getattr(preview, "sample_names", None) or ()):
        return None
    title = str(suggestion.get("taskname") or "")
    if str(media_type or "").strip().lower() == "movie":
        season, episode = 1, 1
    else:
        cand_texts = [title, str(getattr(preview, "share_title", "") or ""), *(getattr(preview, "root_dir_names", None) or ()), *(getattr(preview, "sample_names", None) or ())]
        if is_foreign_explicit_season_candidate(cand_texts, explicit_target_season, max_tmdb_season=max_tmdb_season):
            return None
        title_season, title_episode = _resolve_title_progress(title, tv_seasons=tv_seasons)
        latest_season, latest_episode = _resolve_current_progress(preview)
        season, episode = resolve_explicit_season_candidate_progress(
            title=title, title_season=title_season, title_episode=title_episode,
            latest_season=latest_season, latest_episode=latest_episode, fallback_season=fallback_season,
            preview=preview, explicit_target_season=explicit_target_season, tv_seasons=tv_seasons,
        )
    if season is None or episode is None:
        return None
    size = _pick_int(getattr(latest, "size", None) if latest is not None else None) or 0
    return _ResolvedCandidate(shareurl=str(suggestion.get("shareurl") or "").strip(), taskname=title, datetime_value=str(suggestion.get("datetime") or "").strip(), preview=preview, season=int(season), episode=int(episode), size=int(size))


def _prepare_suggestion(
    suggestion: dict[str, Any],
    *,
    tv_seasons: list[dict[str, Any]] | None = None,
    explicit_target_season: int | None = None,
    max_tmdb_season: int | None = None,
) -> _PreparedSuggestion | None:
    shareurl = str(suggestion.get("shareurl") or "").strip()
    if not shareurl:
        return None
    title = str(suggestion.get("taskname") or suggestion.get("content") or "").strip()
    if is_foreign_explicit_season_candidate([title], explicit_target_season, max_tmdb_season=max_tmdb_season):
        return None
    season, episode = _resolve_title_progress(title, tv_seasons=tv_seasons)
    season, episode = adjust_multi_season_title_progress(title, season, episode, explicit_target_season=explicit_target_season, tv_seasons=tv_seasons)
    return _PreparedSuggestion(suggestion=suggestion, shareurl=shareurl, taskname=title, datetime_value=str(suggestion.get("datetime") or "").strip(), season=season, episode=episode)


def _pick_suggestions_for_preview(
    suggestions: list[dict[str, Any]],
    *,
    current_season: int | None,
    current_episode: int | None,
    tv_seasons: list[dict[str, Any]] | None = None,
    allow_same_episode_higher_quality: bool = False,
    current_resolution_rank: int = 1,
    expected_aired_episodes: int | None = None,
    explicit_target_season: int | None = None,
    max_tmdb_season: int | None = None,
) -> list[dict[str, Any]]:
    current_key = (int(current_season), int(current_episode)) if current_season is not None and current_episode is not None else None
    prepared_items: list[_PreparedSuggestion] = []
    for suggestion in suggestions:
        prepared = _prepare_suggestion(suggestion, tv_seasons=tv_seasons, explicit_target_season=explicit_target_season, max_tmdb_season=max_tmdb_season)
        if prepared is not None:
            prepared_items.append(prepared)

    parsed_candidates: list[_PreparedSuggestion] = []
    same_ep_hq_candidates: list[_PreparedSuggestion] = []
    unknown_candidates: list[_PreparedSuggestion] = []
    for item in prepared_items:
        if item.season is not None and item.episode is not None:
            candidate_key = (int(item.season), int(item.episode))
            if current_key is not None and candidate_key < current_key:
                continue
            if current_key is not None and candidate_key == current_key:
                if allow_same_episode_higher_quality:
                    cand_rank = detect_resolution_rank(item.taskname)[0]
                    if cand_rank > int(current_resolution_rank or 1):
                        same_ep_hq_candidates.append(item)
                continue
            parsed_candidates.append(item)
        else:
            unknown_candidates.append(item)

    if same_ep_hq_candidates:
        same_ep_hq_candidates.sort(
            key=lambda item: (detect_resolution_rank(item.taskname)[0], _pick_datetime_value(item.datetime_value)),
            reverse=True,
        )

    if parsed_candidates:
        # INV-09: 按 (season, episode) 分档倒序择优，避免单条夸大集数假源（如“全40集”）独占 max() 挤掉全部真实连载源
        tier_map: dict[tuple[int, int], list[_PreparedSuggestion]] = {}
        for item in parsed_candidates:
            if item.season is not None and item.episode is not None:
                tier_map.setdefault((int(item.season), int(item.episode)), []).append(item)
        ordered_tiers = sorted(tier_map.keys(), reverse=True)
        for tier_key in ordered_tiers:
            tier_map[tier_key].sort(
                key=lambda item: (detect_resolution_rank(item.taskname)[0], _pick_datetime_value(item.datetime_value)),
                reverse=True,
            )

        top_hq = same_ep_hq_candidates[:3] if (allow_same_episode_higher_quality and same_ep_hq_candidates) else []
        hq_urls = {item.shareurl for item in top_hq}
        primary_budget = max(0, 10 - len(top_hq))

        selected: list[_PreparedSuggestion] = []
        seen_sel_urls: set[str] = set(hq_urls)
        for idx_tier, tier_key in enumerate(ordered_tiers):
            if len(selected) >= primary_budget:
                break
            tier_items = [it for it in tier_map[tier_key] if it.shareurl not in seen_sel_urls]
            if not tier_items:
                continue
            # 若存在明确 TMDB 已播集数上限且该档集数异常远超（疑似假全集/串剧），单档最多占 2 槽，保留名额给真实连载档
            is_outlier_tier = (
                expected_aired_episodes is not None
                and expected_aired_episodes > 0
                and tier_key[1] > max(expected_aired_episodes + 6, expected_aired_episodes * 2)
                and len(ordered_tiers) > 1
            )
            if is_outlier_tier:
                take_limit = min(2, primary_budget - len(selected))
            elif idx_tier == 0 and len(ordered_tiers) > 1 and len(tier_items) < primary_budget:
                take_limit = len(tier_items)
            else:
                take_limit = primary_budget - len(selected)
            for it in tier_items[:take_limit]:
                seen_sel_urls.add(it.shareurl)
                selected.append(it)

        return [item.suggestion for item in selected] + [item.suggestion for item in top_hq]

    if same_ep_hq_candidates:
        return [item.suggestion for item in same_ep_hq_candidates[:10]]

    unknown_candidates.sort(key=lambda item: _pick_datetime_value(item.datetime_value), reverse=True)
    return [item.suggestion for item in unknown_candidates[:3]]


def _invoke_progress(
    on_progress: Any,
    stage: str,
    progress: str | None = None,
    *,
    done: int | None = None,
    total: int | None = None,
) -> None:
    if not callable(on_progress):
        return
    try:
        if done is not None or total is not None:
            try:
                on_progress(stage, progress, done=done, total=total)
                return
            except TypeError as exc:
                logger.debug("on_progress 2-arg fallback: %s", exc)
        on_progress(stage, progress)
    except Exception as exc:
        logger.debug("搜源进度回调异常 stage=%s err=%s", stage, exc)


def _short_share_id(url: str | None) -> str:
    text = str(url or "").strip().split("?", 1)[0].split("#", 1)[0].rstrip("/")
    seg = text.rsplit("/", 1)[-1] if "/" in text else text
    return (seg or "share")[:8]


def _search_candidates(
    db: Session,
    *,
    names: list[str],
    search_queries: list[str] | None = None,
    allowed_drives: set[str] | None = None,
    on_progress: Any = None,
    deep: int = 0,
    deadline_mono: float | None = None,
    fetch_timeout_s: float = 12.0,
    tmdb_id: int | None = None,
    media_type: str | None = None,
    target_season: int | None = None, tmdb_detail: dict[str, Any] | None = None,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any]]:
    drives = {d.strip().lower() for d in (allowed_drives or {"115"}) if str(d or "").strip()} or {"115"}
    query_drive = next(iter(drives)) if len(drives) == 1 else ""
    all_items: list[dict[str, Any]] = []
    db_changed = budget_exhausted = fetch_timeout = all_sources_circuit_open = False
    circuit_open_sources: list[str] = []
    clean_names = [str(x or "").strip() for x in (search_queries or names) if str(x or "").strip()]
    total_kw = max(1, len(clean_names))
    per_fetch_limit_s = max(1.0, min(60.0, float(fetch_timeout_s or 12.0)))

    def _emit(
        stage: str,
        progress: str | None = None,
        *,
        done: int | None = None,
        total: int | None = None,
    ) -> None:
        _invoke_progress(on_progress, stage, progress, done=done, total=total)

    def _run_pass(pass_deep: int, *, pass_label: str = "search") -> None:
        nonlocal db_changed, budget_exhausted, fetch_timeout
        mode_tag = "deep" if int(pass_deep) > 0 else "fast"
        for idx, keyword in enumerate(clean_names, start=1):
            # v2.37.1: 多关键词连续检索前插入随机节流抖动，降低带 Cookie 资源站连击风险
            if idx > 1 and os.getenv("XXM_TESTING") != "1":
                pause_s = random.uniform(0.6, 1.2)
                if deadline_mono is not None:
                    rem = remaining_seconds(deadline_mono)
                    if rem <= 1.0:
                        pause_s = 0.0
                    else:
                        pause_s = min(pause_s, max(0.0, rem - 1.0))
                if pause_s > 0:
                    time.sleep(pause_s)
            now_mono = time.monotonic()
            if deadline_mono is not None and now_mono >= deadline_mono:
                budget_exhausted = True
                _emit("search_budget_exhausted", f"检索超预算，已采集 {len(all_items)} 条", done=idx - 1, total=total_kw)
                break
            _emit(
                f"{pass_label}:{keyword[:24]}",
                f"{idx}/{total_kw} 关键词（{mode_tag}）· 正在检索（累计 {len(all_items)} 条）",
                done=idx - 1,
                total=total_kw,
            )
            # T16 (R2-84): 单次 fetch 硬超时 min(总预算 deadline, now + fetch_timeout_s)
            kw_deadline = now_mono + per_fetch_limit_s
            if deadline_mono is not None:
                kw_deadline = min(float(deadline_mono), kw_deadline)
            fetch_res, err_tag = run_with_deadline(
                lambda kw=keyword, dp=int(pass_deep), drv=(query_drive or None): fetch_task_suggestions(
                    db, keyword=kw, deep=dp, drive_type=drv, tmdb_id=tmdb_id, media_type=media_type, season=target_season
                ),
                deadline_mono=kw_deadline,
            )
            if err_tag == "deadline_exceeded" or fetch_res is None:
                after_mono = time.monotonic()
                overall_hit = deadline_mono is not None and after_mono >= float(deadline_mono) - 0.05
                if overall_hit:
                    budget_exhausted = True
                    fetch_timeout = True
                    logger.info(
                        "[shareurl_autoupdate] 检索超预算 keyword=%s mode=%s collected=%s",
                        keyword,
                        mode_tag,
                        len(all_items),
                    )
                    _emit(
                        "search_budget_exhausted",
                        f"检索超预算（单次检索超时），已采集 {len(all_items)} 条",
                        done=idx,
                        total=total_kw,
                    )
                    break
                # 仅单次 fetch 超时：不中断整轮，记 fetch_timeout 并带着已采集结果继续下一词
                fetch_timeout = True
                logger.info(
                    "[shareurl_autoupdate] 单次检索超时（>%.1fs）keyword=%s mode=%s collected=%s",
                    per_fetch_limit_s,
                    keyword,
                    mode_tag,
                    len(all_items),
                )
                _emit(
                    f"{pass_label}:{keyword[:24]}",
                    f"{idx}/{total_kw} 关键词（{mode_tag}）· 单次检索超时，已采集 {len(all_items)} 条",
                    done=idx,
                    total=total_kw,
                )
                continue
            items, changed, _msg = fetch_res
            if changed:
                db_changed = True
            fetched_cnt = 0
            if isinstance(items, list):
                valid_items = [x for x in items if isinstance(x, dict)]
                fetched_cnt = len(valid_items)
                all_items.extend(valid_items)
            # T16 / R2-81: fetch 返回后立即补一次 emit，done=idx 严格递增并汇报累计采集条数
            _emit(
                f"{pass_label}:{keyword[:24]}",
                f"{idx}/{total_kw} 关键词（{mode_tag}）· 已采集 {len(all_items)} 条（本词 {fetched_cnt} 条）",
                done=idx,
                total=total_kw,
            )

    def _refresh_circuit_open_state() -> None:
        nonlocal all_sources_circuit_open, circuit_open_sources
        try:
            src_rows = ensure_default_sources(db)
            enabled_keys = [k for k, r in src_rows.items() if bool(getattr(r, "enabled", False))]
        except Exception as exc:
            logger.debug("refresh circuit open state skipped: %s", exc)
            enabled_keys = []
        open_keys = [k for k in enabled_keys if outbound_probe_coordinator.is_open(k)[0]]
        circuit_open_sources = sorted(open_keys)
        all_sources_circuit_open = bool(enabled_keys) and len(open_keys) == len(enabled_keys)

    # R2-81: 先走常规快速搜索（可命中 300s 内存缓存，数秒级返回）；无候选且未超时且非全源熔断再补一次 deep=1 深搜
    _run_pass(int(deep), pass_label="search")
    _refresh_circuit_open_state()
    if not all_items and int(deep) == 0 and not budget_exhausted and not fetch_timeout and not all_sources_circuit_open:
        _run_pass(1, pass_label="search_deep")
        _refresh_circuit_open_state()
    _emit("filter", f"正在过滤候选（共采集 {len(all_items)} 条）", done=0, total=len(all_items))
    stats: dict[str, Any] = {
        "keywords": clean_names,
        "allowed_drives": sorted(drives),
        "fetched_total": len(all_items),
        "fetched_samples": [],
        "unique_shareurl_total": 0,
        "skip_non115": 0,
        "skip_drive_mismatch": 0,
        "skip_tmdb_mismatch": 0,
        "kept": 0,
        "limit_reached": False,
        "budget_exhausted": budget_exhausted,
        "fetch_timeout": fetch_timeout,
        "circuit_open_sources": circuit_open_sources,
        "all_sources_circuit_open": all_sources_circuit_open,
        "vector_fallback": [],
    }
    filtered: list[dict[str, Any]] = []
    seen_urls: set[str] = set()
    mismatch_pool: list[dict[str, Any]] = []
    for item in all_items:
        shareurl = str(item.get("shareurl") or "").strip()
        if not shareurl or shareurl in seen_urls:
            continue
        stats["unique_shareurl_total"] = int(stats.get("unique_shareurl_total") or 0) + 1
        if len(stats["fetched_samples"]) < 50:
            stats["fetched_samples"].append(
                {
                    "shareurl": shareurl,
                    "taskname": str(item.get("taskname") or item.get("content") or "").strip(),
                    "source": str(item.get("source") or ""), "channel": str(item.get("channel") or ""),
                    "datetime": str(item.get("datetime") or "").strip(),
                }
            )
        detected_dt = str(AdapterRegistry.detect_drive_type(shareurl) or "").strip().lower()
        if detected_dt not in drives:
            stats["skip_non115"] = int(stats.get("skip_non115") or 0) + 1
            stats["skip_drive_mismatch"] = int(stats.get("skip_drive_mismatch") or 0) + 1
            continue
        title = str(item.get("taskname") or item.get("content") or "").strip()
        conflict = share_identity_conflicts(title, names, tmdb_detail)
        if conflict or not _title_matches_tmdb_names(title, names):
            stats["skip_tmdb_mismatch"] += 1
            if not conflict:
                mismatch_pool.append(item)
            continue
        seen_urls.add(shareurl)
        filtered.append(item)
        stats["kept"] = int(stats.get("kept") or 0) + 1
        if len(filtered) >= 25:
            stats["limit_reached"] = True
            break
    if not filtered and mismatch_pool and is_vector_fallback_enabled():
        pool_titles = [str(x.get("taskname") or x.get("content") or "").strip() for x in mismatch_pool]
        for index, score in vector_recall(pool_titles, names):
            item = mismatch_pool[index]
            shareurl = str(item.get("shareurl") or "").strip()
            if not shareurl or shareurl in seen_urls:
                continue
            seen_urls.add(shareurl)
            filtered.append(item)
            stats["vector_fallback"].append({"shareurl": shareurl, "taskname": pool_titles[index], "score": round(score, 4)})
        stats["kept"] = len(filtered)
        logger.info(
            "[autoupdate] vector_fallback names=%s pool=%s recalled=%s",
            names,
            len(mismatch_pool),
            len(stats["vector_fallback"]),
        )
    return filtered, db_changed, stats


_SEARCH_KW_BRACKET_RE = re.compile(r"(?:（[^）]{0,40}）|\([^)]{0,40}\)|【[^】]{0,40}】|\[[^\]]{0,40}\])")
_SEARCH_KW_SUFFIX_RE = re.compile(r"(?:[\s\-·_]*(?:副本|订阅|测试|备份|test|backup|copy))+$", re.I)


def _clean_search_keyword(raw: str | None) -> str:
    """R2-94: 清洗任务名为可命中的搜源关键词（去括号备注如「（综艺·订阅）」及「- 副本/测试」后缀）。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    cleaned = _SEARCH_KW_BRACKET_RE.sub(" ", text)
    cleaned = _SEARCH_KW_SUFFIX_RE.sub("", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" -_·/\\|")
    return cleaned or text


def resolve_drama_shareurl_update(
    db: Session,
    task: Any,
    *,
    respect_toggle: bool = True,
    on_progress: Any = None,
    trigger: str = "scheduler",
    quality_recheck: bool = False,
) -> dict[str, Any]:
    def _beat(
        stage: str,
        progress: str | None = None,
        *,
        done: int | None = None,
        total: int | None = None,
    ) -> None:
        _invoke_progress(on_progress, stage, progress, done=done, total=total)

    if not is_115_auto_update_task(db, task, respect_toggle=respect_toggle):
        return {"checked": False, "updated": False, "reason": "not_applicable"}

    _beat("prepare", "解析任务与 TMDB 上下文")
    auto_search = _get_auto_search_cfg(task)
    is_generic_auto = bool(auto_search.get("enabled"))
    extra = _task_extra(task)
    soft_probe_triggered = False
    if respect_toggle and trigger not in {"manual", "scheduled_batch"} and is_generic_auto:
        mode = str(auto_search.get("trigger") or "both").strip().lower()
        has_healthy_url = bool(str(getattr(task, "shareurl", "") or "").strip()) and not bool(
            getattr(task, "shareurl_ban", False)
        )
        if mode == "on_missing" and has_healthy_url and not bool(extra.get("auto_update_115_shareurl")):
            return {"checked": False, "updated": False, "reason": "trigger_on_missing_healthy"}
        if mode == "when_outdated" and has_healthy_url and not quality_recheck:
            should_skip_caught, caught_reason, soft_probe_triggered = _evaluate_when_outdated_gate(db, task)
            if should_skip_caught:
                return {"checked": False, "updated": False, "reason": caught_reason}
            if soft_probe_triggered:
                _record_caught_up_probe_timestamp(task, now_utc=datetime.now(timezone.utc))
    raw_budget = extra.get("search_budget_s")
    if raw_budget is None:
        raw_budget = auto_search.get("search_budget_s")
    try:
        # T3 / T16: 默认端到端预算 22s（确保单关键词 ≤25s 返回），仍支持 extra.search_budget_s 覆盖
        search_budget_s = max(5.0, min(300.0, float(raw_budget))) if raw_budget is not None else 22.0
    except (TypeError, ValueError):
        search_budget_s = 22.0
    raw_fetch_timeout = auto_search.get("fetch_timeout_s")
    if raw_fetch_timeout is None:
        raw_fetch_timeout = extra.get("fetch_timeout_s")
    try:
        fetch_timeout_s = max(1.0, min(60.0, float(raw_fetch_timeout))) if raw_fetch_timeout is not None else 12.0
    except (TypeError, ValueError):
        fetch_timeout_s = 12.0
    search_deadline_mono = time.monotonic() + search_budget_s
    # R2-94: 支持 extra.search_keywords 手动覆盖；其次优先 TMDB 标题；最后对 taskname 剥离括号备注/后缀
    explicit_kws = [
        str(x or "").strip()
        for x in (extra.get("search_keywords") or auto_search.get("search_keywords") or [])
        if str(x or "").strip()
    ]
    tmdb_context = _load_tmdb_context(db, task)
    if explicit_kws:
        tmdb_context = _TMDBContext(
            names=_dedupe_preserve_order(explicit_kws),
            detail=tmdb_context.detail if tmdb_context is not None else None,
        )
    elif tmdb_context is None:
        if is_generic_auto:
            fallback_name = _clean_search_keyword(getattr(task, "taskname", ""))
            if not fallback_name:
                return {"checked": False, "updated": False, "reason": "tmdb_context_missing"}
            tmdb_context = _TMDBContext(names=[fallback_name], detail=None)
        else:
            return {"checked": False, "updated": False, "reason": "tmdb_context_missing"}

    old_shareurl = str(getattr(task, "shareurl", "") or "").strip()
    if not old_shareurl and not is_generic_auto:
        return {"checked": False, "updated": False, "reason": "shareurl_empty"}

    # F-064 / v3.3.1 (INV-53): 委托 drama_source_reputation 解析账号优先级并支持全局 priority 自动继承
    from app.services import drama_magnet_fallback, drama_source_reputation

    preferred_accounts, pref_acc_to_drive, ordered_pref_drives, drive_priority_bonus = (
        drama_source_reputation.compute_effective_drive_priority_map(db, task, extra)
    )
    magnet_fallback_enabled = bool(extra.get("magnet_fallback_enabled"))

    allowed_drives: set[str] = set()
    task_drive = _pick_drive_type(db, task)
    if is_generic_auto or not old_shareurl:
        for d in ordered_pref_drives:
            allowed_drives.add(d)
        if not allowed_drives:
            for d in auto_search.get("preferred_drives") or []:
                if str(d or "").strip():
                    allowed_drives.add(str(d).strip().lower())
        if not allowed_drives and task_drive:
            allowed_drives.add(task_drive.lower())
        if not allowed_drives:
            allowed_drives.update(_list_enabled_drive_types(db))
    else:
        allowed_drives = {"115"}

    current_preview = None
    current_preview_changed = False
    if old_shareurl:
        _beat("preview_current", "校验当前主链接进度", done=0, total=1)
        cur_budget = min(8.0, max(2.0, remaining_seconds(search_deadline_mono, minimum=2.0)))
        prev_res, prev_err = run_with_deadline(
            lambda: _preview_by_shareurl(
                db,
                [old_shareurl],
                max_workers=1,
                per_item_timeout_s=min(5.0, cur_budget),
                total_budget_s=cur_budget,
            ),
            deadline_mono=time.monotonic() + cur_budget,
        )
        if prev_err == "deadline_exceeded" or prev_res is None:
            logger.info("[shareurl_autoupdate] preview_current 超时（>%.1fs）task_id=%s", cur_budget, getattr(task, "id", 0))
        else:
            current_preview_map, current_preview_changed = prev_res
            current_preview = current_preview_map.get(old_shareurl)
        _beat("preview_current", "当前主链接校验完成", done=1, total=1)
    from app.services.monitor_organize.identify_words import get_global_identify_words
    task_global_words = get_global_identify_words(db)
    current_season, current_episode = _resolve_current_progress(current_preview, global_words=task_global_words)
    if current_season is None or not current_episode:
        current_season, current_episode = resolve_saved_task_progress(db, task, global_words=task_global_words)
    current_label = f"S{current_season:02d}E{current_episode:02d}" if current_episode and current_season is not None else "unknown"
    current_metrics = extract_share_quality_metrics(
        current_preview,
        shareurl=old_shareurl,
        fallback_title=str(getattr(task, "taskname", "") or ""),
        season=current_season,
        episode=current_episode,
    )
    allow_downgrade = bool(auto_search.get("allow_downgrade", False))
    tv_seasons = tmdb_context.detail.get("seasons") if isinstance(tmdb_context.detail, dict) else None
    task_media_type = str(getattr(task, "tmdb_media_type", "") or "tv").strip().lower() or "tv"

    search_deep = int(auto_search.get("deep") or 0) if is_generic_auto else 0
    target_season = derive_target_season_for_task(db, task, tmdb_detail=tmdb_context.detail if isinstance(tmdb_context.detail, dict) else None) if task_media_type != "movie" else None
    season_queries = build_season_aware_search_queries(tmdb_context.names, target_season)
    search_drives = (allowed_drives | {"magnet"}) if magnet_fallback_enabled else allowed_drives
    suggestions, suggestions_changed, search_stats = _search_candidates(
        db, names=tmdb_context.names, search_queries=season_queries, allowed_drives=search_drives, on_progress=on_progress,
        deep=search_deep, deadline_mono=search_deadline_mono, fetch_timeout_s=fetch_timeout_s,
        tmdb_id=getattr(task, "tmdb_id", None), media_type=task_media_type, target_season=target_season, tmdb_detail=tmdb_context.detail,
    )
    magnet_suggestions = [s for s in suggestions if str(s.get("drive_type") or "").lower() == "magnet" or str(s.get("shareurl") or "").strip().lower().startswith("magnet:?")]
    if magnet_suggestions:
        suggestions = [s for s in suggestions if s not in magnet_suggestions]
    suggestions, _rep_stats = drama_source_reputation.rank_and_filter_candidates_by_reputation(db, suggestions)
    _beat(
        "search_done",
        f"采集 {search_stats.get('fetched_total', 0)} 条 · 命中 {search_stats.get('kept', 0)} 条",
        done=int(search_stats.get("kept") or 0),
        total=int(search_stats.get("fetched_total") or 0),
    )
    if not suggestions:
        mf_resp = drama_magnet_fallback.try_autoupdate_magnet_fallback_response(db, task, enabled=magnet_fallback_enabled, magnet_suggestions=magnet_suggestions, current_season=current_season, current_episode=current_episode, quality_recheck=quality_recheck, tmdb_detail=tmdb_context.detail, trigger=trigger)
        if mf_resp is not None:
            return mf_resp
        logger.info(
            "[shareurl_autoupdate] no_candidates task_id=%s task_uid=%s stats=%s",
            int(getattr(task, "id", 0) or 0),
            str(getattr(task, "task_uid", "") or ""),
            json.dumps(search_stats, ensure_ascii=False),
        )
        if bool(search_stats.get("budget_exhausted")):
            reason_code = "search_budget_exceeded"
            progress_msg = "检索超预算，暂未找到可更新候选"
        elif bool(search_stats.get("fetch_timeout")):
            reason_code = "fetch_timeout"
            progress_msg = "单次检索超时，暂未找到可更新候选"
        elif bool(search_stats.get("all_sources_circuit_open")):
            reason_code = "circuit_open"
            open_srcs = ", ".join(search_stats.get("circuit_open_sources") or [])
            progress_msg = f"全部搜索源处于熔断冷却中（{open_srcs}），已快速跳过"
        else:
            reason_code = "no_candidates"
            progress_msg = "未命中候选"
        return {
            "checked": True,
            "updated": False,
            "reason": reason_code,
            "reason_detail": {
                **search_stats,
                "progress": {
                    "stage": "search_budget_exhausted" if reason_code in {"search_budget_exceeded", "fetch_timeout"} else "search_done",
                    "done": int(search_stats.get("kept") or 0),
                    "total": int(search_stats.get("fetched_total") or 0),
                    "message": progress_msg,
                },
            },
            "db_changed": bool(current_preview_changed or suggestions_changed or soft_probe_triggered),
        }

    allow_same_ep_hq = bool(quality_recheck)
    if not allow_same_ep_hq:
        try:
            from app.services.drama_quality_policy import resolve_effective_quality_policy
            from app.services.system_settings import get_drama_quality_policy

            tmdb_genres_q = tmdb_context.detail.get("genres") if isinstance(tmdb_context.detail, dict) else None
            eff_qp_cur = resolve_effective_quality_policy(
                get_drama_quality_policy(db),
                task_or_data=task,
                tmdb_genres=tmdb_genres_q,
            )
            allow_same_ep_hq = bool(eff_qp_cur.enabled and eff_qp_cur.mode != "fast")
        except Exception as qp_exc:
            logger.debug("resolve_drama_shareurl_update quality policy lookup skipped: %s", qp_exc)

    explicit_target_season = extract_explicit_target_season(task) if task_media_type != "movie" else None
    max_tmdb_season = extract_max_tmdb_season(tv_seasons if isinstance(tv_seasons, list) else None) if task_media_type != "movie" else None
    expected_aired_eps = estimate_expected_aired_episodes(tmdb_context.detail if tmdb_context is not None else None, media_type=task_media_type)
    preview_suggestions = _pick_suggestions_for_preview(
        suggestions, current_season=current_season, current_episode=current_episode,
        tv_seasons=tv_seasons if isinstance(tv_seasons, list) else None,
        allow_same_episode_higher_quality=allow_same_ep_hq, current_resolution_rank=int(current_metrics.get("resolution_rank") or 1),
        expected_aired_episodes=expected_aired_eps, explicit_target_season=explicit_target_season, max_tmdb_season=max_tmdb_season,
    )
    if not preview_suggestions:
        mf_resp = drama_magnet_fallback.try_autoupdate_magnet_fallback_response(db, task, enabled=magnet_fallback_enabled, magnet_suggestions=magnet_suggestions, current_season=current_season, current_episode=current_episode, quality_recheck=quality_recheck, tmdb_detail=tmdb_context.detail, trigger=trigger)
        if mf_resp is not None:
            return mf_resp
        logger.info(
            "[shareurl_autoupdate] no_better_candidate_before_preview task_id=%s task_uid=%s current=%s stats=%s",
            int(getattr(task, "id", 0) or 0),
            str(getattr(task, "task_uid", "") or ""),
            current_label,
            json.dumps(
                {
                    "search": search_stats,
                    "suggestions": len(suggestions),
                },
                ensure_ascii=False,
            ),
        )
        return {
            "checked": True,
            "updated": False,
            "reason": "no_better_candidate",
            "current_season": current_season,
            "current_episode": current_episode,
            "reason_detail": {
                "search": search_stats,
                "suggestions": len(suggestions),
            },
            "db_changed": bool(current_preview_changed or suggestions_changed or soft_probe_triggered),
        }

    candidate_urls = [
        str(item.get("shareurl") or "").strip()
        for item in preview_suggestions
        if str(item.get("shareurl") or "").strip() != old_shareurl
    ]
    total_candidates = len(candidate_urls)
    _beat(
        "preview:init",
        f"校验候选 0/{total_candidates}",
        done=0,
        total=total_candidates,
    )
    remaining_budget_s = max(2.0, min(float(search_budget_s), search_deadline_mono - time.monotonic()))
    preview_map, preview_changed = _preview_by_shareurl(
        db,
        candidate_urls,
        on_progress=lambda done, total, url: _beat(
            f"preview:{_short_share_id(url)}",
            f"校验候选 {done}/{total}",
            done=done,
            total=total,
        ),
        max_workers=6,
        per_item_timeout_s=min(5.0, remaining_budget_s),
        total_budget_s=remaining_budget_s,
    )

    best_suggestion: dict[str, Any] | None = None
    best: _ResolvedCandidate | None = None
    best_key: tuple[int, ...] | None = None
    best_diff: dict[str, Any] | None = None
    passing_queue_candidates: list[dict[str, Any]] = []
    downgrade_blocked_diffs: list[dict[str, Any]] = []
    content_mismatch_blocked: list[dict[str, Any]] = []
    preview_stats: dict[str, Any] = {
        "preview_candidates": len(preview_suggestions),
        "resolved_candidates": 0,
        "skip_unpreviewable": 0,
        "skip_content_mismatch": 0,
        "skip_not_higher": 0,
        "skip_downgrade": 0,
    }

    for suggestion in preview_suggestions:
        shareurl = str(suggestion.get("shareurl") or "").strip()
        if not shareurl or shareurl == old_shareurl:
            continue
        candidate = _resolve_candidate(
            suggestion=suggestion, preview=preview_map.get(shareurl), fallback_season=current_season,
            tv_seasons=tv_seasons if isinstance(tv_seasons, list) else None, media_type=task_media_type,
            explicit_target_season=explicit_target_season, max_tmdb_season=max_tmdb_season,
        )
        if candidate is None:
            preview_stats["skip_unpreviewable"] = int(preview_stats.get("skip_unpreviewable") or 0) + 1
            drama_source_reputation.record_channel_outcome(db, channel_key=drama_source_reputation.extract_channel_key(suggestion), success=False, reason=str(getattr(preview_map.get(shareurl), "error", "") or ""))
            continue
        preview_stats["resolved_candidates"] = int(preview_stats.get("resolved_candidates") or 0) + 1

        cand_metrics = extract_share_quality_metrics(
            candidate.preview,
            shareurl=candidate.shareurl,
            fallback_title=candidate.taskname,
            season=candidate.season,
            episode=candidate.episode,
            updated_ts=_pick_datetime_value(candidate.datetime_value),
        )
        _title_sn, title_ep = _resolve_title_progress(
            candidate.taskname,
            tv_seasons=tv_seasons if isinstance(tv_seasons, list) else None,
        )
        _prev_sn, preview_ep = _resolve_current_progress(candidate.preview)
        cand_expected_eps = estimate_expected_aired_episodes(
            tmdb_context.detail if tmdb_context is not None else None,
            title_episode=title_ep,
            media_type=task_media_type,
        )
        content_check = evaluate_share_content_mismatch(
            tmdb_names=tmdb_context.names if tmdb_context is not None else [],
            share_title=getattr(candidate.preview, "share_title", None),
            root_dir_names=list(getattr(candidate.preview, "root_dir_names", None) or []),
            sample_names=list(getattr(candidate.preview, "sample_names", None) or []),
            claimed_episode=title_ep,
            expected_aired_episodes=expected_aired_eps,
            actual_video_count=int(cand_metrics.get("files") or 0),
            actual_max_episode=preview_ep,
        )
        if content_check.blocked:
            preview_stats["skip_content_mismatch"] = int(preview_stats.get("skip_content_mismatch") or 0) + 1
            drama_source_reputation.record_channel_outcome(db, channel_key=drama_source_reputation.extract_channel_key(suggestion), success=False, reason=content_check.reason or "content_mismatch")
            content_mismatch_blocked.append(
                {
                    "shareurl": candidate.shareurl,
                    "taskname": candidate.taskname,
                    "share_title": getattr(candidate.preview, "share_title", None),
                    "root_dir_names": list(getattr(candidate.preview, "root_dir_names", None) or []),
                    "files": int(cand_metrics.get("files") or 0),
                    "preview_ep": preview_ep,
                    "claimed_ep": title_ep,
                    "reason": content_check.reason,
                }
            )
            continue

        should_switch, eval_reason, eval_diff = evaluate_share_candidate_upgrade(
            current_metrics,
            cand_metrics,
            allow_downgrade=allow_downgrade,
            expected_episodes=cand_expected_eps,
            media_type=task_media_type,
        )
        if not should_switch:
            if eval_reason == "skip_downgrade":
                preview_stats["skip_downgrade"] = int(preview_stats.get("skip_downgrade") or 0) + 1
                downgrade_blocked_diffs.append(eval_diff)
            else:
                preview_stats["skip_not_higher"] = int(preview_stats.get("skip_not_higher") or 0) + 1
            continue
        cand_files = int(cand_metrics.get("files") or 0)
        cand_bytes = int(cand_metrics.get("bytes") or candidate.size)
        cand_dt = str(AdapterRegistry.detect_drive_type(candidate.shareurl) or "").strip().lower()
        cand_drive_rank = int(drive_priority_bonus.get(cand_dt, 0))
        # D3 (v2.61.2): 集数一致度与标题/目录正相关度优先于原始文件数，防多文件异剧碾压刚开播真源
        is_initial_search = not old_shareurl
        if is_initial_search:
            min_expected = max(3, int(candidate.episode * 0.3)) if candidate.episode >= 6 else 1
            coverage_ok = 1 if (cand_files == 0 or cand_files >= min_expected) else 0
            season_match_boost = 1 if (explicit_target_season and int(candidate.season) == explicit_target_season) else 0
            sort_key = (
                season_match_boost, coverage_ok, int(content_check.episode_consistency_score), cand_drive_rank,
                int(content_check.relevance_score), int(cand_metrics.get("resolution_rank") or 1),
                cand_files, cand_bytes, int(candidate.season), int(candidate.episode), _pick_datetime_value(candidate.datetime_value),
            )
        else:
            sort_key = (
                int(candidate.season),
                int(candidate.episode),
                int(content_check.episode_consistency_score),
                cand_drive_rank,
                int(content_check.relevance_score),
                int(cand_metrics.get("resolution_rank") or 1),
                cand_files,
                cand_bytes,
                _pick_datetime_value(candidate.datetime_value),
            )
        if best_key is None or sort_key > best_key:
            best = candidate
            best_suggestion = suggestion
            best_key = sort_key
            best_diff = eval_diff
        passing_queue_candidates.append(
            {
                "url": _rewrite_shareurl_with_fid(
                    candidate.shareurl,
                    str(getattr(candidate.preview, "resolved_pdir_fid", None) or ""),
                ),
                "passcode": "",
                "season": int(candidate.season),
                "episode": int(candidate.episode),
                "title": candidate.taskname,
                "files": cand_files,
                "resolution_rank": int(cand_metrics.get("resolution_rank") or 1),
                "bytes": cand_bytes,
                "health_score": int(content_check.episode_consistency_score) + cand_drive_rank,
                "_candidate": candidate,
                "_diff": eval_diff,
            }
        )

    pending_ep_queue_to_save: list[dict[str, Any]] | None = None
    if best is not None and task_media_type != "movie" and passing_queue_candidates:
        baseline_se = (
            (int(current_season), int(current_episode))
            if (current_season is not None and current_episode is not None)
            else None
        )
        lib_existing_for_q: set[Any] = set()
        try:
            from app.services.library_episode_dedup import collect_library_existing_episodes

            lib_existing_for_q = collect_library_existing_episodes(
                db, account_name=getattr(task, "account_name", None), account_names=preferred_accounts or None,
                taskname=str(getattr(task, "taskname", "") or ""),
                tmdb_series_title=(tmdb_context.names[0] if (tmdb_context and tmdb_context.names) else None),
                tmdb_id=getattr(task, "tmdb_id", None), media_type=task_media_type,
                task_uid=getattr(task, "task_uid", None), savepath=getattr(task, "savepath", None),
            )
        except Exception as lib_q_exc:
            logger.debug("collect_library_existing_episodes for pending queue skipped: %s", lib_q_exc)
        q_primary, q_pending, full_pack_won = build_pending_episode_share_queue(
            passing_queue_candidates,
            library_existing_episodes=lib_existing_for_q,
            baseline_se=baseline_se,
            max_items=12, latest_primary=False,
        )
        if full_pack_won:
            pending_ep_queue_to_save = []
        elif q_primary is not None:
            best = q_primary["_candidate"]
            best_diff = q_primary["_diff"]
            pending_queue = list(q_pending or [])
            # v3.2.6 hotfix: 单集候选预览超时/失败时仍要补中间缺集，避免 E22→E24 漏 E23（issue #20）
            primary_se = (int(q_primary.get("season") or 0), int(q_primary.get("episode") or 0))
            if primary_se[0] > 0 and primary_se[1] > 0:
                existing_pairs: set[tuple[int, int]] = set()

                def _collect_lib_pairs(values: Any) -> None:
                    for item in (values or ()):
                        if isinstance(item, (list, tuple)):
                            if len(item) >= 3 and str(item[0]) == "se":
                                s1, s2 = str(item[1]).strip(), str(item[2]).strip()
                                if s1.isdigit() and s2.isdigit():
                                    existing_pairs.add((int(s1), int(s2)))
                            elif len(item) == 2:
                                s1, s2 = str(item[0]).strip(), str(item[1]).strip()
                                if s1.isdigit() and s2.isdigit():
                                    existing_pairs.add((int(s1), int(s2)))
                        elif isinstance(item, str):
                            m_se = re.search(r"S(\d+)E(\d+)", item, re.I)
                            if m_se:
                                existing_pairs.add((int(m_se.group(1)), int(m_se.group(2))))

                _collect_lib_pairs(lib_existing_for_q)
                _collect_lib_pairs(pending_queue)
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                added_gaps = 0
                for suggestion in preview_suggestions:
                    if added_gaps >= 12:
                        break
                    q_url = str(suggestion.get("shareurl") or "").strip()
                    if not q_url or q_url == old_shareurl:
                        continue
                    q_title = str(suggestion.get("taskname") or suggestion.get("content") or "").strip()
                    q_sn, q_ep = _resolve_title_progress(
                        q_title,
                        tv_seasons=tv_seasons if isinstance(tv_seasons, list) else None,
                    )
                    if q_sn is None or q_ep is None:
                        continue
                    q_se = (int(q_sn), int(q_ep))
                    if baseline_se is not None and q_se <= baseline_se:
                        continue
                    if q_se >= primary_se or q_se in existing_pairs:
                        continue
                    existing_pairs.add(q_se)
                    pending_queue.append(
                        {
                            "url": q_url,
                            "passcode": "",
                            "season": q_se[0],
                            "episode": q_se[1],
                            "title": q_title,
                            "queued_at": now_iso,
                        }
                    )
                    added_gaps += 1
                if added_gaps:
                    pending_queue.sort(key=lambda item: (int(item["season"]), int(item["episode"])))
                    pending_queue = pending_queue[:12]
                    logger.info(
                        "[shareurl_autoupdate] gap_fill_pending task_id=%s primary=%s added=%s queue=%s",
                        int(getattr(task, "id", 0) or 0),
                        f"S{primary_se[0]:02d}E{primary_se[1]:02d}",
                        added_gaps,
                        ",".join(f"S{int(x['season']):02d}E{int(x['episode']):02d}" for x in pending_queue),
                    )
            if pending_queue:
                pending_ep_queue_to_save = pending_queue

    if best is None:
        mf_resp = drama_magnet_fallback.try_autoupdate_magnet_fallback_response(db, task, enabled=magnet_fallback_enabled, magnet_suggestions=magnet_suggestions, current_season=current_season, current_episode=current_episode, quality_recheck=quality_recheck, tmdb_detail=tmdb_context.detail, trigger=trigger)
        if mf_resp is not None:
            return mf_resp
        if content_mismatch_blocked and not downgrade_blocked_diffs:
            first_mm = content_mismatch_blocked[0]
            try:
                from app.services import operation_logs

                operation_logs.write_operation_log(
                    db,
                    module="drama_auto_search",
                    action="skip_content_mismatch",
                    status="skipped",
                    trigger=trigger,
                    target_type="task",
                    target_id=str(getattr(task, "id", "") or ""),
                    target_name=str(getattr(task, "taskname", "") or ""),
                    summary=f"拦截疑似串剧假源：{first_mm.get('reason') or '包内容与剧集不符'}",
                    detail={
                        "blocked_samples": content_mismatch_blocked[:5],
                        "blocked_count": len(content_mismatch_blocked),
                        "search": search_stats,
                        "preview": preview_stats,
                    },
                )
            except Exception as exc:
                logger.warning("写入 skip_content_mismatch 运行日志失败 task_id=%s err=%s", getattr(task, "id", None), exc)
            return {
                "checked": True,
                "updated": False,
                "reason": "skip_content_mismatch",
                "current_season": current_season,
                "current_episode": current_episode,
                "reason_detail": {
                    "search": search_stats,
                    "preview": preview_stats,
                    "blocked_samples": content_mismatch_blocked[:5],
                },
                "db_changed": bool(current_preview_changed or suggestions_changed or preview_changed),
            }
        if downgrade_blocked_diffs:
            first_diff = downgrade_blocked_diffs[0]
            try:
                from app.services import operation_logs

                operation_logs.write_operation_log(
                    db,
                    module="drama_auto_search",
                    action="skip_downgrade",
                    status="skipped",
                    trigger=trigger,
                    target_type="task",
                    target_id=str(getattr(task, "id", "") or ""),
                    target_name=str(getattr(task, "taskname", "") or ""),
                    summary=f"拦截疑似降级换链：{first_diff.get('reason') or '候选质量低于当前主链'}",
                    detail={
                        "diff": first_diff,
                        "blocked_count": len(downgrade_blocked_diffs),
                        "search": search_stats,
                        "preview": preview_stats,
                    },
                )
            except Exception as exc:
                logger.warning("写入 skip_downgrade 运行日志失败 task_id=%s err=%s", getattr(task, "id", None), exc)
            return {
                "checked": True,
                "updated": False,
                "reason": "skip_downgrade",
                "current_season": current_season,
                "current_episode": current_episode,
                "diff": first_diff,
                "reason_detail": {"search": search_stats, "preview": preview_stats, "diff": first_diff},
                "db_changed": bool(current_preview_changed or suggestions_changed or preview_changed),
            }

        logger.info(
            "[shareurl_autoupdate] no_better_candidate_after_preview task_id=%s task_uid=%s current=%s stats=%s",
            int(getattr(task, "id", 0) or 0),
            str(getattr(task, "task_uid", "") or ""),
            current_label,
            json.dumps({"search": search_stats, "preview": preview_stats}, ensure_ascii=False),
        )
        if bool(search_stats.get("budget_exhausted")):
            reason_code = "search_budget_exceeded"
        elif bool(search_stats.get("fetch_timeout")):
            reason_code = "fetch_timeout"
        else:
            reason_code = "no_better_candidate"
        return {
            "checked": True,
            "updated": False,
            "reason": reason_code,
            "current_season": current_season,
            "current_episode": current_episode,
            "reason_detail": {"search": search_stats, "preview": preview_stats},
            "db_changed": bool(current_preview_changed or suggestions_changed or preview_changed or soft_probe_triggered),
        }

    new_shareurl = _rewrite_shareurl_with_fid(
        best.shareurl,
        str(getattr(best.preview, "resolved_pdir_fid", None) or ""),
    )
    if not new_shareurl or new_shareurl == old_shareurl:
        return {
            "checked": True,
            "updated": False,
            "reason": "same_shareurl",
            "current_season": current_season,
            "current_episode": current_episode,
            "db_changed": bool(current_preview_changed or suggestions_changed or preview_changed or soft_probe_triggered),
        }

    switch_diff = dict(best_diff or {})
    if isinstance(switch_diff.get("new"), dict):
        switch_diff["new"] = {**switch_diff["new"], "shareurl": new_shareurl}
    else:
        switch_diff = {
            "old": {
                "shareurl": old_shareurl,
                "files": int(current_metrics.get("files") or 0),
                "bytes": int(current_metrics.get("bytes") or 0),
                "max_ep": current_metrics.get("max_ep"),
                "resolution": current_metrics.get("resolution") or "unknown",
            },
            "new": {
                "shareurl": new_shareurl,
                "files": int(getattr(best.preview, "video_count", None) or 0),
                "bytes": int(getattr(best.preview, "total_bytes", None) or best.size or 0),
                "max_ep": f"S{best.season:02d}E{best.episode:02d}",
                "resolution": detect_resolution_rank(best.taskname)[1],
            },
            "reason": "upgrade_episode",
        }
    switch_diff["switched_at"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")

    # 新链接插入多链接列表首位成为活跃链接（旧链接保留在列表尾部，同时清空 shareurl_ban）
    if best_suggestion is not None:
        drama_source_reputation.record_channel_outcome(db, channel_key=drama_source_reputation.extract_channel_key(best_suggestion), success=True)
    replace_active_link(db, task, new_shareurl, source="auto_search" if is_generic_auto else "repair")
    # v2.40.0 + v2.61.2 (D1 / INV-08): 同步匹配账号，并在跨盘切源且用户未手改路径时自动重锚 savepath 至目标网盘受管根
    win_dt = str(AdapterRegistry.detect_drive_type(new_shareurl) or "").strip().lower()
    matched_acc: str | None = None
    if preferred_accounts and win_dt:
        matched_acc = next((pname for pname in preferred_accounts if pref_acc_to_drive.get(pname) == win_dt), None)
        if matched_acc:
            task.account_name = matched_acc
    savepath_reanchored = False
    reanchored_savepath = str(getattr(task, "savepath", "") or "").strip()
    if win_dt:
        try:
            savepath_reanchored, reanchored_savepath, reanchor_reason = reanchor_task_savepath_for_drive(
                db,
                task,
                target_drive_type=win_dt,
                target_account_name=matched_acc or getattr(task, "account_name", None),
            )
            if savepath_reanchored and reanchor_reason:
                switch_diff["savepath_reanchored"] = {"path": reanchored_savepath, "reason": reanchor_reason}
        except Exception as reanchor_exc:
            logger.debug("savepath_reanchor skipped task_id=%s err=%s", getattr(task, "id", None), reanchor_exc)
    # T4 + v2.61.3 (WP-2.2): 将结构化换链 diff 与单集补存队列落到 task.extra_json
    try:
        updated_extra = _task_extra(task)
        as_cfg = dict(updated_extra.get("auto_search") or {}) if isinstance(updated_extra.get("auto_search"), dict) else {}
        as_cfg["last_switch_diff"] = switch_diff
        updated_extra["auto_search"] = as_cfg
        if pending_ep_queue_to_save is not None:
            if pending_ep_queue_to_save:
                updated_extra["pending_episode_share_queue"] = pending_ep_queue_to_save
            else:
                updated_extra.pop("pending_episode_share_queue", None)
        task.extra_json = json.dumps(updated_extra, ensure_ascii=False)
    except Exception as exc:
        logger.debug("保存 last_switch_diff 失败 task_id=%s err=%s", getattr(task, "id", None), exc)
    try:
        from app.services import operation_logs

        operation_logs.write_operation_log(
            db,
            module="drama_auto_search",
            action="update_shareurl",
            status="success",
            trigger=trigger,
            target_type="task",
            target_id=str(getattr(task, "id", "") or ""),
            target_name=str(getattr(task, "taskname", "") or ""),
            summary=f"自动搜源换链：S{best.season}E{best.episode}（{best.taskname[:48]}）",
            detail={
                "old_shareurl": old_shareurl,
                "new_shareurl": new_shareurl,
                "season": best.season,
                "episode": best.episode,
                "drives": sorted(allowed_drives),
                "diff": switch_diff,
            },
        )
    except Exception as exc:
        logger.debug("写入 update_shareurl 运行日志失败 task_id=%s err=%s", getattr(task, "id", None), exc)
    logger.info(
        "[shareurl_autoupdate] task_id=%s old=%s new=%s current=%s next=S%sE%s",
        int(getattr(task, "id", 0) or 0),
        old_shareurl,
        new_shareurl,
        current_label,
        str(best.season), str(best.episode),
    )
    return {
        "checked": True,
        "updated": True,
        "old_shareurl": old_shareurl,
        "new_shareurl": new_shareurl,
        "current_season": current_season,
        "current_episode": current_episode,
        "season": best.season,
        "episode": best.episode,
        "size": best.size,
        "taskname": best.taskname,
        "savepath": reanchored_savepath,
        "savepath_reanchored": savepath_reanchored,
        "diff": switch_diff,
        "db_changed": True,
    }


DEFAULT_AUTO_SEARCH_MIN_INTERVAL_MINUTES = 180
MAX_AUTO_SEARCH_MIN_INTERVAL_MINUTES = 10080


def _resolve_auto_search_interval_minutes(cfg: dict[str, Any]) -> int:
    """解析任务级自动搜源巡检冷却间隔（分钟）：默认 180 分钟（3 小时），0 表示跟随全局 15 分钟每次巡检。"""
    raw = cfg.get("min_interval_minutes")
    if raw is None or str(raw).strip() == "":
        return DEFAULT_AUTO_SEARCH_MIN_INTERVAL_MINUTES
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_AUTO_SEARCH_MIN_INTERVAL_MINUTES
    if val <= 0:
        return 0
    return max(15, min(MAX_AUTO_SEARCH_MIN_INTERVAL_MINUTES, val))


def _parse_iso_utc(raw: Any) -> datetime | None:
    text = str(raw or "").strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        logger.debug("parse auto_search timestamp %r failed: %s", raw, exc)
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _is_in_auto_search_cooldown(
    cfg: dict[str, Any],
    *,
    now_utc: datetime,
    override_interval_minutes: int | None = None,
) -> tuple[bool, int]:
    """检查已有正常链接的常规巡检是否仍处于冷却窗口内，返回 (in_cooldown, remaining_minutes)。"""
    interval_minutes = (
        int(override_interval_minutes)
        if override_interval_minutes is not None
        else _resolve_auto_search_interval_minutes(cfg)
    )
    if interval_minutes <= 0:
        return False, 0
    last_dt = _parse_iso_utc(cfg.get("last_auto_search_at"))
    if last_dt is None:
        return False, 0
    elapsed_seconds = (now_utc - last_dt).total_seconds()
    interval_seconds = interval_minutes * 60
    if elapsed_seconds < 0:
        return False, 0
    if elapsed_seconds < interval_seconds:
        remaining = max(1, int((interval_seconds - elapsed_seconds + 59) // 60))
        return True, remaining
    return False, 0


def _task_needs_quality_recheck(
    db: Session,
    task: Any,
    *,
    global_policy: dict[str, Any],
    now_utc: datetime,
) -> tuple[bool, str, bool]:
    """v2.59.0 Stage 2: 判断任务是否因等待高画质（pending_episodes）或近 48h 入库未达 cutoff_quality 需要继续搜源复查。"""
    from datetime import timedelta

    from app.models.tmdb_media_cache import TMDBMediaCache
    from app.services.drama_quality_policy import (
        QUALITY_LABEL_TO_RANK,
        normalize_quality_state,
        prune_quality_state,
        resolve_effective_quality_policy,
    )
    from app.services.library_episode_dedup import collect_library_existing_episodes_detailed

    extra = _task_extra(task)
    tmdb_genres: Any = None
    tmdb_series_title: str | None = None
    tid_q = int(getattr(task, "tmdb_id", 0) or 0)
    mt_q = str(getattr(task, "tmdb_media_type", "") or "").strip().lower()
    if tid_q > 0 and mt_q in ("tv", "movie"):
        raw_tp = (
            db.execute(
                select(TMDBMediaCache.payload_json)
                .where(TMDBMediaCache.media_type == mt_q, TMDBMediaCache.tmdb_id == tid_q)
                .order_by(TMDBMediaCache.updated_at.desc())
                .limit(1)
            )
            .scalars()
            .first()
        )
        if raw_tp:
            try:
                parsed_tp = json.loads(raw_tp)
                if isinstance(parsed_tp, dict):
                    tmdb_genres = parsed_tp.get("genres")
                    raw_title = parsed_tp.get("name") if mt_q == "tv" else parsed_tp.get("title")
                    if not raw_title:
                        raw_title = parsed_tp.get("name") or parsed_tp.get("title")
                    tmdb_series_title = str(raw_title or "").strip() or None
            except (TypeError, ValueError) as exc:
                logger.debug("_task_needs_quality_recheck parse tmdb payload skipped: %s", exc)

    eff_qp = resolve_effective_quality_policy(global_policy, task_or_data=task, tmdb_genres=tmdb_genres)
    if not eff_qp.enabled or eff_qp.mode == "fast":
        return False, "quality_policy_inactive", False

    q_state = prune_quality_state(normalize_quality_state(extra.get("quality_state")), now_utc=now_utc)
    unavailable_hint = bool(q_state.get("high_quality_unavailable_hint"))
    pending = q_state.get("pending_episodes") or {}
    if pending:
        return True, f"quality_pending:{len(pending)}", unavailable_hint

    if eff_qp.mode in ("upgrade", "wait_then_upgrade"):
        cutoff_rank = QUALITY_LABEL_TO_RANK.get(eff_qp.cutoff_quality, 4)
        recent_48h_cutoff = now_utc - timedelta(hours=48)
        pref_accs = [
            str(x or "").strip()
            for x in (extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else [])
            if str(x or "").strip()
        ]
        detailed = collect_library_existing_episodes_detailed(
            db, account_name=getattr(task, "account_name", None), account_names=pref_accs or None,
            taskname=str(getattr(task, "taskname", "") or ""), tmdb_series_title=tmdb_series_title,
            tmdb_id=tid_q or None, media_type=mt_q or None,
            task_uid=getattr(task, "task_uid", None), savepath=getattr(task, "savepath", None),
        )
        for ep_key, metas in detailed.items():
            if not metas:
                continue
            best_meta = max(metas, key=lambda m: (int(m.resolution_rank), int(m.size or 0)))
            if int(best_meta.resolution_rank) >= cutoff_rank:
                continue
            ing_dt = best_meta.ingested_at
            if ing_dt is None:
                continue
            if ing_dt.tzinfo is None:
                ing_dt = ing_dt.replace(tzinfo=timezone.utc)
            if ing_dt >= recent_48h_cutoff:
                return (
                    True,
                    f"under_cutoff_48h:{ep_key}:{best_meta.quality_label}<{eff_qp.cutoff_quality}",
                    unavailable_hint,
                )

    return False, "quality_satisfied", unavailable_hint


def _is_drama_task_caught_up_with_tmdb(
    db: Session,
    task: Any,
    *,
    video_rows: list[tuple[int, str, str]] | None = None,
    acc_id_by_name: dict[str, int] | None = None,
) -> tuple[bool, str]:
    """判断追剧任务是否已追平 TMDB 最新已播集（仅用于 when_outdated 触发模式的前置跳过判断）。

    保守策略：拿不到 TMDB 详情或快照/媒体库均无法确认进度时返回 False（照常搜源），
    仅当明确确认已追平最新集（或电影已入库）时返回 True 跳过搜源。
    """
    from app.models.task_savepath_snapshot import TaskSavepathSnapshot
    from app.services.drama_update_progress import (
        apply_library_fallback,
        build_drama_update_progress,
        compute_task_library_progress,
        load_library_video_cache_rows,
    )
    from app.services.tmdb_cache import get_tmdb_detail_cached

    extra = _task_extra(task)
    media_type = str(getattr(task, "tmdb_media_type", "") or extra.get("media_type") or "").strip().lower()
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except (TypeError, ValueError):
        tmdb_id = 0
    task_uid = str(getattr(task, "task_uid", "") or "").strip()

    if media_type == "movie":
        if video_rows is None or acc_id_by_name is None:
            video_rows, acc_id_by_name = load_library_video_cache_rows(db)
        lib_prog = compute_task_library_progress(
            task=task,
            tmdb_payload=None,
            extra=extra,
            video_rows=video_rows,
            acc_id_by_name=acc_id_by_name,
        )
        if int(lib_prog.get("saved_files_count") or 0) >= 1:
            return True, "movie_already_saved"
        raw_hist = getattr(task, "transferred_history_json", None)
        if raw_hist:
            try:
                hist = json.loads(str(raw_hist))
                if isinstance(hist, (list, dict)) and len(hist) >= 1:
                    return True, "movie_already_transferred"
            except Exception as exc:
                logger.debug("parse transferred_history_json failed: %s", exc)
        return False, "movie_not_saved"

    if tmdb_id <= 0 or media_type != "tv":
        return False, "no_tmdb_tv"

    try:
        configured, detail_obj, _uw, _ew, _row = get_tmdb_detail_cached(db, media_type="tv", tmdb_id=tmdb_id)
    except Exception as exc:
        logger.debug("when_outdated load tmdb detail failed task_id=%s err=%s", getattr(task, "id", None), exc)
        return False, "tmdb_unavailable"
    if not configured or not isinstance(detail_obj, dict):
        return False, "tmdb_missing"

    snapshot = None
    if task_uid:
        snapshot = (
            db.execute(
                select(TaskSavepathSnapshot)
                .where(TaskSavepathSnapshot.task_uid == task_uid)
                .order_by(TaskSavepathSnapshot.captured_at.desc(), TaskSavepathSnapshot.id.desc())
            )
            .scalars()
            .first()
        )

    progress = build_drama_update_progress(tmdb_details=detail_obj, snapshot=snapshot)
    if not progress.available:
        if video_rows is None or acc_id_by_name is None:
            video_rows, acc_id_by_name = load_library_video_cache_rows(db)
        lib_prog = compute_task_library_progress(
            task=task,
            tmdb_payload=detail_obj,
            extra=extra,
            video_rows=video_rows,
            acc_id_by_name=acc_id_by_name,
        )
        saved_ep_nums = [int(n) for n in (lib_prog.get("saved_episode_numbers") or []) if int(n or 0) > 0]
        if saved_ep_nums:
            progress = apply_library_fallback(progress, library_episode_numbers=saved_ep_nums)

    if progress.available and progress.is_latest is True:
        return True, f"caught_up_S{int(progress.saved_season or 1):02d}E{int(progress.saved_episode or 0):02d}"
    return False, str(progress.reason or "behind_or_unknown")


def _record_caught_up_probe_timestamp(task: Any, *, now_utc: datetime) -> None:
    extra = _task_extra(task)
    extra["last_caught_up_probe_at"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def _evaluate_when_outdated_gate(
    db: Session,
    task: Any,
    *,
    video_rows: list[tuple[int, str, str]] | None = None,
    acc_id_by_name: dict[str, int] | None = None,
    now_utc: datetime | None = None,
) -> tuple[bool, str, bool]:
    """v2.61.3 (WP-2.3): when_outdated 双速软门控（Soft-Gate）。

    返回 `(should_skip, reason, is_soft_probe)`：
    - 严格完结且已集齐（is_ended 且无 next_episode_to_air 且 saved >= total）或电影已入库：硬跳过（0 浪费请求）；
    - 连载中剧集即便 TMDB 显示已追平：按 `tmdb_lag_probe_hours`（默认 12h）放行慢速保底搜源，
      冷却期内返回 `(True, f"{caught_reason}_cooldown", False)`，到期返回 `(False, f"{caught_reason}_soft_probe", True)`。
    """
    from app.services.drama_update_progress import compute_task_library_progress, load_library_video_cache_rows
    from app.services.tmdb_cache import get_tmdb_detail_cached

    caught_up, caught_reason = _is_drama_task_caught_up_with_tmdb(
        db,
        task,
        video_rows=video_rows,
        acc_id_by_name=acc_id_by_name,
    )
    if not caught_up:
        return False, caught_reason, False

    if caught_reason in {"movie_already_saved", "movie_already_transferred"}:
        return True, caught_reason, False

    extra = _task_extra(task)
    auto_search = _get_auto_search_cfg(task)
    try:
        tmdb_id = int(getattr(task, "tmdb_id", 0) or 0)
    except (TypeError, ValueError):
        tmdb_id = 0

    is_strictly_ended_complete = False
    if tmdb_id > 0:
        try:
            configured, detail_obj, _uw, _ew, _row = get_tmdb_detail_cached(db, media_type="tv", tmdb_id=tmdb_id)
        except Exception as exc:
            logger.debug("when_outdated gate load tmdb detail skipped task_id=%s err=%s", getattr(task, "id", None), exc)
            configured, detail_obj = False, None
        if configured and isinstance(detail_obj, dict):
            tmdb_status = str(detail_obj.get("status") or "").strip().lower()
            is_ended = (tmdb_status in {"ended", "canceled"}) or bool(extra.get("ended"))
            has_next = isinstance(detail_obj.get("next_episode_to_air"), dict)
            total_eps = int(detail_obj.get("number_of_episodes") or 0)
            if is_ended and not has_next:
                if total_eps <= 0:
                    is_strictly_ended_complete = True
                else:
                    vr, am = video_rows, acc_id_by_name
                    if vr is None or am is None:
                        vr, am = load_library_video_cache_rows(db)
                    lib_prog = compute_task_library_progress(
                        task=task,
                        tmdb_payload=detail_obj,
                        extra=extra,
                        video_rows=vr,
                        acc_id_by_name=am,
                    )
                    saved_eps = int(lib_prog.get("saved_episodes") or 0)
                    if saved_eps >= total_eps:
                        is_strictly_ended_complete = True
                    else:
                        # 若库缓存为空但快照显示已追平至最后一集（如未建 lsdir_cache 的测试/新装库），以快照为兜底
                        m_ep = re.search(r"E(\d+)$", caught_reason)
                        if saved_eps == 0 and m_ep and int(m_ep.group(1)) >= total_eps:
                            is_strictly_ended_complete = True

    if is_strictly_ended_complete:
        return True, caught_reason, False

    eff_now = now_utc or datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    try:
        probe_hours = max(1, min(72, int(auto_search.get("tmdb_lag_probe_hours") or 12)))
    except (TypeError, ValueError):
        probe_hours = 12
    last_probe_raw = str(extra.get("last_caught_up_probe_at") or "").strip()
    if last_probe_raw:
        try:
            last_probe_dt = datetime.fromisoformat(last_probe_raw.replace("Z", "+00:00"))
            if last_probe_dt.tzinfo is None:
                last_probe_dt = last_probe_dt.replace(tzinfo=timezone.utc)
            if (eff_now - last_probe_dt) < timedelta(hours=probe_hours):
                return True, f"{caught_reason}_cooldown", False
        except ValueError:
            logger.debug("parse last_caught_up_probe_at skipped: %s", last_probe_raw)
    return False, f"{caught_reason}_soft_probe", True


def _record_auto_search_timestamp(task: Any, *, now_utc: datetime) -> None:
    extra = _task_extra(task)
    auto_cfg = dict(extra.get("auto_search") or {}) if isinstance(extra.get("auto_search"), dict) else {}
    auto_cfg["last_auto_search_at"] = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    extra["auto_search"] = auto_cfg
    task.extra_json = json.dumps(extra, ensure_ascii=False)


def run_auto_search_drama_tasks(db: Session, *, now_utc: datetime | None = None) -> dict[str, int]:
    """F-064 + v2.59.0 Stage 2: 定时为开启 extra.auto_search.enabled 的追剧任务自动搜源补全/换链。

    触发策略与冷却规则：
    - `on_missing`：已有正常链接且未封禁时直接跳过；
    - `when_outdated`：已有正常链接且未封禁时，先核对快照/媒体库进度与 TMDB 最新集，已追平且无待等/未达标高画质复查需求时跳过；
    - 当画质策略开启且存在 `pending_episodes` 或近 48h 入库未达 `cutoff_quality` 的集数时，不因追平 TMDB 跳过搜源，按 2–2.5h 适度冷却复查（命中 `high_quality_unavailable_hint=True` 时放宽至 12h 防无效刷源）；
    - 缺链接或链接已封禁时不受冷却窗口限制立即补救。
    """
    from app.models.task import Task
    from app.services.drama_update_progress import load_library_video_cache_rows
    from app.services.system_settings import get_drama_quality_policy

    rows = (
        db.execute(select(Task).where(Task.enabled.is_(True), Task.task_type == "drama"))
        .scalars()
        .all()
    )
    eff_now = now_utc if now_utc is not None else datetime.now(timezone.utc)
    if eff_now.tzinfo is None:
        eff_now = eff_now.replace(tzinfo=timezone.utc)
    global_quality_policy = get_drama_quality_policy(db)

    checked = 0
    updated = 0
    failed = 0
    skipped_cooldown = 0
    skipped_caught_up = 0
    quality_rechecked = 0
    cached_video_rows: list[tuple[int, str, str]] | None = None
    cached_acc_map: dict[str, int] | None = None

    for task in rows:
        cfg = _get_auto_search_cfg(task)
        if not bool(cfg.get("enabled")):
            continue
        trigger = str(cfg.get("trigger") or "both").strip().lower()
        has_url = bool(str(getattr(task, "shareurl", "") or "").strip())
        is_banned = bool(getattr(task, "shareurl_ban", False))
        has_healthy_url = has_url and not is_banned

        if trigger == "on_missing" and has_healthy_url:
            continue

        needs_quality_recheck = False
        q_recheck_reason = ""
        unavailable_hint = False
        if has_healthy_url:
            needs_quality_recheck, q_recheck_reason, unavailable_hint = _task_needs_quality_recheck(
                db,
                task,
                global_policy=global_quality_policy,
                now_utc=eff_now,
            )
            override_interval: int | None = None
            if needs_quality_recheck:
                base_iv = _resolve_auto_search_interval_minutes(cfg)
                if unavailable_hint:
                    override_interval = max(base_iv, 720)
                else:
                    override_interval = min(base_iv, 150) if base_iv > 0 else 0
            in_cooldown, _rem = _is_in_auto_search_cooldown(
                cfg,
                now_utc=eff_now,
                override_interval_minutes=override_interval,
            )
            if in_cooldown:
                skipped_cooldown += 1
                continue

        is_soft_probe = False
        if trigger == "when_outdated" and has_healthy_url:
            if cached_video_rows is None or cached_acc_map is None:
                cached_video_rows, cached_acc_map = load_library_video_cache_rows(db)
            if needs_quality_recheck:
                caught_up, _reason = _is_drama_task_caught_up_with_tmdb(
                    db,
                    task,
                    video_rows=cached_video_rows,
                    acc_id_by_name=cached_acc_map,
                )
                if caught_up:
                    quality_rechecked += 1
                    logger.info(
                        "[shareurl_autoupdate] 集数已追平 TMDB 但触发高画质复查 task_id=%s reason=%s hint=%s",
                        getattr(task, "id", None),
                        q_recheck_reason,
                        unavailable_hint,
                    )
            else:
                should_skip_caught, _gate_reason, is_soft_probe = _evaluate_when_outdated_gate(
                    db,
                    task,
                    video_rows=cached_video_rows,
                    acc_id_by_name=cached_acc_map,
                    now_utc=eff_now,
                )
                if should_skip_caught:
                    skipped_caught_up += 1
                    continue

        checked += 1
        try:
            res = resolve_drama_shareurl_update(
                db,
                task,
                respect_toggle=True,
                trigger="scheduled_batch",
                quality_recheck=needs_quality_recheck,
            )
            _record_auto_search_timestamp(task, now_utc=eff_now)
            if is_soft_probe:
                _record_caught_up_probe_timestamp(task, now_utc=eff_now)
            if res.get("updated"):
                updated += 1
        except Exception as exc:
            failed += 1
            _record_auto_search_timestamp(task, now_utc=eff_now)
            if is_soft_probe:
                _record_caught_up_probe_timestamp(task, now_utc=eff_now)
            logger.warning("追剧任务自动搜源失败 task_id=%s err=%s", getattr(task, "id", None), exc)
    return {
        "checked": checked,
        "updated": updated,
        "failed": failed,
        "skipped_cooldown": skipped_cooldown,
        "skipped_caught_up": skipped_caught_up,
        "quality_rechecked": quality_rechecked,
    }


import threading as _auto_search_threading

_ACTIVE_AUTO_SEARCH_LOCK = _auto_search_threading.Lock()
_ACTIVE_AUTO_SEARCH_TASKS: set[int] = set()


def _get_active_auto_search_lock():
    return _ACTIVE_AUTO_SEARCH_LOCK


def trigger_async_auto_search_for_task(
    task_id: int,
    *,
    action: str = "initial_backfill",
    trigger: str = "auto",
    task_name: str | None = None,
) -> dict[str, Any]:
    """F-073 / R2-80 / R2-81: 在后台线程异步搜源并回填主链接（短事务 + 防重入 + 分阶段心跳可见）。"""
    import os
    import threading
    from app.core.settings import settings

    tid = int(task_id)
    lock = _get_active_auto_search_lock()
    with lock:
        if tid in _ACTIVE_AUTO_SEARCH_TASKS:
            return {
                "ok": True,
                "queued": False,
                "already_running": True,
                "task_id": tid,
                "checked": False,
                "updated": False,
                "message": "该任务已在后台搜源中，请在运行日志「进行中」查看实时进度",
            }
        if settings.environment == "test" or os.environ.get("PYTEST_CURRENT_TEST"):
            return {
                "ok": True,
                "queued": True,
                "already_running": False,
                "task_id": tid,
                "checked": False,
                "updated": False,
                "message": "已提交后台搜源，请在运行日志「进行中」查看实时进度",
            }
        _ACTIVE_AUTO_SEARCH_TASKS.add(tid)

    label_title = str(task_name or "").strip() or f"任务 #{tid}"
    hb_name = f"自动搜源（{label_title}）" if action != "initial_backfill" else f"零链接自动搜源（{label_title}）"

    def _worker() -> None:
        from app.db.session import SessionLocal
        from app.models.task import Task
        from app.services import operation_logs, task_heartbeat

        try:
            with task_heartbeat.start_task(
                f"drama_auto_search:{action}:{tid}",
                kind="drama_auto_search",
                module="drama_auto_search",
                action=action,
                name=hb_name,
                stage="prepare",
                progress="正在初始化搜源上下文",
                timeout_seconds=180.0,
            ) as hb:
                with SessionLocal() as wdb:
                    try:
                        task = wdb.get(Task, tid)
                        if task is None:
                            return
                        res = resolve_drama_shareurl_update(
                            wdb,
                            task,
                            respect_toggle=False,
                            on_progress=lambda stage, progress=None, done=None, total=None: hb.beat(
                                stage, progress=progress, done=done, total=total
                            ),
                            trigger=trigger,
                        )
                        extra = _task_extra(task)
                        auto_cfg = dict(extra.get("auto_search") or {}) if isinstance(extra.get("auto_search"), dict) else {}
                        auto_cfg["pending_initial_search"] = False
                        auto_cfg["last_search_reason"] = str(res.get("reason") or ("updated" if res.get("updated") else "no_result"))
                        extra["auto_search"] = auto_cfg
                        task.extra_json = json.dumps(extra, ensure_ascii=False)
                        wdb.commit()
                        if not res.get("updated"):
                            prefix = "零链接初始搜源" if action == "initial_backfill" else "手动触发自动搜源"
                            reason_val = str(res.get("reason") or "no_candidates")
                            if reason_val == "search_budget_exceeded":
                                summary_text = f"{prefix}检索超预算（单次检索超时，已携带已有结果提前结束），后续将按计划继续追更"
                            elif reason_val == "fetch_timeout":
                                summary_text = f"{prefix}单次检索超时（已跳过超时词并保留已有结果），后续将按计划继续追更"
                            elif reason_val == "circuit_open":
                                summary_text = f"{prefix}全部搜索源处于熔断冷却中（已快速跳过），冷却结束后自动恢复"
                            elif reason_val == "skip_downgrade":
                                summary_text = f"{prefix}已拦截低质量降级候选，保持当前主链不变"
                            else:
                                summary_text = f"{prefix}暂未命中更新（{reason_val}），后续将按计划继续追更"
                            detail_payload = res.get("reason_detail") if isinstance(res.get("reason_detail"), dict) else {}
                            if "progress" not in detail_payload:
                                detail_payload = {
                                    **detail_payload,
                                    "progress": {
                                        "stage": reason_val,
                                        "done": 1,
                                        "total": 1,
                                        "message": summary_text,
                                    },
                                }
                            operation_logs.write_operation_log(
                                None,
                                module="drama_auto_search",
                                action=action,
                                status="partial",
                                trigger=trigger,
                                target_type="task",
                                target_id=str(tid),
                                target_name=str(getattr(task, "taskname", "") or ""),
                                summary=summary_text,
                                detail=detail_payload,
                            )
                    except Exception as exc:
                        wdb.rollback()
                        logger.warning("后台自动搜源失败 task_id=%s action=%s err=%s", tid, action, exc)
                        try:
                            operation_logs.write_operation_log(
                                None,
                                module="drama_auto_search",
                                action=action,
                                status="failed",
                                trigger=trigger,
                                target_type="task",
                                target_id=str(tid),
                                target_name=label_title,
                                summary=f"后台自动搜源异常：{str(exc)[:180]}",
                                error_message=str(exc)[:500],
                            )
                        except Exception as log_exc:
                            logger.debug("write drama_auto_search error log failed: %s", log_exc)
        finally:
            with lock:
                _ACTIVE_AUTO_SEARCH_TASKS.discard(tid)

    from app.services.background_jobs import background_job_manager

    background_job_manager.submit(
        "drama_auto_search",
        lambda _ctx: _worker(),
        name=f"追剧自动搜源:{label_title}",
        dedup_key=f"task:{tid}",
        max_concurrency=2,
    )
    return {"ok": True, "queued": True, "already_running": False, "task_id": tid, "checked": False, "updated": False, "message": "已提交后台搜源，请在运行日志「进行中」查看实时进度"}


# v2.66.0: 统一追剧换链与失效链修复入口（保留 drama_share_repair 模块路径向后兼容）
from app.services.drama_share_repair import repair_banned_drama_tasks  # noqa: E402,F401
