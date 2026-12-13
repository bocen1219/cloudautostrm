"""v3.2.0 监控整理识别升维：目录共识投票（思路 2）与集数结构消歧（思路 3）。

纯内存无外部网络 I/O：
1. `apply_directory_consensus_voting`：同一受管子目录（排除扁平根 `/` 与顶层下载根）内批量识别结果，
   当 `>= 3` 个视频中 `>= 80%` 高置信度锁定同一 TV/动漫 `(media_type, tmdb_id)` 时，对剩余未确认、
   非 `locked=True`、无冲突外剧名且具合法集号的条目自动继承该目录共识作品身份（记录 `consensus_inherited=True`）。
2. `compute_episode_structure_tiebreak_delta` / `apply_episode_structure_tiebreak`：
   当同名多 TMDB 候选分差接近时，依据目录真实视频集数与候选 `media_type` / `number_of_episodes` / 季集数区间
   计算温和决胜微调（`[-0.08, +0.08]`），避免 30 集国产剧被 8 集翻拍版或同名电影抢位。
"""

from __future__ import annotations

from collections import Counter
import logging
import posixpath
import re
from typing import Any

from app.services.media_parser import (
    is_no_vote_collection_dir,
    is_residue_title,
    is_stop_root_dir,
    is_transparent_wrapper_dir,
    normalize_title_key,
    parse_media_path,
)
from app.services.media_parser.types import is_video_filename

logger = logging.getLogger(__name__)
_TIEBREAK_CAP = 0.08
_TIEBREAK_CLOSE_GAP = 0.16


def _get_field(item: Any, name: str, default: Any = None) -> Any:
    if isinstance(item, dict):
        return item.get(name, default)
    return getattr(item, name, default)


def _set_field(item: Any, name: str, value: Any) -> None:
    if isinstance(item, dict):
        item[name] = value
        return
    if hasattr(item, name) or hasattr(item, "__dict__"):
        setattr(item, name, value)


def _safe_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    s = str(raw).strip()
    if s and (s.isdigit() or (s.startswith("-") and s[1:].isdigit())):
        return int(s)
    return None


def _norm_dir(path: str | None) -> str:
    s = str(path or "").strip().replace("\\", "/")
    if not s:
        return ""
    s = "/" + s.strip("/")
    return "" if s == "/" else s


def _item_parent_dir(item: Any) -> str:
    pdir = _norm_dir(_get_field(item, "parent_dir", ""))
    if pdir:
        return pdir
    opath = str(_get_field(item, "origin_path", "") or "").strip().replace("\\", "/")
    if "/" in opath:
        return _norm_dir(posixpath.dirname(opath))
    return ""


def _is_eligible_consensus_dir(dir_path: str, *, source_root: str = "") -> bool:
    """排除扁平根 `/`、顶层下载根 `source_root`、以及分类根/透明包装/合集禁投票目录。"""
    norm_d = _norm_dir(dir_path)
    if not norm_d:
        return False
    norm_root = _norm_dir(source_root)
    if norm_root and norm_d.lower() == norm_root.lower():
        return False
    segs = [s.strip() for s in norm_d.strip("/").split("/") if s.strip()]
    if not segs:
        return False
    leaf = segs[-1]
    if is_stop_root_dir(leaf) or is_transparent_wrapper_dir(leaf) or is_no_vote_collection_dir(leaf):
        return False
    return True


def _extract_valid_episode_no(item: Any, origin_name: str) -> int | None:
    ev = _safe_int(_get_field(item, "episode", None))
    if ev is not None and ev > 0:
        return ev
    ir = parse_media_path(origin_name, parent_dir="", treat_as_path=False)
    if ir.is_extra or ir.is_special:
        return None
    if ir.ep_start is not None and int(ir.ep_start) > 0:
        return int(ir.ep_start)
    return None


_RE_SEASON_TAIL_STRIP = re.compile(
    r"(?:第\s*[0-9一二两三四五六七八九十]{1,3}\s*季|Season\s*0*\d{1,2}|S0*\d{1,2})\s*$",
    re.IGNORECASE,
)


