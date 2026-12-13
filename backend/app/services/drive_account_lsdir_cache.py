from __future__ import annotations

from datetime import datetime, timezone
import hashlib
import logging
import posixpath
import threading
from typing import Any, Sequence
import unicodedata

from sqlalchemy import case, delete, func, or_, select, text
from sqlalchemy.dialects import mysql as mysql_dialect
from sqlalchemy.dialects import sqlite as sqlite_dialect
from sqlalchemy.orm import Session

from app.core.path_utils import (
    escape_like as _escape_like,
    normalize_parent_path as _normalize_parent_path,
)
from app.models.drive_account_lsdir_cache import DriveAccountLsdirCache

logger = logging.getLogger(__name__)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _join_full_path(parent_path: str, name: str) -> str:
    clean_parent = _normalize_parent_path(parent_path)
    clean_name = str(name or "").strip().strip("/")
    if clean_parent == "/":
        return f"/{clean_name}" if clean_name else "/"
    return f"{clean_parent}/{clean_name}" if clean_name else clean_parent


def is_same_or_child_path(parent_path: str | None, child_path: str | None) -> bool:
    parent = _normalize_parent_path(parent_path)
    child = _normalize_parent_path(child_path)
    return child == parent or child.startswith(f"{parent.rstrip('/')}/")


def is_same_or_parent_path(parent_path: str | None, child_path: str | None) -> bool:
    return is_same_or_child_path(parent_path=parent_path, child_path=child_path)


def is_path_excluded(full_path: str | None, excluded_subtrees: list[str] | tuple[str, ...] | set[str] | None) -> bool:
    normalized = _normalize_parent_path(full_path)
    for raw in excluded_subtrees or ():
        excluded = _normalize_parent_path(raw)
        if is_same_or_child_path(parent_path=excluded, child_path=normalized):
            return True
    return False


def _pick_name(payload: dict[str, Any]) -> str:
    return str(
        payload.get("file_name")
        or payload.get("server_filename")
        or payload.get("fileName")
        or payload.get("name")
        or payload.get("title")
        or payload.get("fid")
        or payload.get("fs_id")
        or ""
    ).strip()


def _pick_fid(payload: dict[str, Any]) -> str:
    return str(payload.get("fid") or payload.get("fs_id") or payload.get("file_id") or payload.get("id") or payload.get("fileId") or "").strip()


def _pick_pick_code(payload: dict[str, Any]) -> str | None:
    val = str(
        payload.get("pickcode")
        or payload.get("pick_code")
        or payload.get("pc")
        or ""
    ).strip()
    return val[:128] if val else None


def _pick_content_hash(payload: dict[str, Any]) -> str | None:
    val = str(
        payload.get("content_hash")
        or payload.get("sha1")
        or payload.get("etag")
        or payload.get("md5")
        or payload.get("contentHash")
        or ""
    ).strip()
    return val[:128] if val else None


def _ci_path_key(path: str | None) -> str:
    """B-10 / P1-R7: MySQL utf8mb4_0900_ai_ci 唯一索引归一化键（NFKD 去重音与 Cf 零宽字符 + 兼容全角/ß casefold + 忽略尾部空格）。"""
    decomposed = unicodedata.normalize("NFKD", str(path or "").rstrip(" "))
    stripped = "".join(ch for ch in decomposed if unicodedata.category(ch) not in ("Mn", "Cf"))
    return stripped.casefold().rstrip(" ")


def _extract_rel_suffix_ci(full_path: str, prefix_norm: str, *, ci_unique: bool) -> str | None:
    """P1-R7 (B-10): 按路径段数切分并比对 _ci_path_key，避免 Straße/Strasse 与 NFD/NFC 变长按字符切片失配。"""
    fp = str(full_path or "")
    pref_with_slash = f"{prefix_norm}/"
    if fp.startswith(pref_with_slash):
        return fp[len(pref_with_slash) :]
    if not ci_unique:
        return None
    prefix_segs = [s for s in prefix_norm.split("/") if s]
    full_segs = [s for s in fp.split("/") if s]
    n_pref = len(prefix_segs)
    if n_pref == 0 or len(full_segs) <= n_pref:
        return None
    cand_prefix = "/" + "/".join(full_segs[:n_pref])
    if _ci_path_key(cand_prefix) == _ci_path_key(prefix_norm):
        return "/".join(full_segs[n_pref:])
    return None


_COLLATION_CACHE_LOCK = threading.Lock()
_COLLATION_CI_CACHE: dict[int, bool] = {}

_DEDUP_DIAG_LOCK = threading.Lock()
_DUPLICATE_PATH_SKIPPED_TOTAL = 0
_DUPLICATE_PATH_SKIPPED_BY_ACCOUNT: dict[int, int] = {}

_UPSERT_BATCH_SIZE = 1000


def clear_dialect_collation_cache() -> None:
    """清除 MySQL 排序规则动态探测缓存（供离线切换 utf8mb4_bin 后或测试调用）。"""
    with _COLLATION_CACHE_LOCK:
        _COLLATION_CI_CACHE.clear()


def get_lsdir_dedup_diagnostics() -> dict[str, Any]:
    """GAP-07: 返回同目录同名双 FID 去重诊断统计。"""
    with _DEDUP_DIAG_LOCK:
        return {
            "duplicate_path_skipped": int(_DUPLICATE_PATH_SKIPPED_TOTAL),
            "by_account": dict(_DUPLICATE_PATH_SKIPPED_BY_ACCOUNT),
        }


def reset_lsdir_dedup_diagnostics() -> None:
    global _DUPLICATE_PATH_SKIPPED_TOTAL
    with _DEDUP_DIAG_LOCK:
        _DUPLICATE_PATH_SKIPPED_TOTAL = 0
        _DUPLICATE_PATH_SKIPPED_BY_ACCOUNT.clear()


