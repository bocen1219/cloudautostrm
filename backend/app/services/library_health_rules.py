"""v3.1.0 ([P0-1] / [P0-7] / UX31-INV-6): 媒体库健康巡检命名规则与跨剧/跨号隔离 MediaInfo 查找辅助。"""

from __future__ import annotations

from collections import defaultdict
import os
from pathlib import Path
import posixpath
import re
from typing import Any

from app.services.media_parser.types import VIDEO_EXTS as _VIDEO_EXTS

_POSTER_EXACT_NAMES = {"poster.jpg", "folder.jpg", "fanart.jpg"}
_SEASON_DIR_RE = re.compile(r"^(?:season\s*\d+|s\d{1,2}|第\s*\d+\s*季|specials?)$", re.IGNORECASE)

# 剧集规范：支持 S00/S01/S1E01..E1050 及连号 E01-E02 / E01E02，不限制扩展名只为 mkv/mp4（动态对齐 _VIDEO_EXTS）
_TV_STEM_NAMING_RE = re.compile(
    r"^.+[\s._\-][Ss]\d{1,2}[Ee]\d{1,4}(?:(?:[-–~]|[Ee])\d{1,4})?(?:[\s._\-].*)?$"
    r"|^[Ss]\d{1,2}[Ee]\d{1,4}(?:(?:[-–~]|[Ee])\d{1,4})?(?:[\s._\-].*)?$",
    re.IGNORECASE,
)
# 电影规范：支持点号/下划线/短横线年份 (.2024.) 或中英文括号年份 ((2024) / （2024）)；裸空格无括号（如 `某电影 2024.mkv`）不合规
_MOVIE_STEM_YEAR_RE = re.compile(
    r"(?:^.+[._\-](?:19|20)\d{2}(?:[._\-\s]|$)|^.+[\s._\-]?[\(\（](?:19|20)\d{2}[\)\）](?:[\s._\-]|$))",
    re.IGNORECASE,
)
_PARENT_DIR_YEAR_RE = re.compile(r"[\(\（](?:19|20)\d{2}[\)\）]")


def _norm_posix_local(path: str) -> str:
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return "/"
    if not raw.startswith("/"):
        raw = "/" + raw
    norm = posixpath.normpath(raw)
    if norm in ("", "."):
        return "/"
    return norm


def _work_dir_of_path(full_path: str) -> str:
    parent = posixpath.dirname(_norm_posix_local(full_path))
    if not parent or parent == "/":
        return "/"
    base = posixpath.basename(parent)
    if _SEASON_DIR_RE.match(base):
        grand = posixpath.dirname(parent)
        return grand if grand else "/"
    return parent


def _work_base_of_dir(dir_low: str) -> str:
    norm = _norm_posix_local(dir_low).lower()
    if norm == "/":
        return ""
    base = posixpath.basename(norm)
    if _SEASON_DIR_RE.match(base):
        grand = posixpath.dirname(norm)
        return posixpath.basename(grand) if grand and grand != "/" else ""
    return base


def is_valid_video_naming(filename: str, media_kind: str, *, full_path: str = "") -> bool:
    """校验视频命名是否符合媒体库规范（覆盖括号年份、百集番剧与全部 _VIDEO_EXTS 视频封装）。"""
    stem, ext = posixpath.splitext(str(filename or "").strip())
    if ext.lower() not in _VIDEO_EXTS or not stem:
        return False
    if media_kind == "tv":
        return bool(_TV_STEM_NAMING_RE.match(stem))
    if _MOVIE_STEM_YEAR_RE.match(stem):
        return True
    if full_path:
        parent_name = posixpath.basename(posixpath.dirname(_norm_posix_local(full_path)))
        if parent_name and _PARENT_DIR_YEAR_RE.search(parent_name):
            return True
    return False