def _has_conflicting_foreign_title(origin_name: str, win_title_keys: set[str]) -> bool:
    """仅看文件名自身清洗出的片名：若明确指向另一部非空非残渣剧名，严禁被目录共识覆写。"""
    if not win_title_keys:
        return False
    ir = parse_media_path(origin_name, parent_dir="", treat_as_path=False)
    ct = str(ir.clean_title or "").strip()
    if not ct or is_residue_title(ct):
        return False
    ck = normalize_title_key(ct)
    if not ck or len(ck) < 2:
        return False
    if ck in win_title_keys:
        return False
    ct_no_season = _RE_SEASON_TAIL_STRIP.sub("", ct).strip()
    if ct_no_season and ct_no_season != ct:
        ck_base = normalize_title_key(ct_no_season)
        if ck_base and ck_base in win_title_keys:
            return False
    return True


def apply_directory_consensus_voting(
    items: list[Any],
    *,
    source_root: str = "",
    min_dir_videos: int = 3,
    quorum_ratio: float = 0.80,
) -> int:
    """思路 2：同受管子目录多数高置信 TV/动漫投票共识，补全剩余未确认合法集数条目，严守 locked/异剧边界。"""
    if not items:
        return 0
    by_dir: dict[str, list[Any]] = {}
    for it in items:
        oname = str(_get_field(it, "origin_name", "") or _get_field(it, "name", "") or "").strip()
        if not oname or not is_video_filename(oname):
            continue
        pdir = _item_parent_dir(it)
        if not _is_eligible_consensus_dir(pdir, source_root=source_root):
            continue
        by_dir.setdefault(pdir.lower(), []).append(it)

    inherited_total = 0
    for grp in by_dir.values():
        if len(grp) < max(3, int(min_dir_videos)):
            continue
        votes: Counter[tuple[str, int]] = Counter()
        exemplars: dict[tuple[str, int], list[Any]] = {}
        for it in grp:
            mt = str(_get_field(it, "media_type", "") or "").strip().lower()
            raw_tid = _get_field(it, "tmdb_id", None)
            status = str(_get_field(it, "status", "") or "").strip().lower()
            needs_confirm = bool(_get_field(it, "needs_confirm", False)) or status in ("needs_confirm", "skipped", "failed")
            conf = _get_field(it, "confidence", None)
            if mt not in ("tv", "anime") or not raw_tid or needs_confirm:
                continue
            tid = _safe_int(raw_tid)
            if tid is None or tid <= 0:
                continue
            if conf is not None and float(conf) > 0.0 and float(conf) < 0.70:
                continue
            key = (mt, tid)
            votes[key] += 1
            exemplars.setdefault(key, []).append(it)

        if not votes:
            continue
        (win_mt, win_tid), win_cnt = votes.most_common(1)[0]
        if (win_cnt / float(len(grp))) < float(quorum_ratio):
            continue

        win_members = exemplars[(win_mt, win_tid)]
        win_title = next((str(_get_field(m, "title", "") or "").strip() for m in win_members if _get_field(m, "title", "")), "")
        win_year = next((_get_field(m, "year", None) for m in win_members if _get_field(m, "year", None)), None)
        win_seasons = {int(_get_field(m, "season")) for m in win_members if _get_field(m, "season", None) is not None}
        win_season = next(iter(win_seasons)) if len(win_seasons) == 1 else None
        win_title_keys = {
            normalize_title_key(str(_get_field(m, k, "") or ""))
            for m in win_members
            for k in ("title", "alt_title")
            if str(_get_field(m, k, "") or "").strip()
        }
        win_title_keys.discard("")

        for it in grp:
            cur_status = str(_get_field(it, "status", "") or "").strip().lower()
            cur_action = str(_get_field(it, "action", "") or "").strip().lower()
            if (
                bool(_get_field(it, "locked", False))
                or bool(_get_field(it, "is_override", False))
                or cur_action == "skip"
                or cur_status == "skipped"
            ):
                continue
            cur_tid = _get_field(it, "tmdb_id", None)
            cur_tid_int = _safe_int(cur_tid)
            cur_confirm = bool(_get_field(it, "needs_confirm", False)) or cur_status == "needs_confirm"
            if cur_tid and not cur_confirm:
                continue
            # 已命中同作品 TMDB ID 却仍标 needs_confirm（如 applied_conflict / 集号冲突保护）时绝不抹平保护锁
            if cur_tid_int == win_tid and cur_confirm:
                continue
            cur_reason_l = str(_get_field(it, "reason", "") or "").lower()
            if "冲突" in cur_reason_l or "conflict" in cur_reason_l:
                continue
            oname = str(_get_field(it, "origin_name", "") or _get_field(it, "name", "") or "").strip()
            ep_no = _extract_valid_episode_no(it, oname)
            if ep_no is None:
                continue
            if _has_conflicting_foreign_title(oname, win_title_keys):
                continue

            _set_field(it, "media_type", win_mt)
            _set_field(it, "tmdb_id", win_tid)
            if win_title:
                _set_field(it, "title", win_title)
            if win_year and not _get_field(it, "year", None):
                _set_field(it, "year", win_year)
            if _get_field(it, "season", None) is None:
                _set_field(it, "season", win_season if win_season is not None else 1)
            if _get_field(it, "episode", None) is None:
                _set_field(it, "episode", ep_no)
            _set_field(it, "needs_confirm", False)
            _set_field(it, "consensus_inherited", True)
            cur_reason = str(_get_field(it, "reason", "") or "").strip()
            note = f"目录共识投票继承 TMDB:{win_tid}"
            if note not in cur_reason:
                _set_field(it, "reason", f"{cur_reason}；{note}" if cur_reason else note)
            inherited_total += 1

    return inherited_total