def _record_duplicate_path_skipped(account_id: int, skipped: int) -> None:
    global _DUPLICATE_PATH_SKIPPED_TOTAL
    if skipped <= 0:
        return
    with _DEDUP_DIAG_LOCK:
        _DUPLICATE_PATH_SKIPPED_TOTAL += int(skipped)
        aid = int(account_id)
        _DUPLICATE_PATH_SKIPPED_BY_ACCOUNT[aid] = _DUPLICATE_PATH_SKIPPED_BY_ACCOUNT.get(aid, 0) + int(skipped)


def _remote_dt_sort_key(value: Any) -> float:
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc).timestamp()
        return value.astimezone(timezone.utc).timestamp()
    return float("-inf")


def _lsdir_item_winner_key(item: dict[str, Any]) -> tuple[int, int, float, str]:
    """GAP-07 确定性消歧全序：目录优先 > 体积较大 > mtime 较新 > fid 字典序较大。"""
    is_dir_rank = 1 if bool(item.get("is_dir")) else 0
    raw_sz = item.get("size")
    size_rank = int(raw_sz) if (raw_sz is not None and not isinstance(raw_sz, bool)) else -1
    mtime_rank = _remote_dt_sort_key(item.get("updated_at_remote"))
    fid_rank = str(item.get("fid") or "")
    return (is_dir_rank, size_rank, mtime_rank, fid_rank)


def deduplicate_lsdir_batch_items(
    items: Sequence[dict[str, Any]],
    *,
    ci_unique: bool,
    account_id: int | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """GAP-07: 同目录双 FID 确定性批内去重（与输入顺序无关，100% 幂等）。"""
    winners: dict[str, dict[str, Any]] = {}
    skipped = 0
    for item in items:
        raw_path = str(item.get("full_path") or "")
        dedup_key = _ci_path_key(raw_path) if ci_unique else raw_path
        prev = winners.get(dedup_key)
        if prev is None:
            winners[dedup_key] = item
            continue
        skipped += 1
        if _lsdir_item_winner_key(item) > _lsdir_item_winner_key(prev):
            winners[dedup_key] = item
    if skipped > 0 and account_id is not None:
        _record_duplicate_path_skipped(int(account_id), skipped)
        logger.warning(
            "lsdir_cache duplicate_path_skipped=%d account_id=%s (deterministic GAP-07 dedup applied)",
            skipped,
            account_id,
        )
    return list(winners.values()), skipped


def _is_ci_unique_dialect(db: Session) -> bool:
    """P3-2: 动态探测当前 DB 方言与 `drive_account_lsdir_cache.full_path` 真实排序规则。

    - SQLite / PostgreSQL 等返回 False；
    - MySQL / MariaDB 探测 `information_schema.COLUMNS.COLLATION_NAME`：
      仅 `*_ci` 返回 True（启用 `_ci_path_key`）；已离线切 `utf8mb4_bin` / `*_cs` 自动返回 False。
    """
    bind = getattr(db, "bind", None)
    if bind is None:
        try:
            bind = db.connection().engine
        except Exception as exc:
            logger.debug("lsdir_cache dialect inspect fallback: %s", exc)
            return False
    dialect_name = str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    if not dialect_name.startswith(("mysql", "mariadb")):
        return False
    cache_key = id(bind)
    with _COLLATION_CACHE_LOCK:
        cached = _COLLATION_CI_CACHE.get(cache_key)
    if cached is not None:
        return cached
    is_ci = True
    try:
        row = db.execute(
            text(
                "SELECT COLLATION_NAME FROM information_schema.COLUMNS "
                "WHERE TABLE_SCHEMA = DATABASE() "
                "AND TABLE_NAME = 'drive_account_lsdir_cache' "
                "AND COLUMN_NAME = 'full_path' LIMIT 1"
            )
        ).first()
        if row and row[0]:
            coll = str(row[0]).strip().lower()
            is_ci = coll.endswith("_ci")
    except Exception as exc:
        logger.debug("lsdir_cache MySQL collation probe fallback to ci=True: %s", exc)
        is_ci = True
    with _COLLATION_CACHE_LOCK:
        if len(_COLLATION_CI_CACHE) > 32:
            _COLLATION_CI_CACHE.clear()
        _COLLATION_CI_CACHE[cache_key] = is_ci
    return is_ci


def _bool_is_dir(payload: dict[str, Any]) -> bool:
    for key in ("is_dir", "dir", "is_folder", "folder", "isFolder"):
        value = payload.get(key)
        if isinstance(value, bool):
            return value
        if isinstance(value, int):
            return value == 1
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in {"1", "true", "yes", "folder", "dir"}:
                return True
            if normalized in {"0", "false", "no", "file"}:
                return False
    return False


def _pick_size(payload: dict[str, Any]) -> int | None:
    value = payload.get("size")
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        logger.debug("lsdir_cache parse size skipped value=%r: %s", value, exc)
        return None


def _pick_children_count(payload: dict[str, Any]) -> int | None:
    if payload.get("include_items") is not None:
        try:
            return int(payload.get("include_items"))
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse include_items skipped: %s", exc)
    for key in ("children_count", "child_count", "child_cnt", "count", "cnt", "total"):
        value = payload.get(key)
        if value is None:
            continue
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse %s skipped: %s", key, exc)
            continue
    file_count = None
    dir_count = None
    for key in ("file_count", "file_cnt", "files", "fileCount", "fileCnt", "sub_file_cnt", "subFileCount"):
        value = payload.get(key)
        if value is None:
            continue
        try:
            file_count = int(value)
            break
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse %s skipped: %s", key, exc)
            continue
    for key in ("dir_count", "dir_cnt", "dirs", "dirCount", "dirCnt", "sub_dir_cnt", "subDirCount"):
        value = payload.get(key)
        if value is None:
            continue
        try:
            dir_count = int(value)
            break
        except (TypeError, ValueError) as exc:
            logger.debug("lsdir_cache parse %s skipped: %s", key, exc)
            continue
    if file_count is None and dir_count is None:
        return None
    return int((file_count or 0) + (dir_count or 0))


def _parse_remote_datetime(value: Any) -> datetime | None:
    if value is None or value == "" or isinstance(value, bool):
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, (int, float)):
        ts = float(value)
        if ts <= 0:
            return None
        if ts > 1_000_000_000_000:
            ts = ts / 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OSError, OverflowError, ValueError) as exc:
            logger.debug("lsdir_cache parse timestamp skipped ts=%r: %s", ts, exc)
            return None
    text = str(value).strip()
    if not text:
        return None
    if text.lstrip("-+").replace(".", "", 1).isdigit():
        try:
            return _parse_remote_datetime(float(text))
        except ValueError as exc:
            logger.debug("lsdir_cache parse numeric datetime skipped: %s", exc)
            return None
    normalized = text.replace("Z", "+00:00")
    for candidate in (normalized, normalized.replace(" ", "T", 1)):
        try:
            return datetime.fromisoformat(candidate)
        except ValueError as exc:
            logger.debug("lsdir_cache parse iso datetime skipped candidate=%r: %s", candidate, exc)
            continue
    return None


