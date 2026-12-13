"""v3.1.0: 同网盘多账户主/子号分流角色模型、配置校验与删号生命周期守卫。"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.errors import bad_request, conflict
from app.core.playback_contract import (
    CAS_BACKUP_SUPPORTED_DRIVES,
    CLOUD189_STORAGE_SPACES,
    DEFAULT_REPLICA_CACHE_DIR,
    DEFAULT_REPLICA_QUOTA_GB,
    DRIVE_ACCOUNT_ROLES,
    MASTER_PLAYBACK_POLICIES,
    NON_INGEST_DRIVE_ROLES,
    OFFLOAD_MODES,
)
from app.extensions.runtime.adapter_registry import AdapterRegistry
from app.models.drive_account import DriveAccount

logger = logging.getLogger(__name__)

ACCOUNT_ROLE_CONFIG_KEYS: tuple[str, ...] = (
    "account_role",
    "master_account_id",
    "master_playback_policy",
    "offload_mode",
    "replica_cache_dir",
    "replica_quota_gb",
    "storage_space",
)


def _normalize_posix_dir_strict(raw: Any, *, field_label: str) -> str:
    text = str(raw or "").strip().replace("\\", "/")
    if not text:
        return DEFAULT_REPLICA_CACHE_DIR
    if re.search(r"[\x00-\x1f\x7f]", text):
        raise bad_request("VALIDATION_ERROR", f"{field_label}不可包含控制字符")
    if re.match(r"^[A-Za-z]:", text):
        raise bad_request("VALIDATION_ERROR", f"{field_label}应为网盘内路径（如 {DEFAULT_REPLICA_CACHE_DIR}），请勿填写本地盘符")
    while "//" in text:
        text = text.replace("//", "/")
    if not text.startswith("/"):
        text = "/" + text
    parts = [seg for seg in text.split("/") if seg]
    if any(seg in (".", "..") for seg in parts):
        raise bad_request("VALIDATION_ERROR", f"{field_label}禁止包含 . 或 .. 相对路径段")
    return "/" + "/".join(parts) if parts else "/"


def _paths_overlap(path_a: str, path_b: str) -> bool:
    a = "/" + str(path_a or "").strip().strip("/")
    b = "/" + str(path_b or "").strip().strip("/")
    if not path_a or not path_b:
        return False
    if a == "/" or b == "/":
        return True
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def extract_account_role_fields(raw_config: dict[str, Any] | None) -> dict[str, Any]:
    """从解密后的账号配置字典中安全提取 v3.1.0 主/子号角色与分流字段。"""
    cfg = raw_config if isinstance(raw_config, dict) else {}
    role = str(cfg.get("account_role") or "standalone").strip().lower()
    if role not in DRIVE_ACCOUNT_ROLES:
        role = "standalone"

    raw_mid = cfg.get("master_account_id")
    master_account_id: int | None = None
    if role == "sub_player" and raw_mid not in (None, "", 0, "0"):
        try:
            mid = int(raw_mid)
            if mid > 0:
                master_account_id = mid
        except (TypeError, ValueError):
            master_account_id = None

    policy = str(cfg.get("master_playback_policy") or "master_fallback_only").strip().lower()
    if policy not in MASTER_PLAYBACK_POLICIES:
        policy = "master_fallback_only"

    offload_mode = str(cfg.get("offload_mode") or "auto").strip().lower()
    if offload_mode not in OFFLOAD_MODES:
        offload_mode = "auto"

    cache_dir_raw = str(cfg.get("replica_cache_dir") or "").strip().replace("\\", "/")
    while "//" in cache_dir_raw:
        cache_dir_raw = cache_dir_raw.replace("//", "/")
    if cache_dir_raw and not cache_dir_raw.startswith("/"):
        cache_dir_raw = "/" + cache_dir_raw
    cache_dir = cache_dir_raw.rstrip("/") if cache_dir_raw else DEFAULT_REPLICA_CACHE_DIR
    if not cache_dir or cache_dir == "/":
        cache_dir = DEFAULT_REPLICA_CACHE_DIR

    raw_quota = cfg.get("replica_quota_gb")
    try:
        replica_quota_gb = (
            DEFAULT_REPLICA_QUOTA_GB
            if raw_quota in (None, "") or isinstance(raw_quota, bool)
            else max(0, min(1_000_000, int(raw_quota)))
        )
    except (TypeError, ValueError):
        replica_quota_gb = DEFAULT_REPLICA_QUOTA_GB

    storage_space = str(cfg.get("storage_space") or "personal").strip().lower()
    if storage_space not in CLOUD189_STORAGE_SPACES:
        storage_space = "personal"

    return {
        "account_role": role,
        "master_account_id": master_account_id,
        "master_playback_policy": policy,
        "offload_mode": offload_mode,
        "replica_cache_dir": cache_dir,
        "replica_quota_gb": replica_quota_gb,
        "storage_space": storage_space,
    }


def is_non_ingest_role(role: str | None) -> bool:
    """判断账号角色是否禁止参与追剧选号与 STRM 生成（播放子号 / 纯秒传灾备盘）。"""
    return str(role or "standalone").strip().lower() in NON_INGEST_DRIVE_ROLES


def get_account_role(account: Any) -> str:
    """快速读取账号角色（兼容 ORM DriveAccount 与 AccountPlayMeta）。"""
    direct = getattr(account, "account_role", None)
    if isinstance(direct, str) and direct in DRIVE_ACCOUNT_ROLES:
        return direct
    rt_cfg = getattr(account, "runtime_config", None)
    if isinstance(rt_cfg, dict):
        return extract_account_role_fields(rt_cfg)["account_role"]
    try:
        cfg = AdapterRegistry.parse_config_json(
            str(getattr(account, "drive_type", "") or ""),
            getattr(account, "config_json", None),
            getattr(account, "cookie", None),
        )
        return extract_account_role_fields(cfg)["account_role"]
    except Exception as exc:
        logger.debug("get_account_role fallback standalone id=%s err=%s", getattr(account, "id", None), exc)
        return "standalone"


def list_bound_sub_players(db: Session, master_account_id: int) -> list[DriveAccount]:
    """查询全部绑定到指定主号 ID 的播放子号。"""
    mid = int(master_account_id or 0)
    if mid <= 0:
        return []
    rows = db.execute(select(DriveAccount).order_by(DriveAccount.id.asc())).scalars().all()
    bound: list[DriveAccount] = []
    for row in rows:
        if int(row.id) == mid:
            continue
        cfg = AdapterRegistry.parse_config_json(row.drive_type, row.config_json, row.cookie)
        fields = extract_account_role_fields(cfg)
        if fields["account_role"] == "sub_player" and fields["master_account_id"] == mid:
            bound.append(row)
    return bound


def normalize_and_validate_role_config(
    db: Session | None,
    *,
    drive_type: str,
    config: dict[str, Any],
    account_id: int | None = None,
) -> dict[str, Any]:
    """严格校验并规范化账号角色、主号绑定、主号策略、分流模式、缓存目录与配额。"""
    from app.services.dl302_settings import normalize_account_posix_paths

    dt = str(drive_type or "").strip().lower()
    raw_role = config.get("account_role")
    role = str(raw_role if raw_role not in (None, "") else "standalone").strip().lower()
    if role not in DRIVE_ACCOUNT_ROLES:
        raise bad_request("VALIDATION_ERROR", f"不支持的账号角色：{raw_role}（仅支持 standalone/master/sub_player/cas_backup）")
    if dt == "openlist" and role != "standalone":
        raise bad_request("OPENLIST_ROLE_FORBIDDEN", "OpenList 边缘网盘仅支持独立账号角色（禁止设为主号/子号/灾备盘）")
    if role == "cas_backup" and dt not in CAS_BACKUP_SUPPORTED_DRIVES:
        raise bad_request("VALIDATION_ERROR", f"当前网盘类型（{dt}）暂不支持作为纯秒传灾备盘角色")
    config["account_role"] = role
    if role == "cas_backup":
        for pkey in ("default_transfer_dir", "default_library_root", "lsdir_cache_path", "static_lsdir_cache_path", "strm_scan_path", "302_path"):
            if pkey in config:
                config[pkey] = ""

    raw_policy = config.get("master_playback_policy")
    policy = str(raw_policy if raw_policy not in (None, "") else "master_fallback_only").strip().lower()
    if policy not in MASTER_PLAYBACK_POLICIES:
        raise bad_request(
            "VALIDATION_ERROR",
            f"不支持的主号播放策略：{raw_policy}（仅支持 master_fallback_only/master_storage_only/master_active）",
        )
    config["master_playback_policy"] = policy

    raw_offload = config.get("offload_mode")
    offload_mode = str(raw_offload if raw_offload not in (None, "") else "auto").strip().lower()
    if offload_mode not in OFFLOAD_MODES:
        raise bad_request(
            "VALIDATION_ERROR",
            f"不支持的子号供源模式：{raw_offload}（仅支持 auto/post_ingest_mirror/jit/mirror_only）",
        )
    config["offload_mode"] = offload_mode

    raw_quota = config.get("replica_quota_gb")
    if raw_quota in (None, ""):
        quota_gb = DEFAULT_REPLICA_QUOTA_GB
    elif isinstance(raw_quota, bool):
        raise bad_request("VALIDATION_ERROR", "副本配额（replica_quota_gb）必须为非负整数")
    else:
        try:
            quota_gb = int(raw_quota)
        except (TypeError, ValueError) as exc:
            raise bad_request("VALIDATION_ERROR", "副本配额（replica_quota_gb）必须为非负整数") from exc
        if quota_gb < 0 or quota_gb > 1_000_000:
            raise bad_request("VALIDATION_ERROR", "副本配额（replica_quota_gb）范围必须为 0–1000000 GB")
    config["replica_quota_gb"] = quota_gb

    if "storage_space" in config and config.get("storage_space") not in (None, ""):
        ss = str(config.get("storage_space") or "personal").strip().lower()
        if ss not in CLOUD189_STORAGE_SPACES:
            raise bad_request("VALIDATION_ERROR", f"不支持的存储空间类型：{ss}（仅支持 personal/family）")
        if ss == "family" and dt == "cloud189":
            fam_id = str(config.get("family_id") or config.get("familyId") or "").strip()
            if not fam_id:
                raise bad_request("VALIDATION_ERROR", "启用天翼家庭云空间（storage_space=family）时必须填写有效的 family_id")
        config["storage_space"] = ss
    elif "storage_space" in config:
        config["storage_space"] = "personal"

    # replica_cache_dir 校验（严禁 "/"，且严禁与 lsdir_cache_path / static_lsdir_cache_path / strm_scan_path / default_library_root 重叠）
    cache_dir_explicit = "replica_cache_dir" in config and str(config.get("replica_cache_dir") or "").strip() != ""
    if cache_dir_explicit or role == "sub_player":
        raw_cdir = config.get("replica_cache_dir") if cache_dir_explicit else DEFAULT_REPLICA_CACHE_DIR
        norm_cdir = _normalize_posix_dir_strict(raw_cdir, field_label="播放副本缓存目录（replica_cache_dir）")
        if norm_cdir == "/":
            raise bad_request("VALIDATION_ERROR", "播放副本缓存目录（replica_cache_dir）严禁设为网盘根目录 /")
        protected_roots: list[str] = []
        for pkey in ("lsdir_cache_path", "static_lsdir_cache_path", "strm_scan_path"):
            protected_roots.extend(normalize_account_posix_paths(config.get(pkey)))
        lib_root = str(config.get("default_library_root") or "").strip()
        if lib_root:
            protected_roots.append(lib_root)
        for proot in protected_roots:
            proot_norm = "/" + str(proot or "").strip().strip("/")
            # 仅当目标保护目录不是根 "/" 或显式配置了媒体库路径时判重叠；若账号未配扫描路径则跳过
            if proot_norm == "/" and role == "sub_player":
                continue
            if _paths_overlap(norm_cdir, proot_norm):
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"播放副本缓存目录 {norm_cdir} 不得与媒体库/扫描根目录 {proot_norm} 重叠",
                )
        config["replica_cache_dir"] = norm_cdir
    elif "replica_cache_dir" in config:
        config["replica_cache_dir"] = DEFAULT_REPLICA_CACHE_DIR

    # master_account_id 强校验（仅 sub_player 必填：同 drive_type、目标为 master、防自指、防成环）
    if role == "sub_player":
        raw_mid = config.get("master_account_id")
        if raw_mid in (None, "") or isinstance(raw_mid, bool):
            raise bad_request("VALIDATION_ERROR", "播放子号（sub_player）必须绑定一个同网盘的主号（master_account_id）")
        try:
            mid = int(raw_mid)
        except (TypeError, ValueError) as exc:
            raise bad_request("VALIDATION_ERROR", "主号 ID（master_account_id）必须为正整数") from exc
        if mid <= 0:
            raise bad_request("VALIDATION_ERROR", "主号 ID（master_account_id）必须为正整数")
        if account_id is not None and mid == int(account_id):
            raise bad_request("VALIDATION_ERROR", "播放子号不能将自身设为绑定主号（禁止自指）")
        if db is not None:
            # 若当前账号自身已挂载子号，禁止降为 sub_player 成链/成环
            if account_id is not None and list_bound_sub_players(db, int(account_id)):
                raise bad_request("VALIDATION_ERROR", "当前账号已绑定播放子号，请先解绑其子号后再修改角色")
            target = db.get(DriveAccount, mid)
            if target is None:
                raise bad_request("VALIDATION_ERROR", f"绑定的主号 #{mid} 不存在")
            if str(target.drive_type or "").strip().lower() != dt:
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"跨网盘绑定被拒绝：子号为 {dt}，但主号「{target.name}」为 {target.drive_type}",
                )
            t_cfg = AdapterRegistry.parse_config_json(target.drive_type, target.config_json, target.cookie)
            t_fields = extract_account_role_fields(t_cfg)
            if t_fields["account_role"] != "master":
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"目标账号「{target.name}」的角色为 {t_fields['account_role']}，仅允许绑定角色为 master 的主号",
                )
            # 防成环遍历
            visited = {int(account_id)} if account_id is not None else set()
            cur_id: int | None = mid
            while cur_id is not None:
                if cur_id in visited:
                    raise bad_request("VALIDATION_ERROR", "检测到主/子号循环绑定，已拒绝保存")
                visited.add(cur_id)
                cur_acc = db.get(DriveAccount, cur_id)
                if cur_acc is None:
                    break
                cur_cfg = AdapterRegistry.parse_config_json(cur_acc.drive_type, cur_acc.config_json, cur_acc.cookie)
                cur_fields = extract_account_role_fields(cur_cfg)
                cur_id = cur_fields["master_account_id"] if cur_fields["account_role"] == "sub_player" else None
        config["master_account_id"] = mid
    else:
        if role in ("standalone", "cas_backup") and db is not None and account_id is not None:
            bound_subs = list_bound_sub_players(db, int(account_id))
            if bound_subs:
                names = "、".join(s.name for s in bound_subs[:5])
                raise bad_request(
                    "VALIDATION_ERROR",
                    f"该主号仍绑定 {len(bound_subs)} 个播放子号（{names}），请先解绑或切换子号角色",
                )
        config["master_account_id"] = None

    return config


def guard_delete_master_account(
    db: Session,
    account: DriveAccount,
    *,
    force: bool = False,
    demote_sub_players: bool = False,
) -> list[dict[str, Any]]:
    """删除主号前守卫：默认阻断存在绑定子号的主号删除；确认后将子号降级为 standalone 并返回变更清单。"""
    bound_subs = list_bound_sub_players(db, int(account.id))
    if not bound_subs:
        return []
    if not force and not demote_sub_players:
        sub_names = [str(s.name or f"#{s.id}") for s in bound_subs]
        raise conflict(
            "DRIVE_ACCOUNT_IN_USE",
            f"主号「{account.name}」仍绑定 {len(bound_subs)} 个播放子号（{'、'.join(sub_names[:5])}），请先解绑或确认降级子号后再删除",
            detail=json.dumps({"绑定播放子号": len(bound_subs), "sub_player_names": sub_names}, ensure_ascii=False),
        )
    demoted: list[dict[str, Any]] = []
    for sub in bound_subs:
        cfg = AdapterRegistry.parse_config_json(sub.drive_type, sub.config_json, sub.cookie)
        cfg["account_role"] = "standalone"
        cfg.pop("master_account_id", None)
        sub.config_json = json.dumps(cfg, ensure_ascii=False)
        demoted.append(
            {
                "account_id": int(sub.id),
                "drive_type": str(sub.drive_type or ""),
                "account_name": str(sub.name or ""),
            }
        )
    db.flush()
    return demoted


def can_share_189_family_fid(owner_meta: Any, target_meta: Any) -> bool:
    """WP-1.4: 仅天翼 189 主号与子号显式同处 family 空间且共享同一非空 family_id 时才允许零拷贝复用 fileId。"""
    if owner_meta is None or target_meta is None:
        return False
    dt_a = str(getattr(owner_meta, "drive_type", "") or "").strip().lower()
    dt_b = str(getattr(target_meta, "drive_type", "") or "").strip().lower()
    if dt_a != "cloud189" or dt_b != "cloud189":
        return False
    ss_a = str(getattr(owner_meta, "storage_space", "personal") or "personal").strip().lower()
    ss_b = str(getattr(target_meta, "storage_space", "personal") or "personal").strip().lower()
    if ss_a != "family" or ss_b != "family":
        return False
    fam_a = str(getattr(owner_meta, "family_id", "") or "").strip()
    fam_b = str(getattr(target_meta, "family_id", "") or "").strip()
    return bool(fam_a and fam_a == fam_b)


def apply_batch_role_updates(
    db: Session,
    acc: DriveAccount,
    cfg: dict[str, Any],
    *,
    account_role: str | None = None,
    master_account_id: int | None = None,
    master_playback_policy: str | None = None,
    offload_mode: str | None = None,
    replica_cache_dir: str | None = None,
    replica_quota_gb: int | None = None,
    storage_space: str | None = None,
) -> dict[str, Any]:
    """在批量 update_routing 中按需写入并强校验角色与主/子号分流字段。"""
    touched = False
    for key, val in (
        ("account_role", account_role),
        ("master_account_id", master_account_id),
        ("master_playback_policy", master_playback_policy),
        ("offload_mode", offload_mode),
        ("replica_cache_dir", replica_cache_dir),
        ("replica_quota_gb", replica_quota_gb),
        ("storage_space", storage_space),
    ):
        if val is not None:
            cfg[key] = val
            touched = True
    if touched:
        normalize_and_validate_role_config(db, drive_type=str(acc.drive_type or ""), config=cfg, account_id=int(acc.id))
    return cfg


def prepare_atomic_master_promotion(
    db: Session,
    *,
    promote_master_account_id: int | None,
    drive_type: str,
    config: dict[str, Any] | None,
) -> tuple[dict[str, Any] | None, DriveAccount | None]:
    """v3.3.2 (UNI-INV-1 / UNI-INV-4): 同一事务内原子升格 standalone -> master(master_fallback_only) 供新 sub_player 绑定。

    原账号 id / name / 扫描根目录 / 凭据 100% 不变（守住 INV-37/38 零 STRM 抖动），
    调用方须在 `with db.begin_nested():` 内执行并在异常时 `db.expire(promoted)` 以确保任意子号失败整笔回滚。
    """
    if promote_master_account_id is None:
        return config, None
    cfg = dict(config or {}) if isinstance(config, dict) else {}
    role = str(cfg.get("account_role") or "").strip().lower()
    if role != "sub_player":
        raise bad_request("VALIDATION_ERROR", "仅新建播放子号（sub_player）时支持 promote_master_account_id 原子升格主号")
    mid = int(promote_master_account_id)
    target = db.get(DriveAccount, mid)
    if target is None:
        raise bad_request("VALIDATION_ERROR", f"待升格的目标主号 #{mid} 不存在")
    if not bool(getattr(target, "enabled", False)):
        raise bad_request("VALIDATION_ERROR", f"目标账号「{target.name}」已禁用，无法升格为主号")
    dt = str(drive_type or "").strip().lower()
    if str(target.drive_type or "").strip().lower() != dt:
        raise bad_request(
            "VALIDATION_ERROR",
            f"跨网盘升格被拒绝：新子号为 {dt}，但目标账号「{target.name}」为 {target.drive_type}",
        )
    t_cfg = AdapterRegistry.parse_config_json(target.drive_type, target.config_json, target.cookie)
    t_role = extract_account_role_fields(t_cfg)["account_role"]
    if t_role in NON_INGEST_DRIVE_ROLES:
        raise bad_request("VALIDATION_ERROR", f"目标账号「{target.name}」为播放子号或纯秒传灾备盘，不可升格为主号")
    promoted: DriveAccount | None = None
    if t_role == "standalone":
        t_cfg["account_role"] = "master"
        # 无条件强制覆写为 master_fallback_only，清除历史残留 master_storage_only 防 503 断播
        t_cfg["master_playback_policy"] = "master_fallback_only"
        target.config_json = json.dumps(t_cfg, ensure_ascii=False)
        db.flush()
        promoted = target
    cfg["master_account_id"] = mid
    return cfg, promoted


def build_role_invalidation_accounts(
    account: DriveAccount | None,
    *,
    account_id: int | None = None,
    drive_type: str | None = None,
    account_name: str | None = None,
    old_account_name: str | None = None,
    account_deleted: bool = False,
    extra_accounts: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """构造主/子号变更时的 Go 数据面即时驱逐清单（含 sub_player 对应 master_account_id 与降级子号）。"""
    items: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    eff_aid = (int(getattr(account, "id", 0) or 0) or None) if account is not None else (int(account_id) if account_id else None)
    eff_dt = (str(getattr(account, "drive_type", "") or "").strip() or None) if account is not None else (str(drive_type or "").strip() or None)
    eff_name = (str(getattr(account, "name", "") or "").strip() or None) if account is not None else (str(account_name or "").strip() or None)
    if eff_aid is not None:
        seen_ids.add(eff_aid)
        items.append({
            "account_id": eff_aid,
            "drive_type": eff_dt,
            "account_name": eff_name,
            "old_account_name": str(old_account_name or "").strip() or None,
            "evict_account_links": True,
            "account_deleted": bool(account_deleted),
        })
    if account is not None:
        cfg = AdapterRegistry.parse_config_json(str(account.drive_type or ""), account.config_json, account.cookie)
        fields = extract_account_role_fields(cfg)
        mid = fields.get("master_account_id")
        if mid and int(mid) not in seen_ids:
            seen_ids.add(int(mid))
            items.append({
                "account_id": int(mid),
                "drive_type": eff_dt,
                "evict_account_links": True,
                "account_deleted": False,
            })
    for ex in extra_accounts or []:
        ex_id = int(ex.get("account_id") or 0)
        if ex_id > 0 and ex_id not in seen_ids:
            seen_ids.add(ex_id)
            items.append({
                "account_id": ex_id,
                "drive_type": ex.get("drive_type") or eff_dt,
                "account_name": ex.get("account_name"),
                "evict_account_links": True,
                "account_deleted": False,
            })
    return items


def ensure_account_allows_ingest(
    db: Session,
    *,
    account_name: str | None = None,
    account: DriveAccount | None = None,
    scene: str = "该功能",
) -> None:
    """统一拦截纯秒传灾备盘（cas_backup）与只读播放子号（sub_player）参与入库/监控/离线/同步源。"""
    row = account
    if row is None:
        clean_name = str(account_name or "").strip()
        if not clean_name:
            return
        row = db.execute(select(DriveAccount).where(DriveAccount.name == clean_name)).scalars().first()
    if row is None:
        return
    role = get_account_role(row)
    if is_non_ingest_role(role):
        role_label = "纯秒传灾备盘" if role == "cas_backup" else "只读播放子号"
        raise bad_request(
            "DRIVE_ACCOUNT_ROLE_FORBIDDEN",
            f"账号「{row.name}」为{role_label}，不可用于{scene}；如需启用请先在网盘账号页切换为主力盘",
        )