def apply_prepared_directory_consensus(
    prepared: list[dict[str, Any]],
    *,
    source_root: str = "",
    log: list[str] | None = None,
    min_dir_videos: int = 3,
    quorum_ratio: float = 0.80,
) -> int:
    """在规划层命名渲染之前对 `prepared` 条目执行目录共识投票，确保被救援项完整生成 `status=planned` 与目标路径。"""
    if not prepared:
        return 0
    norm_root = _norm_dir(source_root)
    proxies: list[dict[str, Any]] = []
    donors_by_dir_tid: dict[tuple[str, int], dict[str, Any]] = {}

    for entry in prepared:
        record = entry.get("record")
        rec_name = str(getattr(record, "name", "") or "").strip()
        parent_rel = str(getattr(record, "parent_rel", "") or "").strip().replace("\\", "/")
        if parent_rel:
            full_parent = _norm_dir(posixpath.join(norm_root or "/", parent_rel.strip("/")))
        else:
            full_parent = norm_root
        state = entry.get("state") or {}
        ov = entry.get("override")
        is_locked_or_skip = (
            ov is not None
            or bool(state.get("excluded_by_keyword"))
            or str(entry.get("work_key") or "").startswith("skip|")
        )
        cur_confirm = bool(state.get("needs_confirm", False))
        cur_tid = _safe_int(state.get("tmdb_id"))
        if not is_locked_or_skip and cur_tid and cur_tid > 0 and not cur_confirm:
            donors_by_dir_tid.setdefault((full_parent.lower(), cur_tid), entry)
        proxies.append(
            {
                "origin_name": rec_name,
                "parent_dir": full_parent,
                "media_type": str(entry.get("media_type") or state.get("media_type") or "").strip().lower(),
                "tmdb_id": state.get("tmdb_id"),
                "title": str(state.get("title") or ""),
                "alt_title": str(state.get("alt_title") or ""),
                "year": state.get("year"),
                "season": state.get("season"),
                "episode": state.get("episode"),
                "confidence": state.get("confidence"),
                "needs_confirm": cur_confirm,
                "locked": is_locked_or_skip,
                "is_override": ov is not None,
                "action": "skip" if is_locked_or_skip else "",
                "status": "skipped" if is_locked_or_skip else ("needs_confirm" if cur_confirm else "planned"),
                "reason": str(state.get("reason") or ""),
                "_entry": entry,
            }
        )

    inherited = apply_directory_consensus_voting(
        proxies,
        source_root=source_root,
        min_dir_videos=min_dir_videos,
        quorum_ratio=quorum_ratio,
    )
    if not inherited:
        return 0

    for proxy in proxies:
        if not proxy.get("consensus_inherited"):
            continue
        entry = proxy["_entry"]
        state = entry.get("state")
        if not isinstance(state, dict):
            state = {}
            entry["state"] = state
        win_mt = "tv" if proxy.get("media_type") == "anime" else str(proxy.get("media_type") or "tv")
        win_tid = _safe_int(proxy.get("tmdb_id"))
        win_title = str(proxy.get("title") or "").strip()
        entry["media_type"] = win_mt
        state["media_type"] = win_mt
        state["tmdb_id"] = win_tid
        if win_title:
            state["title"] = win_title
        if proxy.get("year") and not state.get("year"):
            state["year"] = proxy["year"]
        if proxy.get("season") is not None and state.get("season") is None:
            state["season"] = proxy["season"]
        if proxy.get("episode") is not None and state.get("episode") is None:
            state["episode"] = proxy["episode"]
        state["has_explicit_episode"] = True
        state["needs_confirm"] = False
        state["consensus_inherited"] = True
        state["reason"] = str(proxy.get("reason") or "")
        if not state.get("stage") or state.get("stage") == "rule":
            state["stage"] = "tmdb"
        donor = donors_by_dir_tid.get((str(proxy.get("parent_dir") or "").lower(), win_tid or 0))
        if donor is not None:
            if donor.get("details") and not entry.get("details"):
                entry["details"] = donor["details"]
            d_cat = donor.get("category")
            if d_cat and d_cat != "未分类" and (not entry.get("category") or entry.get("category") == "未分类"):
                entry["category"] = d_cat
                entry["category_dir"] = donor.get("category_dir") or d_cat
        if win_title:
            entry["work_key"] = f"{win_mt}|{win_title}"

    if log is not None:
        log.append(f"目录共识投票：为 {inherited} 个未确认文件继承同目录高置信作品身份")
    return inherited