def normalize_lsdir_items(parent_path: str, items: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    normalized_parent = _normalize_parent_path(parent_path)
    result: list[dict[str, Any]] = []
    for raw in items or []:
        if not isinstance(raw, dict):
            continue
        fid = _pick_fid(raw)
        name = _pick_name(raw)
        if not fid or not name:
            continue
        is_dir = _bool_is_dir(raw)
        if is_dir and name in ("_cloudautostrm_play_tmp", ".cloudautostrm_play_tmp"):
            continue
        result.append(
            {
                "fid": fid,
                "pick_code": _pick_pick_code(raw),
                "content_hash": _pick_content_hash(raw),
                "name": name,
                "is_dir": is_dir,
                "size": _pick_size(raw),
                "children_count": _pick_children_count(raw),
                "updated_at_remote": _parse_remote_datetime(
                    raw.get("updated_at") or raw.get("update_time") or raw.get("mtime") or raw.get("modified_at")
                ),
                "full_path": _join_full_path(normalized_parent, name),
            }
        )
    return result


def delete_drive_account_lsdir_cache_by_account(db: Session, account_id: int) -> int:
    res = db.execute(delete(DriveAccountLsdirCache).where(DriveAccountLsdirCache.account_id == int(account_id)))
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def delete_drive_account_lsdir_cache_by_path(db: Session, *, account_id: int, full_path: str) -> int:
    path = _normalize_parent_path(full_path)
    if path == "/":
        return 0
    res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.full_path == path,
        )
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def delete_drive_account_lsdir_cache_subtree_by_path(db: Session, *, account_id: int, full_path: str) -> int:
    path = _normalize_parent_path(full_path)
    if path == "/":
        return 0
    # v2.50.0 (B-12): 转义 SQL LIKE 通配符（_ / % / \），严禁删 /影视/2024_Temp 时波及兄弟目录 /影视/2024-Temp
    like_prefix = f"{_escape_like(path)}/%"
    res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            (DriveAccountLsdirCache.full_path == path)
            | (DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\")),
        )
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def _delete_drive_account_lsdir_cache_descendants_by_path(db: Session, *, account_id: int, full_path: str) -> int:
    path = _normalize_parent_path(full_path)
    if path == "/":
        return 0
    like_prefix = f"{_escape_like(path)}/%"
    res = db.execute(
        delete(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"),
        )
    )
    db.flush()
    return int(getattr(res, "rowcount", 0) or 0)


def _delete_drive_account_lsdir_cache_duplicates_by_fid(
    db: Session,
    *,
    account_id: int,
    fid_to_full_path: dict[str, str],
) -> None:
    if not fid_to_full_path:
        return
    fid_keys = list(fid_to_full_path.keys())
    rows: list[DriveAccountLsdirCache] = []
    for start_idx in range(0, len(fid_keys), 300):
        chunk = fid_keys[start_idx : start_idx + 300]
        rows.extend(
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.fid.in_(chunk),
                )
            )
            .scalars()
            .all()
        )
    for row in rows:
        target_path = fid_to_full_path.get(str(row.fid or ""))
        current_path = str(row.full_path or "")
        if not target_path or current_path == target_path:
            continue
        if bool(getattr(row, "is_dir", False)):
            delete_drive_account_lsdir_cache_subtree_by_path(
                db,
                account_id=int(account_id),
                full_path=current_path,
            )
        else:
            delete_drive_account_lsdir_cache_by_path(
                db,
                account_id=int(account_id),
                full_path=current_path,
            )


def _migrate_renamed_directory_descendants(
    db: Session,
    *,
    account_id: int,
    old_full_path: str,
    new_full_path: str,
) -> int:
    """v2.46.1: 目录改名时批量迁移后代路径前缀，避免整棵 PB 子树被删除重建。"""
    old_norm = _normalize_parent_path(old_full_path)
    new_norm = _normalize_parent_path(new_full_path)
    if old_norm == "/" or new_norm == "/" or old_norm == new_norm:
        return 0
    like_prefix = f"{_escape_like(old_norm)}/%"
    migrated = 0
    last_id = 0
    while True:
        batch = (
            db.execute(
                select(DriveAccountLsdirCache)
                .where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.id > last_id,
                    DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"),
                )
                .order_by(DriveAccountLsdirCache.id.asc())
                .limit(500)
            )
            .scalars()
            .all()
        )
        if not batch:
            break
        last_id = int(batch[-1].id)
        batch_ids = [int(r.id) for r in batch if r.id is not None]
        ci_unique = _is_ci_unique_dialect(db)

        def _extract_rel_suffix(full_p: str) -> str | None:
            return _extract_rel_suffix_ci(full_p, old_norm, ci_unique=ci_unique)

        candidate_new_paths: list[str] = []
        for r in batch:
            rel_suf = _extract_rel_suffix(str(r.full_path or ""))
            if rel_suf is not None:
                candidate_new_paths.append(f"{new_norm}/{rel_suf}")
        existing_targets: set[str] = set()
        for start_idx in range(0, len(candidate_new_paths), 300):
            chunk = candidate_new_paths[start_idx : start_idx + 300]
            conflict_stmt = select(DriveAccountLsdirCache.full_path).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path.in_(chunk),
            )
            if batch_ids:
                # B-10: 排除本批待迁移行自身，防止 MySQL utf8mb4_0900_ai_ci 仅改大小写时命中自身并自删全部后代
                conflict_stmt = conflict_stmt.where(~DriveAccountLsdirCache.id.in_(batch_ids))
            for p in db.execute(conflict_stmt).scalars().all():
                p_str = str(p)
                existing_targets.add(_ci_path_key(p_str) if ci_unique else p_str)
        for row in batch:
            rel_suf = _extract_rel_suffix(str(row.full_path or ""))
            if rel_suf is None:
                continue
            target_path = f"{new_norm}/{rel_suf}"
            target_key = _ci_path_key(target_path) if ci_unique else target_path
            if target_key in existing_targets:
                db.delete(row)
            else:
                row.full_path = target_path
                existing_targets.add(target_key)
                migrated += 1
        db.flush()
    return migrated


