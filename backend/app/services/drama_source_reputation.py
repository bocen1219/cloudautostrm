"""v3.3.1 WP-D (INV-53 / INV-55): 追剧频道信用分（三态防误罚 + 28KB 淘汰防爆）与全局账号优先级继承。"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.config_store import read_config_raw, write_config_raw
from app.models.drive_account import DriveAccount

logger = logging.getLogger(__name__)

REPUTATION_CONFIG_KEY = "drama_source_reputation"
MAX_CHANNELS = 128
MAX_CHANNEL_KEY_CHARS = 48
MAX_CHANNEL_KEY_BYTES = 96
MAX_JSON_BYTES = 28_000
COOLDOWN_BASE_SECONDS = 3600
COOLDOWN_MAX_SECONDS = 86_400
HALF_OPEN_TOP_N = 3

_TRANSIENT_OR_LOCAL_MARKERS = (
    "429",
    "rate",
    "limit",
    "too many",
    "风控",
    "限流",
    "timeout",
    "timed out",
    "超时",
    "network",
    "connection",
    "reset",
    "dns",
    "ssl",
    "502",
    "503",
    "504",
    "未登录",
    "not_logged_in",
    "unauthorized",
    "401",
    "403",
    "cookie",
    "token",
    "circuit_open",
    "budget",
    "deadline",
)

_DETERMINISTIC_DEFECT_MARKERS = (
    "content_mismatch",
    "mismatch",
    "异剧",
    "空包",
    "虚标",
    "404",
    "not_found",
    "invalid",
    "失效",
    "已取消",
    "cancelled",
    "canceled",
    "expired",
    "deleted",
    "share_not_found",
    "share_banned",
    "banned",
    "empty_share",
)


def normalize_channel_key(raw: Any) -> str:
    """规范化频道键：去空白、限长 <= 48 字符且 UTF-8 <= 96 字节。"""
    text = str(raw or "").strip()
    if not text:
        return ""
    text = text[:MAX_CHANNEL_KEY_CHARS]
    encoded = text.encode("utf-8")
    if len(encoded) > MAX_CHANNEL_KEY_BYTES:
        text = encoded[:MAX_CHANNEL_KEY_BYTES].decode("utf-8", errors="ignore").strip()
    return text


def extract_channel_key(item: dict[str, Any] | None) -> str:
    """从搜索候选条目提取稳定频道标识 `source:channel`（缺失 channel 时回退 `source`）。"""
    if not isinstance(item, dict):
        return ""
    src = str(item.get("source_key") or item.get("source") or "").strip().lower()
    ch = str(item.get("channel") or item.get("channel_name") or "").strip()
    if src and ch:
        return normalize_channel_key(f"{src}:{ch}")
    if ch:
        return normalize_channel_key(ch)
    return normalize_channel_key(src)


def is_deterministic_source_defect(reason: str | None) -> bool:
    """三态归因：仅对确定性源缺陷（异剧/空包/404失效）扣分；本机429/风控/超时/未登录严禁扣分。"""
    low = str(reason or "").strip().lower()
    if not low:
        return False
    if any(tok in low for tok in _TRANSIENT_OR_LOCAL_MARKERS):
        return False
    return any(tok in low for tok in _DETERMINISTIC_DEFECT_MARKERS)


def _int_val(raw: Any, default: int = 0) -> int:
    if isinstance(raw, bool):
        return default
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return default


def _json_byte_len(payload: dict[str, Any]) -> int:
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def sanitize_reputation_payload(raw: Any) -> dict[str, Any]:
    """清洗并裁剪频道信用分载荷：<=128 频道、key<=48字/96B、整数秒时间戳、UTF-8 JSON <= 28,000B。"""
    raw_channels = raw.get("channels") if isinstance(raw, dict) else None
    if not isinstance(raw_channels, dict):
        return {"version": 1, "channels": {}}

    cleaned: dict[str, dict[str, int]] = {}
    for k, entry in raw_channels.items():
        ck = normalize_channel_key(k)
        if not ck or not isinstance(entry, dict):
            continue
        cleaned[ck] = {
            "hit": _int_val(entry.get("hit", entry.get("hit_count", 0))),
            "fail": _int_val(entry.get("fail", entry.get("fail_count", 0))),
            "consec": _int_val(entry.get("consec", entry.get("consecutive_fails", 0))),
            "cd_until": _int_val(entry.get("cd_until", entry.get("cooldown_until", 0))),
            "last_hit": _int_val(entry.get("last_hit", entry.get("last_hit_at", 0))),
            "ts": _int_val(entry.get("ts", entry.get("updated_at", 0))),
        }

    if len(cleaned) > MAX_CHANNELS:
        ordered_keys = sorted(
            cleaned.keys(),
            key=lambda key: (cleaned[key]["ts"], cleaned[key]["last_hit"], cleaned[key]["hit"]),
        )
        for drop_k in ordered_keys[: len(cleaned) - MAX_CHANNELS]:
            cleaned.pop(drop_k, None)

    out: dict[str, Any] = {"version": 1, "channels": cleaned}
    if _json_byte_len(out) > MAX_JSON_BYTES:
        lru_keys = sorted(
            cleaned.keys(),
            key=lambda key: (cleaned[key]["ts"], cleaned[key]["last_hit"], cleaned[key]["hit"]),
        )
        for drop_k in lru_keys:
            if _json_byte_len(out) <= MAX_JSON_BYTES:
                break
            cleaned.pop(drop_k, None)
    return out


def load_reputation(db: Session) -> dict[str, Any]:
    raw = read_config_raw(db, REPUTATION_CONFIG_KEY)
    return sanitize_reputation_payload(raw)


def save_reputation(db: Session, payload: dict[str, Any]) -> dict[str, Any]:
    clean = sanitize_reputation_payload(payload)
    write_config_raw(db, REPUTATION_CONFIG_KEY, clean)
    return clean


def record_channel_outcome(
    db: Session,
    *,
    channel_key: str,
    success: bool,
    reason: str = "",
    now_ts: int | None = None,
) -> bool:
    """记录单个频道的真校验结果；对非确定性故障（429/超时/网络/未登录）严格不扣分、不写库。"""
    ck = normalize_channel_key(channel_key)
    if not ck:
        return False
    if not success and not is_deterministic_source_defect(reason):
        return False

    now = int(now_ts if now_ts is not None else time.time())
    payload = load_reputation(db)
    channels: dict[str, dict[str, int]] = payload["channels"]
    entry = dict(channels.get(ck) or {"hit": 0, "fail": 0, "consec": 0, "cd_until": 0, "last_hit": 0, "ts": 0})
    if success:
        entry["hit"] = int(entry.get("hit", 0)) + 1
        entry["consec"] = 0
        entry["cd_until"] = 0
        entry["last_hit"] = now
        entry["ts"] = now
    else:
        entry["fail"] = int(entry.get("fail", 0)) + 1
        entry["consec"] = int(entry.get("consec", 0)) + 1
        entry["ts"] = now
        if entry["consec"] >= 2:
            backoff = min(COOLDOWN_MAX_SECONDS, COOLDOWN_BASE_SECONDS * (2 ** min(4, entry["consec"] - 2)))
            entry["cd_until"] = now + backoff
    channels[ck] = entry
    save_reputation(db, payload)
    return True


def channel_reputation_score(entry: dict[str, int] | None) -> int:
    if not isinstance(entry, dict):
        return 0
    hits = int(entry.get("hit", 0))
    fails = int(entry.get("fail", 0))
    consec = int(entry.get("consec", 0))
    return min(20, hits * 2) - min(30, fails * 3 + consec * 5)


def rank_and_filter_candidates_by_reputation(
    db: Session,
    candidates: list[dict[str, Any]],
    *,
    now_ts: int | None = None,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """按频道信用分过滤冷却频道并微调顺位；全降权时保留 Top 3 半开恢复试探。"""
    if not candidates:
        return [], {"cooldown_skipped": 0, "half_open_recovered": 0}
    now = int(now_ts if now_ts is not None else time.time())
    payload = load_reputation(db)
    channels: dict[str, dict[str, int]] = payload.get("channels") or {}

    healthy: list[tuple[int, int, dict[str, Any]]] = []
    cooled: list[tuple[int, int, int, dict[str, Any]]] = []
    for idx, item in enumerate(candidates):
        ck = extract_channel_key(item)
        entry = channels.get(ck) if ck else None
        score = channel_reputation_score(entry)
        cd_until = int(entry.get("cd_until", 0)) if isinstance(entry, dict) else 0
        if cd_until > now:
            cooled.append((cd_until, -score, idx, item))
        else:
            healthy.append((-score, idx, item))

    if healthy:
        healthy.sort(key=lambda t: (t[0], t[1]))
        return [t[2] for t in healthy], {"cooldown_skipped": len(cooled), "half_open_recovered": 0}

    cooled.sort(key=lambda t: (t[1], t[0], t[2]))
    recovered = [t[3] for t in cooled[:HALF_OPEN_TOP_N]]
    return recovered, {
        "cooldown_skipped": max(0, len(cooled) - len(recovered)),
        "half_open_recovered": len(recovered),
    }


def is_sub_player_account(acc: DriveAccount) -> bool:
    raw = getattr(acc, "config_json", None)
    if not raw:
        return False
    try:
        cfg = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError) as exc:
        logger.debug("drama_source_reputation parse account config_json skipped: %s", exc)
        return False
    if not isinstance(cfg, dict):
        return False
    role = str(cfg.get("account_role") or cfg.get("role") or "").strip().lower()
    return role in ("sub_player", "cas_backup") or bool(cfg.get("sub_player_only"))


_is_sub_player_account = is_sub_player_account


def compute_effective_drive_priority_map(
    db: Session,
    task: Any,
    extra: dict[str, Any],
) -> tuple[list[str], dict[str, str], list[str], dict[str, int]]:
    """INV-53: 解析任务多账号优先级；当 task.account_name 与 preferred_accounts 均空时自动继承全局启用账号 priority 排序。"""
    preferred_accounts: list[str] = [
        str(x or "").strip()
        for x in (extra.get("preferred_accounts") if isinstance(extra.get("preferred_accounts"), list) else [])
        if str(x or "").strip()
    ]
    pref_acc_to_drive: dict[str, str] = {}
    ordered_pref_drives: list[str] = []

    if preferred_accounts:
        acc_rows = db.execute(
            select(DriveAccount.name, DriveAccount.drive_type).where(
                DriveAccount.name.in_(preferred_accounts),
                DriveAccount.enabled.is_(True),
            )
        ).all()
        for aname, adt in acc_rows:
            pref_acc_to_drive[str(aname or "").strip()] = str(adt or "").strip().lower()
        for pname in preferred_accounts:
            pdt = pref_acc_to_drive.get(pname, "")
            if pdt and pdt not in ordered_pref_drives:
                ordered_pref_drives.append(pdt)
    elif not str(getattr(task, "account_name", "") or "").strip():
        global_accs = (
            db.execute(
                select(DriveAccount)
                .where(DriveAccount.enabled.is_(True))
                .order_by(
                    DriveAccount.priority.asc(),
                    DriveAccount.is_default.desc(),
                    DriveAccount.id.asc(),
                )
            )
            .scalars()
            .all()
        )
        for acc in global_accs:
            if _is_sub_player_account(acc):
                continue
            aname = str(getattr(acc, "name", "") or "").strip()
            adt = str(getattr(acc, "drive_type", "") or "").strip().lower()
            if not aname or not adt:
                continue
            preferred_accounts.append(aname)
            pref_acc_to_drive[aname] = adt
            if adt not in ordered_pref_drives:
                ordered_pref_drives.append(adt)

    drive_priority_bonus: dict[str, int] = {}
    if ordered_pref_drives:
        total_pd = len(ordered_pref_drives)
        for idx_pd, dt_val in enumerate(ordered_pref_drives):
            drive_priority_bonus[dt_val] = total_pd - idx_pd

    return preferred_accounts, pref_acc_to_drive, ordered_pref_drives, drive_priority_bonus