def _extract_candidate_episode_count(candidate: dict[str, Any]) -> int | None:
    iv = _safe_int(candidate.get("number_of_episodes"))
    if iv is not None and iv > 0:
        return iv
    seasons = candidate.get("seasons")
    if isinstance(seasons, list) and seasons:
        total = 0
        for s in seasons:
            if not isinstance(s, dict):
                continue
            sn = _safe_int(s.get("season_number"))
            ec = _safe_int(s.get("episode_count"))
            if sn and sn > 0 and ec and ec > 0:
                total += ec
        if total > 0:
            return total
    return None


def compute_episode_structure_tiebreak_delta(
    candidate: dict[str, Any],
    *,
    dir_episode_count: int | None,
) -> float:
    """思路 3：同名多 TMDB 候选分差接近时，按目录真实视频集数与候选类型/总集数计算温和决胜微调 `[-0.08, +0.08]`。"""
    if dir_episode_count is None or int(dir_episode_count) < 2:
        return 0.0
    d = int(dir_episode_count)
    mt = str(candidate.get("media_type") or "").strip().lower()
    if mt == "movie":
        if d >= 5:
            return -_TIEBREAK_CAP
        if d >= 3:
            return -0.04
        return 0.0
    if mt == "tv":
        ep_cnt = _extract_candidate_episode_count(candidate)
        if ep_cnt is None:
            return 0.03 if d >= 5 else 0.0
        if d >= 15:
            if ep_cnt >= int(d * 0.75):
                return _TIEBREAK_CAP
            if ep_cnt <= max(10, int(d * 0.45)):
                return -_TIEBREAK_CAP
            return 0.04 if abs(ep_cnt - d) <= 6 else 0.0
        if abs(ep_cnt - d) <= 4:
            return 0.05
        if ep_cnt >= d:
            return 0.02
        if ep_cnt < max(2, int(d * 0.5)):
            return -0.05
    return 0.0


def apply_episode_structure_tiebreak(
    scored: list[tuple[float, dict[str, Any]]],
    *,
    dir_episode_count: int | None,
) -> list[tuple[float, dict[str, Any]]]:
    """仅当候选数 >= 2、目录集数 >= 2 且榜首与次席分差 `<= 0.16` 时，对接近候选叠加集数结构微调并重排。"""
    if len(scored) < 2 or dir_episode_count is None or int(dir_episode_count) < 2:
        return scored
    top_score = scored[0][0]
    if (top_score - scored[1][0]) > _TIEBREAK_CLOSE_GAP:
        return scored
    adjusted: list[tuple[float, dict[str, Any]]] = []
    for sc, cand in scored:
        if (top_score - sc) <= _TIEBREAK_CLOSE_GAP:
            delta = compute_episode_structure_tiebreak_delta(cand, dir_episode_count=dir_episode_count)
            adjusted.append((sc + delta, cand))
        else:
            adjusted.append((sc, cand))
    adjusted.sort(key=lambda pair: pair[0], reverse=True)
    return adjusted


__all__ = [
    "apply_directory_consensus_voting",
    "apply_episode_structure_tiebreak",
    "compute_episode_structure_tiebreak_delta",
]