def relocate_lsdir_cache_entry(
    db: Session,
    *,
    account_id: int,
    old_full_path: str,
    new_full_path: str,
    new_parent_fid: str | None = None,
    is_dir: bool = False,
) -> int:
    """v2.56.0: 云端移动文件/目录成功后同步迁移本地 lsdir_cache（含后代子树与 MySQL CI 冲突安全处理）。"""
    old_norm = _normalize_parent_path(old_full_path)
    new_norm = _normalize_parent_path(new_full_path)
    if old_norm == "/" or new_norm == "/" or old_norm == new_norm:
        return 0
    moved = 0
    row = db.execute(
        select(DriveAccountLsdirCache).where(
            DriveAccountLsdirCache.account_id == int(account_id),
            DriveAccountLsdirCache.full_path == old_norm,
        )
    ).scalar_one_or_none()
    if row is not None:
        # 清理可能冲突的目标既有旧行
        conflict = db.execute(
            select(DriveAccountLsdirCache).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.full_path == new_norm,
                DriveAccountLsdirCache.id != row.id,
            )
        ).scalar_one_or_none()
        if conflict is not None:
            db.delete(conflict)
            db.flush()
        row.full_path = new_norm
        row.name = posixpath.basename(new_norm)
        if new_parent_fid is not None and str(new_parent_fid).strip():
            row.parent_fid = str(new_parent_fid).strip()
        row.scanned_at = _utcnow()
        moved += 1
        db.flush()
    if is_dir:
        # m-13 / P1-R7: 迁入非同源目标目录前先清空目标路径下残余旧后代，并在 CI 方言下做大小写/重音不敏感祖先校验
        ci_unique = _is_ci_unique_dialect(db)
        is_case_only_same_dir = ci_unique and (_ci_path_key(old_norm) == _ci_path_key(new_norm))
        new_is_ancestor_of_old = (
            is_same_or_child_path(parent_path=_ci_path_key(new_norm), child_path=_ci_path_key(old_norm))
            if ci_unique
            else is_same_or_child_path(parent_path=new_norm, child_path=old_norm)
        )
        if not is_case_only_same_dir and not new_is_ancestor_of_old:
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.like(f"{_escape_like(new_norm)}/%", escape="\\"),
                )
            )
            db.flush()
        moved += _migrate_renamed_directory_descendants(
            db,
            account_id=int(account_id),
            old_full_path=old_norm,
            new_full_path=new_norm,
        )
    return moved


def _list_drive_account_lsdir_direct_children_by_path(
    db: Session,
    *,
    account_id: int,
    parent_path: str,
) -> list[DriveAccountLsdirCache]:
    normalized_parent = _normalize_parent_path(parent_path)
    if normalized_parent == "/":
        # v2.46.1: 仅查询顶层直系子项，禁止全表拉取 PB 级账户缓存
        rows = (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.like("/%"),
                    ~DriveAccountLsdirCache.full_path.like("/%/%"),
                )
            )
            .scalars()
            .all()
        )
    else:
        like_prefix = f"{_escape_like(normalized_parent)}/%"
        nested_prefix = f"{_escape_like(normalized_parent)}/%/%"
        rows = (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"),
                    ~DriveAccountLsdirCache.full_path.like(nested_prefix, escape="\\"),
                )
            )
            .scalars()
            .all()
        )
    result: list[DriveAccountLsdirCache] = []
    for row in rows:
        full_path = _normalize_parent_path(getattr(row, "full_path", None))
        if _normalize_parent_path(posixpath.dirname(full_path) or "/") != normalized_parent:
            continue
        result.append(row)
    return result


def _list_drive_account_lsdir_rows_for_upsert(
    db: Session,
    *,
    account_id: int,
    full_paths: list[str] | None,
    fids: list[str] | None,
) -> list[DriveAccountLsdirCache]:
    path_values = list(dict.fromkeys(str(item or "").strip() for item in (full_paths or []) if str(item or "").strip()))
    fid_values = list(dict.fromkeys(str(item or "").strip() for item in (fids or []) if str(item or "").strip()))
    if not path_values and not fid_values:
        return []
    # v2.46.1: 按 300 切片分批查询，杜绝单目录超千文件触发 SQLite SQL 变量上限
    seen_ids: set[int] = set()
    out: list[DriveAccountLsdirCache] = []
    for start_idx in range(0, len(path_values), 300):
        chunk = path_values[start_idx : start_idx + 300]
        for row in (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.in_(chunk),
                )
            )
            .scalars()
            .all()
        ):
            rid = int(row.id)
            if rid not in seen_ids:
                seen_ids.add(rid)
                out.append(row)
    for start_idx in range(0, len(fid_values), 300):
        chunk = fid_values[start_idx : start_idx + 300]
        for row in (
            db.execute(
                select(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.fid.in_(chunk),
                )
            )
            .scalars()
            .all()
        ):
            rid = int(row.id)
            if rid not in seen_ids:
                seen_ids.add(rid)
                out.append(row)
    return out