def index_local_strm_tree_scoped(strm_root: Path) -> dict[str, Any]:
    """一次只读遍历本地 /strm 目录，建立精确相对路径 + 作品目录 + 裸 stem 三级 MediaInfo 索引。"""
    mediainfo_by_rel_path: dict[str, Path] = {}
    mediainfo_by_work_stem: dict[tuple[str, str], list[tuple[str, Path]]] = defaultdict(list)
    mediainfo_by_stem_entries: dict[str, list[tuple[str, str, Path]]] = defaultdict(list)
    mediainfo_by_stem: dict[str, Path] = {}
    local_dir_files: dict[str, set[str]] = defaultdict(set)
    local_work_posters: set[str] = set()
    local_strm_items: list[dict[str, Any]] = []

    if not strm_root.exists() or not strm_root.is_dir():
        return {
            "mediainfo_by_rel_path": mediainfo_by_rel_path,
            "mediainfo_by_work_stem": mediainfo_by_work_stem,
            "mediainfo_by_stem_entries": mediainfo_by_stem_entries,
            "mediainfo_by_stem": mediainfo_by_stem,
            "local_dir_files": local_dir_files,
            "local_work_posters": local_work_posters,
            "local_strm_items": local_strm_items,
        }

    for dirpath, dirnames, filenames in os.walk(strm_root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        cur = Path(dirpath)
        try:
            rel_dir = cur.relative_to(strm_root).as_posix()
        except ValueError:
            rel_dir = ""
        norm_rel_dir = "/" + rel_dir.strip("/") if rel_dir and rel_dir != "." else "/"
        dir_low = norm_rel_dir.lower()
        dir_base_low = cur.name.lower()
        work_base = _work_base_of_dir(dir_low)

        for fn in filenames:
            low = fn.lower()
            local_dir_files[dir_low].add(low)
            if low.endswith("-mediainfo.json"):
                stem_key = low[: -len("-mediainfo.json")]
                file_path = cur / fn
                rel_key = f"{dir_low.rstrip('/')}/{stem_key}"
                mediainfo_by_rel_path[rel_key] = file_path
                if work_base:
                    mediainfo_by_work_stem[(work_base, stem_key)].append((dir_low, file_path))
                mediainfo_by_stem_entries[stem_key].append((dir_low, work_base, file_path))
                mediainfo_by_stem[stem_key] = file_path
            elif low in _POSTER_EXACT_NAMES or (dir_base_low and low == f"{dir_base_low}.jpg"):
                local_work_posters.add(dir_low)
                local_work_posters.add(dir_base_low)
            elif low.endswith(".strm"):
                stem = fn[:-5]
                local_strm_items.append(
                    {
                        "account_name": "local_strm",
                        "full_path": _norm_posix_local(
                            f"{norm_rel_dir}/{stem}.mkv" if "." not in stem else f"{norm_rel_dir}/{stem}"
                        ),
                        "name": stem,
                        "size": None,
                        "from_strm": True,
                    }
                )

    return {
        "mediainfo_by_rel_path": mediainfo_by_rel_path,
        "mediainfo_by_work_stem": mediainfo_by_work_stem,
        "mediainfo_by_stem_entries": mediainfo_by_stem_entries,
        "mediainfo_by_stem": mediainfo_by_stem,
        "local_dir_files": local_dir_files,
        "local_work_posters": local_work_posters,
        "local_strm_items": local_strm_items,
    }


def build_stem_uniqueness_sets(
    videos: list[dict[str, Any]],
    local_idx: dict[str, Any],
) -> tuple[dict[str, set[tuple[str, str]]], dict[str, set[str]]]:
    """合并 entries 与磁盘侧车位置作为唯一性分母，避免单视频漏判多份同名侧车冲突。"""
    entry_dirs_by_stem: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for v in videos:
        stem_low = posixpath.splitext(str(v.get("name") or ""))[0].lower()
        if not stem_low:
            continue
        acc_low = str(v.get("account_name") or "").strip().lower()
        parent_low = posixpath.dirname(_norm_posix_local(str(v.get("full_path") or ""))).lower()
        entry_dirs_by_stem[stem_low].add((acc_low, parent_low))

    sidecar_dirs_by_stem: dict[str, set[str]] = defaultdict(set)
    for stem_key, items in (local_idx.get("mediainfo_by_stem_entries") or {}).items():
        for dir_low, _wb, _path in items:
            sidecar_dirs_by_stem[stem_key].add(dir_low)

    return entry_dirs_by_stem, sidecar_dirs_by_stem


def _sidecar_account_compatible(
    sidecar_dir_low: str,
    *,
    acc_low: str,
    known_accounts: set[str],
) -> bool:
    if not known_accounts or sidecar_dir_low == "/":
        return True
    first_seg = sidecar_dir_low.lstrip("/").split("/", 1)[0]
    if first_seg in known_accounts:
        if acc_low and acc_low != "local_strm" and first_seg != acc_low:
            return False
    return True


def resolve_mediainfo_path(
    video: dict[str, Any],
    local_idx: dict[str, Any],
    *,
    norm_root: str,
    known_accounts: set[str],
    entry_dirs_by_stem: dict[str, set[tuple[str, str]]],
    sidecar_dirs_by_stem: dict[str, set[str]],
) -> Path | None:
    """三级精准 MediaInfo 侧车匹配（严防跨剧/跨账号同名 S01E01 串扰）。"""
    fp = _norm_posix_local(str(video.get("full_path") or ""))
    name = str(video.get("name") or "")
    stem_low = posixpath.splitext(name)[0].lower()
    if not stem_low:
        return None
    acc_low = str(video.get("account_name") or "").strip().lower()
    parent_low = posixpath.dirname(fp).lower()
    work_dir = _work_dir_of_path(fp)
    work_base = posixpath.basename(work_dir).lower() if work_dir != "/" else ""

    by_rel: dict[str, Path] = local_idx.get("mediainfo_by_rel_path") or {}
    by_work: dict[tuple[str, str], list[tuple[str, Path]]] = local_idx.get("mediainfo_by_work_stem") or {}
    by_stem_entries: dict[str, list[tuple[str, str, Path]]] = local_idx.get("mediainfo_by_stem_entries") or {}

    # 1) 精确相对目录 + stem（支持带账号前缀与去 root 前缀）
    cand_dirs: list[str] = [parent_low]
    if acc_low and acc_low != "local_strm":
        prefixed = f"/{acc_low}" if parent_low == "/" else f"/{acc_low}{parent_low}"
        if not parent_low.startswith(f"/{acc_low}/") and parent_low != f"/{acc_low}":
            cand_dirs.insert(0, prefixed)
    if norm_root != "/" and parent_low.startswith(norm_root.lower()):
        stripped = parent_low[len(norm_root) :] or "/"
        cand_dirs.append(stripped)

    for cdir in cand_dirs:
        hit = by_rel.get(f"{cdir.rstrip('/')}/{stem_low}")
        if hit is not None and _sidecar_account_compatible(cdir, acc_low=acc_low, known_accounts=known_accounts):
            return hit

    # 2) 二级：非空作品目录名 + stem（严格校账号前缀与同季目录）
    if work_base:
        raw_cands = by_work.get((work_base, stem_low)) or []
        compat = [
            (d_low, p)
            for d_low, p in raw_cands
            if _sidecar_account_compatible(d_low, acc_low=acc_low, known_accounts=known_accounts)
        ]
        if len(compat) == 1:
            return compat[0][1]
        if len(compat) > 1:
            parent_base = posixpath.basename(parent_low)
            for d_low, p in compat:
                if d_low.endswith(parent_low) or (parent_base and posixpath.basename(d_low) == parent_base):
                    return p
            return None

    # 3) 三级：裸 stem 兜底（[P0-7] 强制铁闸：子目录扫描严禁兜底，仅全库 '/' 且合并分母唯一 + 非空 work_base 一致）
    if norm_root != "/":
        return None
    if len(entry_dirs_by_stem.get(stem_low, set())) > 1:
        return None
    if len(sidecar_dirs_by_stem.get(stem_low, set())) != 1:
        return None
    entries = by_stem_entries.get(stem_low) or []
    if len(entries) != 1:
        return None
    sc_dir_low, sc_work_base, sc_path = entries[0]
    if not _sidecar_account_compatible(sc_dir_low, acc_low=acc_low, known_accounts=known_accounts):
        return None
    if work_base and sc_work_base and work_base != sc_work_base:
        return None
    return sc_path
