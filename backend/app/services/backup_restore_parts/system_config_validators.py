"""v3.1.0 ([P0-1]): 声明式配置导入的 SystemConfig 白名单校验与落库薄模块。"""

from __future__ import annotations

import json
from typing import Any, Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.crypto import decrypt_secret, encrypt_secret, is_encrypted
from app.core.net_safety import is_masked_secret_placeholder, merge_preserved_secrets
from app.models.system_config import SystemConfig
from app.services.builtin_extensions import (
    BUILTIN_EXTENSIONS_CONFIG_KEY,
    validate_builtin_extensions_config_payload,
)

_SPECIAL_DICT_KEYS = frozenset(
    {
        "drama_quality_policy",
        "playback_first_play_config",
        "playback_accel_config",
        "drive_protocol_overrides",
        "drama_source_reputation",
    }
)


def import_declarative_system_configs(
    db: Session,
    raw_system_configs: dict[str, Any],
    *,
    allowed_keys: frozenset[str],
    dry_run: bool,
    ignore_non_whitelisted: bool,
    diff_entry: dict[str, int],
    skipped_keys: list[str],
    normalize_special_fn: Callable[[str, dict[str, Any]], dict[str, Any]],
    validate_node_fn: Callable[..., None],
    validate_url_fn: Callable[..., None],
) -> tuple[bool, bool]:
    """校验并按需应用 declarative config 的 system_configs 分区，返回 (accel_changed, builtin_ext_changed)。"""
    accel_config_changed = False
    builtin_ext_changed = False
    existing_sc = {r.config_key: r for r in db.scalars(select(SystemConfig)).all()}

    for k, v in raw_system_configs.items():
        key = str(k or "").strip()[:64]
        if not key:
            continue
        if key not in allowed_keys:
            if ignore_non_whitelisted:
                skipped_keys.append(key)
                continue
            raise ValueError(f"安全限制：不允许通过声明式配置导入修改未知或受保护系统配置键：{key}")
        if v is None or is_masked_secret_placeholder(v):
            continue

        val_str = json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else str(v)
        if is_masked_secret_placeholder(val_str):
            continue
        try:
            incoming_obj = json.loads(val_str)
        except (TypeError, ValueError):
            incoming_obj = None

        if key in _SPECIAL_DICT_KEYS:
            if not isinstance(incoming_obj, dict):
                raise ValueError(f"system_configs.{key} 必须为 JSON 对象")
            incoming_obj = normalize_special_fn(key, incoming_obj)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == BUILTIN_EXTENSIONS_CONFIG_KEY:
            incoming_obj = validate_builtin_extensions_config_payload(incoming_obj)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == "learned_title_aliases":
            from app.services.monitor_organize.learned_aliases import validate_learned_title_aliases_payload

            incoming_obj = validate_learned_title_aliases_payload(incoming_obj)
            val_str = json.dumps(incoming_obj, ensure_ascii=False)
        elif key == "monitor_organize.redundant_account_dirs":
            from app.services.monitor_organize.redundant import validate_account_redundant_settings

            if not isinstance(incoming_obj, dict):
                raise ValueError("system_configs.monitor_organize.redundant_account_dirs 必须为 JSON 对象")
            raw_custom_enabled = incoming_obj.get("custom_enabled", False)
            if not isinstance(raw_custom_enabled, bool):
                raise ValueError("system_configs.monitor_organize.redundant_account_dirs.custom_enabled 必须为布尔值")
            incoming_obj = validate_account_redundant_settings(
                db,
                custom_enabled=raw_custom_enabled,
                accounts=incoming_obj.get("accounts") if "accounts" in incoming_obj else {},
                check_conflicts=True,
            )
            val_str = json.dumps(incoming_obj, ensure_ascii=False)

        if key in existing_sc:
            old_raw = existing_sc[key].config_json or ""
            final_val = val_str
            if isinstance(incoming_obj, (dict, list)):
                was_encrypted = is_encrypted(old_raw)
                old_plain = decrypt_secret(old_raw) if was_encrypted else old_raw
                try:
                    old_obj = json.loads(old_plain) if old_plain else ({} if isinstance(incoming_obj, dict) else [])
                except (TypeError, ValueError):
                    old_obj = {} if isinstance(incoming_obj, dict) else []
                validate_node_fn(key, incoming_obj, old_obj, db=db)
                if isinstance(incoming_obj, dict) and isinstance(old_obj, dict):
                    merged_obj = merge_preserved_secrets(incoming_obj, old_obj)
                    merged_json = json.dumps(merged_obj, ensure_ascii=False)
                    if merged_obj == old_obj:
                        diff_entry["unchanged"] += 1
                        continue
                    final_val = encrypt_secret(merged_json) if was_encrypted else merged_json
            else:
                if val_str.strip().lower().startswith(("http://", "https://", "socks5://", "socks5h://")):
                    validate_url_fn(val_str, field_label=f"system_configs.{key}")

            if existing_sc[key].config_json != final_val:
                diff_entry["update"] += 1
                if key == "playback_accel_config":
                    accel_config_changed = True
                if key == BUILTIN_EXTENSIONS_CONFIG_KEY:
                    builtin_ext_changed = True
                if not dry_run:
                    existing_sc[key].config_json = final_val
            else:
                diff_entry["unchanged"] += 1
        else:
            if isinstance(incoming_obj, (dict, list)):
                validate_node_fn(key, incoming_obj, None, db=db)
            elif val_str.strip().lower().startswith(("http://", "https://", "socks5://", "socks5h://")):
                validate_url_fn(val_str, field_label=f"system_configs.{key}")
            diff_entry["create"] += 1
            if key == "playback_accel_config":
                accel_config_changed = True
            if key == BUILTIN_EXTENSIONS_CONFIG_KEY:
                builtin_ext_changed = True
            if not dry_run:
                db.add(SystemConfig(config_key=key, config_json=val_str))

        if not dry_run and key == "drive_protocol_overrides" and isinstance(incoming_obj, dict):
            from app.services.lsdir_engine.profiles import set_runtime_drive_protocol_overrides

            set_runtime_drive_protocol_overrides(incoming_obj)
        if not dry_run and key == "learned_title_aliases":
            from app.services.monitor_organize.learned_aliases import invalidate_learned_aliases_cache

            invalidate_learned_aliases_cache()

    return accel_config_changed, builtin_ext_changed