def _delete_stale_lsdir_subtrees(
    db: Session,
    *,
    account_id: int,
    stale_ids: list[int],
    stale_exact_paths: set[str],
    stale_subtree_roots: set[str],
    use_binary_range: bool,
) -> None:
    if stale_ids:
        for start_idx in range(0, len(stale_ids), 500):
            chunk = stale_ids[start_idx : start_idx + 500]
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.id.in_(chunk),
                )
            )
    if stale_exact_paths:
        exact_list = sorted(stale_exact_paths)
        for start_idx in range(0, len(exact_list), 300):
            chunk = exact_list[start_idx : start_idx + 300]
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.in_(chunk),
                )
            )
    for root_path in sorted(stale_subtree_roots):
        norm_root = _normalize_parent_path(root_path)
        if norm_root == "/":
            continue
        if use_binary_range:
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path > f"{norm_root}/",
                    DriveAccountLsdirCache.full_path < f"{norm_root}0",
                )
            )
        else:
            db.execute(
                delete(DriveAccountLsdirCache).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.like(f"{_escape_like(norm_root)}/%", escape="\\"),
                )
            )


def _reclaim_stale_children_in_lsdir_cache(
    db: Session,
    *,
    account_id: int,
    normalized_parent: str,
    active_direct_paths: set[str],
    active_dir_paths: set[str],
    pre_parent_rows: list[tuple[int, str, bool]],
) -> None:
    """v2.46.2: O(D log N) B-tree 跳扫差集回收，彻底根治 PB 级大库单目录全表扫描导致的 DB 锁卡死。

    - Phase 1: 通过 (account_id, parent_fid) 复合索引 O(K) 对比直系子项（SQLite/MySQL 均 <0.2ms）。
    - Phase 2 (SQLite BINARY 排序): 在 (account_id, full_path) 唯一 B-tree 索引上做跳扫（LIMIT 1 步进），
      遇有效子目录直接 `>= first_child + "0"` 一次跳过其下全部十万级后代，同时 100% 清理缺目录行的深层孤儿。
    - Phase 2 (MySQL 8.0): 常规稳态扫盘由 Phase 1 完成；仅当该 parent_fid 此前无缓存行（首扫/目录重建/历史孤儿）
      时按游标分页补扫差集。
    """
    stale_ids: list[int] = []
    stale_exact_paths: set[str] = set()
    stale_subtree_roots: set[str] = set()
    parent_prefix = "/" if normalized_parent == "/" else f"{normalized_parent}/"

    # Phase 1: 索引直系子项差集（双库通用 O(K)；MySQL 下按大小写/尾空格不敏感键比对防误删同音异写）
    ci_unique = _is_ci_unique_dialect(db)
    active_direct_lookup = {_ci_path_key(p) for p in active_direct_paths} if ci_unique else active_direct_paths
    active_dir_lookup = {_ci_path_key(p) for p in active_dir_paths} if ci_unique else active_dir_paths

    for row_id, raw_path, was_dir in pre_parent_rows:
        rp = _normalize_parent_path(raw_path)
        if rp == normalized_parent:
            continue
        if normalized_parent != "/" and not rp.startswith(parent_prefix):
            continue
        rp_key = _ci_path_key(rp) if ci_unique else rp
        if rp_key not in active_direct_lookup:
            stale_ids.append(int(row_id))
            if bool(was_dir):
                stale_subtree_roots.add(rp)
        elif bool(was_dir) and rp_key not in active_dir_lookup:
            stale_subtree_roots.add(rp)

    bind = db.bind
    dialect_name = str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    use_binary_range = dialect_name == "sqlite"

    if use_binary_range:
        # Phase 2 (SQLite): (account_id, full_path) B-tree 跳扫，单次索引寻址跳过整个有效子树
        upper_bound = "0" if normalized_parent == "/" else f"{normalized_parent}0"
        cursor = parent_prefix
        inclusive = False
        max_steps = 200_000
        for _ in range(max_steps):
            lower_cond = (
                DriveAccountLsdirCache.full_path >= cursor
                if inclusive
                else DriveAccountLsdirCache.full_path > cursor
            )
            raw_found = db.execute(
                select(DriveAccountLsdirCache.full_path)
                .where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    lower_cond,
                    DriveAccountLsdirCache.full_path < upper_bound,
                )
                .order_by(DriveAccountLsdirCache.full_path.asc())
                .limit(1)
            ).scalar_one_or_none()
            if raw_found is None:
                break
            raw_text = str(raw_found)
            row_path = _normalize_parent_path(raw_text)
            if row_path == normalized_parent:
                cursor = raw_text
                inclusive = False
                continue
            if normalized_parent == "/":
                rel = row_path.lstrip("/")
                first_seg = rel.split("/", 1)[0]
                first_child_path = f"/{first_seg}" if first_seg else "/"
            else:
                if not row_path.startswith(parent_prefix):
                    cursor = raw_text
                    inclusive = False
                    continue
                rel = row_path[len(parent_prefix):]
                first_seg = rel.split("/", 1)[0]
                first_child_path = f"{normalized_parent}/{first_seg}" if first_seg else normalized_parent

            if row_path == first_child_path:
                if first_child_path not in active_direct_paths:
                    stale_exact_paths.add(first_child_path)
                    stale_subtree_roots.add(first_child_path)
                elif first_child_path not in active_dir_paths:
                    stale_subtree_roots.add(first_child_path)
                cursor = raw_text
                inclusive = False
            else:
                if first_child_path not in active_direct_paths:
                    stale_exact_paths.add(first_child_path)
                    stale_subtree_roots.add(first_child_path)
                elif first_child_path not in active_dir_paths:
                    stale_subtree_roots.add(first_child_path)
                # 跳越 first_child_path/ 下全部后代：'/' (0x2F) < '0' (0x30)，严格单调前进
                next_jump = f"{first_child_path}0"
                if next_jump > raw_text:
                    cursor = next_jump
                    inclusive = True
                else:
                    cursor = raw_text
                    inclusive = False

        _delete_stale_lsdir_subtrees(
            db,
            account_id=int(account_id),
            stale_ids=stale_ids,
            stale_exact_paths=stale_exact_paths,
            stale_subtree_roots=stale_subtree_roots,
            use_binary_range=True,
        )
        return

    # MySQL / 其他方言：先执行 Phase 1 删除；仅当该 parent_fid 尚无存量直系记录（首扫/目录重建）时补做一次孤儿回收
    if not pre_parent_rows:
        like_prefix = f"{_escape_like(normalized_parent)}/%" if normalized_parent != "/" else None
        last_scan_id = 0
        while True:
            stmt = select(DriveAccountLsdirCache.id, DriveAccountLsdirCache.full_path).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.id > last_scan_id,
            )
            if like_prefix is not None:
                stmt = stmt.where(DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"))
            proj_batch = db.execute(stmt.order_by(DriveAccountLsdirCache.id.asc()).limit(2000)).all()
            if not proj_batch:
                break
            last_scan_id = int(proj_batch[-1][0])
            for row_id, raw_full_path in proj_batch:
                row_path = _normalize_parent_path(raw_full_path)
                if row_path == normalized_parent:
                    continue
                if normalized_parent == "/":
                    rel = row_path.lstrip("/")
                    first_seg = rel.split("/", 1)[0]
                    first_child_path = f"/{first_seg}" if first_seg else "/"
                else:
                    rel = _extract_rel_suffix_ci(row_path, normalized_parent, ci_unique=ci_unique)
                    if rel is None:
                        continue
                    first_seg = rel.split("/", 1)[0]
                    first_child_path = f"{normalized_parent}/{first_seg}" if first_seg else normalized_parent
                first_child_key = _ci_path_key(first_child_path) if ci_unique else first_child_path
                if first_child_key not in active_direct_lookup:
                    stale_ids.append(int(row_id))
                elif (
                    (_ci_path_key(row_path) != first_child_key if ci_unique else row_path != first_child_path)
                    and first_child_key not in active_dir_lookup
                ):
                    stale_ids.append(int(row_id))

    _delete_stale_lsdir_subtrees(
        db,
        account_id=int(account_id),
        stale_ids=stale_ids,
        stale_exact_paths=stale_exact_paths,
        stale_subtree_roots=stale_subtree_roots,
        use_binary_range=False,
    )


def compact_lsdir_cache_fid(raw_fid: str | None, drive_type: str | None = None) -> str:
    """对超过 120 字符的路径型 fid 做确定性 `olp:<sha1>` 摘要（播放解析侧按 full_path 还原）。"""
    fid_str = str(raw_fid or "")
    if len(fid_str) <= 120:
        return fid_str
    if str(drive_type or "").strip().lower() == "openlist" or fid_str.startswith("/"):
        norm = "/" + posixpath.normpath(fid_str).strip("/")
        return f"olp:{hashlib.sha1(norm.encode('utf-8')).hexdigest()}"
    return fid_str[:128]


def _bulk_upsert_lsdir_rows_sql(
    db: Session,
    *,
    account_id: int,
    drive_type: str | None,
    parent_fid_str: str,
    prune_missing: bool,
    normalized_items: list[dict[str, Any]],
    now: datetime,
    batch_size: int = _UPSERT_BATCH_SIZE,
) -> bool:
    """v2.66.0 Phase-1: SQLite ON CONFLICT / MySQL ON DUPLICATE KEY UPDATE 按 1,000 行分批原生写。"""
    if not normalized_items:
        return True
    bind = getattr(db, "bind", None)
    if bind is None:
        try:
            bind = db.connection().engine
        except Exception as exc:
            logger.debug("lsdir_cache bulk upsert dialect inspect failed: %s", exc)
            return False
    dialect_name = str(getattr(getattr(bind, "dialect", None), "name", "") or "").lower()
    if dialect_name != "sqlite" and not dialect_name.startswith(("mysql", "mariadb")):
        return False

    table = DriveAccountLsdirCache.__table__
    eff_drive = str(drive_type or "").strip() or None
    force_parent_fid = bool(parent_fid_str or prune_missing)
    rows_payload: list[dict[str, Any]] = []
    for item in normalized_items:
        rows_payload.append(
            {
                "account_id": int(account_id),
                "drive_type": eff_drive,
                "parent_fid": parent_fid_str,
                "fid": str(item["fid"]),
                "pick_code": str(item["pick_code"])[:128] if item.get("pick_code") else None,
                "content_hash": str(item["content_hash"])[:128] if item.get("content_hash") else None,
                "full_path": str(item["full_path"]),
                "name": str(item["name"]),
                "is_dir": bool(item["is_dir"]),
                "size": item["size"],
                "updated_at_remote": item["updated_at_remote"],
                "children_count": item["children_count"],
                "scanned_at": now,
                "created_at": now,
                "updated_at": now,
            }
        )

    eff_batch = max(100, min(2000, int(batch_size or _UPSERT_BATCH_SIZE)))
    for start in range(0, len(rows_payload), eff_batch):
        chunk = rows_payload[start : start + eff_batch]
        if dialect_name == "sqlite":
            stmt = sqlite_dialect.insert(table).values(chunk)
            parent_expr = (
                stmt.excluded.parent_fid
                if force_parent_fid
                else func.coalesce(table.c.parent_fid, stmt.excluded.parent_fid)
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["account_id", "full_path"],
                set_={
                    "drive_type": stmt.excluded.drive_type,
                    "parent_fid": parent_expr,
                    "fid": stmt.excluded.fid,
                    "pick_code": func.coalesce(stmt.excluded.pick_code, table.c.pick_code),
                    "content_hash": func.coalesce(stmt.excluded.content_hash, table.c.content_hash),
                    "name": stmt.excluded.name,
                    "is_dir": stmt.excluded.is_dir,
                    "size": stmt.excluded.size,
                    "updated_at_remote": stmt.excluded.updated_at_remote,
                    "children_count": stmt.excluded.children_count,
                    "scanned_at": stmt.excluded.scanned_at,
                    "updated_at": stmt.excluded.updated_at,
                },
            )
            db.execute(stmt)
        else:
            stmt = mysql_dialect.insert(table).values(chunk)
            parent_expr = (
                stmt.inserted.parent_fid
                if force_parent_fid
                else func.coalesce(table.c.parent_fid, stmt.inserted.parent_fid)
            )
            stmt = stmt.on_duplicate_key_update(
                drive_type=stmt.inserted.drive_type,
                parent_fid=parent_expr,
                fid=stmt.inserted.fid,
                pick_code=func.coalesce(stmt.inserted.pick_code, table.c.pick_code),
                content_hash=func.coalesce(stmt.inserted.content_hash, table.c.content_hash),
                full_path=stmt.inserted.full_path,
                name=stmt.inserted.name,
                is_dir=stmt.inserted.is_dir,
                size=stmt.inserted.size,
                updated_at_remote=stmt.inserted.updated_at_remote,
                children_count=stmt.inserted.children_count,
                scanned_at=stmt.inserted.scanned_at,
                updated_at=stmt.inserted.updated_at,
            )
            db.execute(stmt)
    db.flush()
    return True


def _detect_renamed_dirs_for_batch(
    db: Session,
    *,
    account_id: int,
    normalized_items: list[dict[str, Any]],
    ci_unique: bool,
) -> dict[str, str]:
    """在批量 SQL Upsert 前精准识别已存同 fid 目录的改名/移动映射，保留子树无损迁移能力。"""
    dir_fids = [str(it["fid"]) for it in normalized_items if bool(it.get("is_dir")) and str(it.get("fid") or "").strip()]
    if not dir_fids:
        return {}
    new_path_by_fid = {str(it["fid"]): str(it["full_path"]) for it in normalized_items if bool(it.get("is_dir"))}
    renamed_pairs: dict[str, str] = {}
    for start in range(0, len(dir_fids), 300):
        chunk = dir_fids[start : start + 300]
        rows = db.execute(
            select(DriveAccountLsdirCache.fid, DriveAccountLsdirCache.full_path, DriveAccountLsdirCache.is_dir).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                DriveAccountLsdirCache.fid.in_(chunk),
                DriveAccountLsdirCache.is_dir.is_(True),
            )
        ).all()
        for old_fid, old_fp, _old_is_dir in rows:
            nf = new_path_by_fid.get(str(old_fid or ""))
            of = str(old_fp or "")
            if nf and of and of != nf:
                renamed_pairs[of] = nf
    if ci_unique:
        dir_paths = [str(it["full_path"]) for it in normalized_items if bool(it.get("is_dir"))]
        for start in range(0, len(dir_paths), 300):
            chunk = dir_paths[start : start + 300]
            rows = db.execute(
                select(DriveAccountLsdirCache.fid, DriveAccountLsdirCache.full_path).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.full_path.in_(chunk),
                    DriveAccountLsdirCache.is_dir.is_(True),
                )
            ).all()
            for old_fid, old_fp in rows:
                nf = new_path_by_fid.get(str(old_fid or ""))
                of = str(old_fp or "")
                if nf and of and of != nf:
                    renamed_pairs[of] = nf
    return renamed_pairs


