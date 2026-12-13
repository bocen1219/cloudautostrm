"""通用路径规范化、共享媒体卷权限保护与 SQL LIKE 转义公共工具（位于 app/core，禁止反向依赖 services/extensions/api）。"""

from __future__ import annotations

import logging
import os
from pathlib import Path
import stat

logger = logging.getLogger(__name__)

MEDIA_DIR_MODE = 0o755
MEDIA_FILE_MODE = 0o644


def escape_like(text: str | None) -> str:
    """统一转义 SQL LIKE 通配符（`\\` / `%` / `_`），配合 `.like(..., escape="\\\\")` 使用。"""
    return str(text or "").replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_parent_path(parent_path: str | None) -> str:
    """规范化云盘 POSIX 目录/文件路径为前导 `/`、无连续 `//` 且无尾部 `/`（根路径保留 `/`）。"""
    text = str(parent_path or "").strip() or "/"
    if not text.startswith("/"):
        text = "/" + text
    while "//" in text:
        text = text.replace("//", "/")
    if text != "/":
        text = text.rstrip("/")
    return text or "/"


def ensure_world_readable_dir(
    path: Path | str,
    *,
    mode: int = MEDIA_DIR_MODE,
    stop_at: Path | str | None = None,
) -> None:
    """在全局 `umask 077` 进程内创建共享媒体目录并显式保证权限至少为 `0o755`（让非 root Emby/Jellyfin 容器可读可遍历）。

    - 仅作用于传入的共享媒体目录（及 `stop_at` 边界内的中间目录），绝不放宽 `/app/backend/data` 凭据目录权限；
    - 遇到符号链接严格跳过，避免通过软链提权或改写越界路径权限。
    """
    target = Path(path)
    if os.name == "nt":
        target.mkdir(parents=True, exist_ok=True)
        return

    created_dirs: list[Path] = []
    if stop_at is None:
        cur = target
        while True:
            try:
                if cur.exists():
                    break
            except OSError as exc:
                logger.debug("ensure_world_readable_dir probe skipped path=%s err=%s", cur, exc)
                break
            created_dirs.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent

    target.mkdir(parents=True, exist_ok=True)

    dirs_to_check: list[Path] = []
    if stop_at is not None:
        try:
            stop_resolved = Path(stop_at).resolve()
            cur = target.resolve()
        except OSError as exc:
            logger.debug("ensure_world_readable_dir resolve skipped path=%s err=%s", target, exc)
            stop_resolved = Path(stop_at)
            cur = target
        while True:
            dirs_to_check.append(cur)
            if cur == stop_resolved:
                break
            parent = cur.parent
            if parent == cur:
                break
            if not parent.is_relative_to(stop_resolved):
                break
            cur = parent
    else:
        dirs_to_check = list(created_dirs)
        if target not in dirs_to_check:
            dirs_to_check.insert(0, target)

    need_bits = mode & 0o055
    for d in dirs_to_check:
        try:
            st = os.lstat(d)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                continue
            if (st.st_mode & need_bits) != need_bits:
                os.chmod(d, (st.st_mode & 0o7777) | mode)
        except OSError as exc:
            logger.debug("ensure_world_readable_dir chmod skipped path=%s err=%s", d, exc)


def ensure_world_readable_file(
    fd_or_path: int | Path | str,
    *,
    mode: int = MEDIA_FILE_MODE,
) -> None:
    """在全局 `umask 077` 进程内显式确保共享媒体文件（`.strm` / `.nfo` / 侧车 / `*-mediainfo.json`）权限为 `0o644`。"""
    if os.name == "nt":
        return
    try:
        if isinstance(fd_or_path, int):
            if hasattr(os, "fchmod"):
                os.fchmod(fd_or_path, mode)
            return
        p = str(fd_or_path)
        st = os.lstat(p)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return
        need_bits = mode & 0o044
        if (st.st_mode & need_bits) != need_bits:
            os.chmod(p, (st.st_mode & 0o7777) | mode)
    except OSError as exc:
        logger.debug("ensure_world_readable_file chmod skipped target=%s err=%s", fd_or_path, exc)


def write_world_readable_bytes(
    path: Path | str,
    data: bytes,
    *,
    stop_at: Path | str | None = None,
    file_mode: int = MEDIA_FILE_MODE,
    dir_mode: int = MEDIA_DIR_MODE,
) -> None:
    """在全局 `umask 077` 下创建共享媒体父目录（0755）并写入二进制文件（0644）。"""
    target = Path(path)
    ensure_world_readable_dir(target.parent, mode=dir_mode, stop_at=stop_at)
    target.write_bytes(data)
    ensure_world_readable_file(target, mode=file_mode)


__all__ = [
    "MEDIA_DIR_MODE",
    "MEDIA_FILE_MODE",
    "ensure_world_readable_dir",
    "ensure_world_readable_file",
    "escape_like",
    "normalize_parent_path",
    "write_world_readable_bytes",
]