def import_declarative_dl302_settings(
    db: Session,
    raw_dl302: dict[str, Any],
    *,
    allowed_keys: tuple[str, ...] | frozenset[str],
    bool_keys: frozenset[str],
    dry_run: bool,
    diff_entry: dict[str, int],
    validate_url_fn: Callable[..., None],
    validate_strm_root_fn: Callable[[str], None],
) -> tuple[bool, bool]:
    """校验并按需应用 declarative config 的 dl302_settings 分区，返回 (dl302_changed, dl302_proxy_changed)。"""
    from app.core.errors import ApiError
    from app.services.dl302_settings import (
        GUANGYA_TRANSPORTS,
        PAN123_EPHEMERAL_PLAY_MODES,
        PAN123_TRANSPORTS,
        get_or_create_dl302_setting,
        load_dl302_config,
        update_dl302_setting,
        validate_proxy_targets,
    )

    cur_dl = load_dl302_config(get_or_create_dl302_setting(db))
    incoming_dl: dict[str, object] = {}
    for dk in allowed_keys:
        if dk not in raw_dl302:
            continue
        val = raw_dl302[dk]
        if dk in bool_keys and not isinstance(val, bool):
            raise ValueError(f"dl302_settings.{dk} 必须是布尔值 (true/false)")
        if dk == "copy_download_mode":
            if not isinstance(val, str) or val.strip() not in {"0", "1"}:
                raise ValueError("dl302_settings.copy_download_mode 仅支持 '0' 或 '1'")
            val = val.strip()
        if dk == "pan123_transport" and val is not None:
            if not isinstance(val, str) or val.strip().lower() not in PAN123_TRANSPORTS:
                raise ValueError("dl302_settings.pan123_transport 仅支持 'redirect'、'proxy' 或 'wan_proxy'")
            val = val.strip().lower()
        if dk == "pan123_ephemeral_play_mode" and val is not None:
            if not isinstance(val, str) or val.strip().lower() not in PAN123_EPHEMERAL_PLAY_MODES:
                raise ValueError("dl302_settings.pan123_ephemeral_play_mode 仅支持 'auto_on_50006'、'always' 或 'off'")
            val = val.strip().lower()
        if dk == "guangya_transport" and val is not None:
            if not isinstance(val, str) or val.strip().lower() not in GUANGYA_TRANSPORTS:
                raise ValueError("dl302_settings.guangya_transport 仅支持 'auto'、'redirect' 或 'proxy'")
            val = val.strip().lower()
        if dk == "dl2_url_token" and (val is None or is_masked_secret_placeholder(val)):
            continue
        if dk == "proxy_url" and isinstance(val, str) and is_masked_secret_placeholder(val):
            continue
        if dk == "proxy_targets":
            if not isinstance(val, list):
                raise ValueError("dl302_settings.proxy_targets 必须是数组")
            existing_targets = cur_dl.get("proxy_targets") if isinstance(cur_dl.get("proxy_targets"), list) else []
            existing_by_id = {
                str(t.get("id") or "").strip(): t
                for t in existing_targets
                if isinstance(t, dict) and str(t.get("id") or "").strip()
            }
            existing_by_name = {
                str(t.get("name") or "").strip(): t
                for t in existing_targets
                if isinstance(t, dict) and str(t.get("name") or "").strip()
            }
            prepared_targets: list[dict[str, Any]] = []
            for item_t in val:
                if not isinstance(item_t, dict):
                    raise ValueError("dl302_settings.proxy_targets 每项必须是 JSON 对象")
                t_copy = dict(item_t)
                raw_turl = str(t_copy.get("target_url") or t_copy.get("url") or "").strip()
                if raw_turl and ("***" in raw_turl):
                    tid = str(t_copy.get("id") or "").strip()
                    tname = str(t_copy.get("name") or "").strip()
                    prev = existing_by_id.get(tid) or existing_by_name.get(tname)
                    if isinstance(prev, dict) and str(prev.get("target_url") or "").strip():
                        t_copy["target_url"] = str(prev["target_url"]).strip()
                prepared_targets.append(t_copy)
            try:
                serialized_targets = validate_proxy_targets(prepared_targets)
            except ApiError as exc:
                raise ValueError(exc.message) from exc
            val = json.loads(serialized_targets or "[]")
        if dk in {"strm_prefix_url", "proxy_url"} and isinstance(val, str) and val.strip():
            validate_url_fn(val, field_label=f"dl302_settings.{dk}")
        if dk == "strm_root_dir" and isinstance(val, str) and val.strip():
            validate_strm_root_fn(val)
        if cur_dl.get(dk) != val:
            incoming_dl[dk] = val

    if incoming_dl:
        diff_entry["update"] = len(incoming_dl)
        dl302_proxy_changed = any(k in incoming_dl for k in ("proxy_targets", "intranet_cidrs", "strm_root_dir"))
        if not dry_run:
            update_dl302_setting(db, payload=incoming_dl)
        return True, dl302_proxy_changed
    diff_entry["unchanged"] = 1
    return False, False