def upsert_drive_account_lsdir_items(
    db: Session,
    *,
    account_id: int,
    drive_type: str | None,
    parent_fid: str,
    parent_path: str,
    items: list[dict[str, Any]] | None,
    scanned_at: datetime | None = None,
    prune_missing: bool = True,
) -> list[dict[str, Any]]:
    now = scanned_at or _utcnow()
    ci_unique = _is_ci_unique_dialect(db)
    # GAP-07: 按 (account_id, canonical_path_key) 确定性批内去重，彻底消灭同目录双 FID 碰撞与顺序不确定性
    normalized_items, _dup_skipped = deduplicate_lsdir_batch_items(
        normalize_lsdir_items(parent_path, items),
        ci_unique=ci_unique,
        account_id=int(account_id),
    )
    # INV-58：路径型深层 fid（OpenList）超 120 字符折叠为 olp: 摘要，防 MySQL VARCHAR(128) DataError
    for _it in normalized_items:
        _it["fid"] = compact_lsdir_cache_fid(_it.get("fid"), drive_type)
    parent_fid = compact_lsdir_cache_fid(parent_fid, drive_type) if parent_fid else parent_fid
    current_paths = [item["full_path"] for item in normalized_items]
    current_paths_by_fid = {str(item["fid"]): str(item["full_path"]) for item in normalized_items if str(item.get("fid") or "").strip()}
    parent_fid_str = str(parent_fid or "")

    # v2.46.2: 写前经 (account_id, parent_fid) 复合索引捕获既有直系子项快照，供 O(K) 差集回收
    pre_parent_rows: list[tuple[int, str, bool]] = (
        [
            (int(rid), str(fp), bool(is_d))
            for rid, fp, is_d in db.execute(
                select(
                    DriveAccountLsdirCache.id,
                    DriveAccountLsdirCache.full_path,
                    DriveAccountLsdirCache.is_dir,
                ).where(
                    DriveAccountLsdirCache.account_id == int(account_id),
                    DriveAccountLsdirCache.parent_fid == parent_fid_str,
                )
            ).all()
        ]
        if (prune_missing and parent_fid_str.strip())
        else []
    )

    renamed_directory_pairs = _detect_renamed_dirs_for_batch(
        db,
        account_id=int(account_id),
        normalized_items=normalized_items,
        ci_unique=ci_unique,
    )

    used_bulk_sql = _bulk_upsert_lsdir_rows_sql(
        db,
        account_id=int(account_id),
        drive_type=drive_type,
        parent_fid_str=parent_fid_str,
        prune_missing=prune_missing,
        normalized_items=normalized_items,
        now=now,
    )
    if not used_bulk_sql and normalized_items:
        current_fids = [str(item["fid"]) for item in normalized_items if str(item.get("fid") or "").strip()]
        existing_candidates = _list_drive_account_lsdir_rows_for_upsert(
            db,
            account_id=int(account_id),
            full_paths=current_paths,
            fids=current_fids,
        )
        existing_map = {str(row.full_path): row for row in existing_candidates}
        for item in normalized_items:
            item_path = str(item["full_path"])
            row = existing_map.get(item_path)
            if row is None:
                row = DriveAccountLsdirCache(
                    account_id=int(account_id),
                    full_path=item_path,
                    fid=item["fid"],
                    name=item["name"],
                )
                db.add(row)
                existing_map[item_path] = row
            row.account_id = int(account_id)
            row.drive_type = str(drive_type or "").strip() or None
            if parent_fid_str or prune_missing or not getattr(row, "parent_fid", None):
                row.parent_fid = parent_fid_str
            row.fid = str(item["fid"])
            if item.get("pick_code"):
                row.pick_code = str(item["pick_code"])[:128]
            if item.get("content_hash"):
                row.content_hash = str(item["content_hash"])[:128]
            row.full_path = str(item["full_path"])
            row.name = str(item["name"])
            row.is_dir = bool(item["is_dir"])
            row.size = item["size"]
            row.updated_at_remote = item["updated_at_remote"]
            row.children_count = item["children_count"]
            row.scanned_at = now
        db.flush()

    for old_full_path, new_full_path in sorted(renamed_directory_pairs.items()):
        _migrate_renamed_directory_descendants(
            db,
            account_id=int(account_id),
            old_full_path=old_full_path,
            new_full_path=new_full_path,
        )
        # 删除改名前残留的旧目录头行（新路径行已由批量 upsert 写入）
        if not (ci_unique and _ci_path_key(old_full_path) == _ci_path_key(new_full_path)):
            delete_drive_account_lsdir_cache_by_path(
                db,
                account_id=int(account_id),
                full_path=old_full_path,
            )
    _delete_drive_account_lsdir_cache_duplicates_by_fid(
        db,
        account_id=int(account_id),
        fid_to_full_path=current_paths_by_fid,
    )

    if prune_missing:
        normalized_parent = _normalize_parent_path(parent_path)
        active_direct_paths = {_normalize_parent_path(p) for p in current_paths}
        active_dir_paths = {
            _normalize_parent_path(item["full_path"])
            for item in normalized_items
            if bool(item.get("is_dir"))
        }
        _reclaim_stale_children_in_lsdir_cache(
            db,
            account_id=int(account_id),
            normalized_parent=normalized_parent,
            active_direct_paths=active_direct_paths,
            active_dir_paths=active_dir_paths,
            pre_parent_rows=pre_parent_rows,
        )

    db.flush()
    return normalized_items


def get_drive_account_lsdir_cache_freshness(db: Session, *, account_id: int) -> dict[str, Any]:
    latest = (
        db.execute(
            select(
                func.max(DriveAccountLsdirCache.scanned_at),
                func.count(DriveAccountLsdirCache.id),
            ).where(DriveAccountLsdirCache.account_id == int(account_id))
        )
        .one()
    )
    scanned_at, total = latest
    return {
        "account_id": int(account_id),
        "scanned_at": scanned_at,
        "has_entries": bool(total),
        "total": int(total or 0),
    }


def get_drive_account_lsdir_cache_subtree_freshness(db: Session, *, account_id: int, full_path: str) -> dict[str, Any]:
    normalized_path = _normalize_parent_path(full_path)
    if normalized_path == "/":
        return get_drive_account_lsdir_cache_freshness(db, account_id=int(account_id))

    like_prefix = f"{_escape_like(normalized_path)}/%"
    latest = (
        db.execute(
            select(
                func.max(DriveAccountLsdirCache.scanned_at),
                func.count(DriveAccountLsdirCache.id),
            ).where(
                DriveAccountLsdirCache.account_id == int(account_id),
                (DriveAccountLsdirCache.full_path == normalized_path)
                | (DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\")),
            )
        )
        .one()
    )
    scanned_at, total = latest
    return {
        "account_id": int(account_id),
        "full_path": normalized_path,
        "scanned_at": scanned_at,
        "has_entries": bool(total),
        "total": int(total or 0),
    }


def get_drive_account_lsdir_cache_subtree_stats(db: Session, *, account_id: int, full_path: str) -> dict[str, Any]:
    normalized_path = _normalize_parent_path(full_path)
    filters = [DriveAccountLsdirCache.account_id == int(account_id)]
    if normalized_path != "/":
        like_prefix = f"{_escape_like(normalized_path)}/%"
        filters.append(
            (DriveAccountLsdirCache.full_path == normalized_path)
            | (DriveAccountLsdirCache.full_path.like(like_prefix, escape="\\"))
        )

    scanned_at, entry_total, file_total, dir_total = (
        db.execute(
            select(
                func.max(DriveAccountLsdirCache.scanned_at),
                func.count(DriveAccountLsdirCache.id),
                func.coalesce(func.sum(case((DriveAccountLsdirCache.is_dir.is_(False), 1), else_=0)), 0),
                func.coalesce(func.sum(case((DriveAccountLsdirCache.is_dir.is_(True), 1), else_=0)), 0),
            ).where(*filters)
        )
        .one()
    )
    return {
        "account_id": int(account_id),
        "full_path": normalized_path,
        "scanned_at": scanned_at,
        "entry_total": int(entry_total or 0),
        "file_total": int(file_total or 0),
        "dir_total": int(dir_total or 0),
    }


def get_all_drive_accounts_lsdir_cache_stats_batch(
    db: Session,
    account_ids: list[int],
) -> dict[int, dict[str, Any]]:
    """v2.54.0: 单条 GROUP BY SQL 汇总全部账号缓存文件数与最新扫描时间，消除 50 账号页 40-80 次 N+1 查询。"""
    clean_ids = [int(i) for i in dict.fromkeys(account_ids) if int(i) > 0]
    if not clean_ids:
        return {}
    out: dict[int, dict[str, Any]] = {}
    for start in range(0, len(clean_ids), 200):
        chunk = clean_ids[start : start + 200]
        rows = db.execute(
            select(
                DriveAccountLsdirCache.account_id,
                func.max(DriveAccountLsdirCache.scanned_at),
                func.coalesce(func.sum(case((DriveAccountLsdirCache.is_dir.is_(False), 1), else_=0)), 0),
            )
            .where(DriveAccountLsdirCache.account_id.in_(chunk))
            .group_by(DriveAccountLsdirCache.account_id)
        ).all()
        for aid, scanned_at, file_total in rows:
            out[int(aid)] = {
                "scanned_at": scanned_at,
                "file_total": int(file_total or 0),
            }
    return out
