"""网盘账号短信认证兜底与探测后初始化（自动建默认业务目录 + 清除未探测前缓存失败态触发首扫）。"""

from __future__ import annotations

import logging
import os
from typing import Any

from app.core.errors import ApiError, bad_request
from app.extensions.adapters.drive_auth import DriveAuthRequired
from app.models.drive_account import DriveAccount
from app.services.drive_account_auth_sessions import create_auth_session

logger = logging.getLogger(__name__)


def start_sms_auth_session_for_adapter(
    adapter: Any,
    *,
    account_id: int,
    drive_type: str,
    phone_override: str,
    already_valid_msg: str,
) -> Any:
    """统一处理适配器短信登录初始化（优先调用 start_sms_login，缺失时安全回退 init() 且阻断静默返回 False 误报已在线）。"""
    try:
        if hasattr(adapter, "start_sms_login"):
            sms_payload = adapter.start_sms_login(phone=phone_override)
            return create_auth_session(
                account_id=account_id,
                drive_type=drive_type,
                method="sms",
                adapter=adapter,
                payload=sms_payload,
            )
        try:
            init_res = adapter.init()
        except DriveAuthRequired as exc:
            return create_auth_session(
                account_id=account_id,
                drive_type=drive_type,
                method=exc.method,
                adapter=exc.adapter or adapter,
                payload=exc.payload,
            )
        if init_res:
            raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", already_valid_msg)
        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", "初始化短信登录失败：未触发短信验证会话，请确认手机号已填写")
    except ApiError:
        raise
    except Exception as exc:
        from app.core.net_safety import humanize_adapter_error

        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", f"初始化短信登录失败：{humanize_adapter_error(exc)}")


def format_auth_exception_message(exc: Exception, *, prefix: str) -> str:
    """将网盘认证异常（含 requests.HTTPError / 超时 / RuntimeError）转为脱敏可读中文提示，杜绝泄漏 HTTP 500。"""
    from app.core.net_safety import humanize_adapter_error

    raw = str(exc or "").strip()
    if isinstance(exc, (RuntimeError, ValueError)) and raw and not raw.startswith(("http://", "https://")) and "Client Error" not in raw:
        return f"{prefix}：{raw[:240]}"
    return f"{prefix}：{humanize_adapter_error(exc)}"


def run_adapter_sms_submit(adapter: Any, code: str) -> None:
    """统一执行 adapter.submit_sms，阻断上游 requests.HTTPError 等冒泡为 500。"""
    try:
        adapter.submit_sms(code)
    except ApiError:
        raise
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_AUTH_SMS_FAILED", format_auth_exception_message(exc, prefix="短信验证失败")) from exc


def run_adapter_captcha_submit(adapter: Any, code: str) -> None:
    """统一执行 adapter.submit_captcha（透传 DriveAuthRequired/ApiError，其余转 400）。"""
    try:
        adapter.submit_captcha(code)
    except (DriveAuthRequired, ApiError):
        raise
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", format_auth_exception_message(exc, prefix="图形验证码校验失败")) from exc


def call_qrcode_adapter_op(fn: Any, *args: Any, prefix: str, **kwargs: Any) -> Any:
    """统一执行扫码生成/轮询适配器调用，阻断网络/超时/HTTPError 冒泡为 500。"""
    try:
        return fn(*args, **kwargs)
    except ApiError:
        raise
    except Exception as exc:
        raise bad_request("DRIVE_ACCOUNT_AUTH_FAILED", format_auth_exception_message(exc, prefix=prefix)) from exc


def trigger_post_auth_cache_refresh(
    account: DriveAccount,
    *,
    was_active: bool,
    was_first_probe: bool,
    has_static_cache: bool,
    source: str,
    fallback_rebuild: Any,
) -> bool:
    """认证确认后统一收口：仅在 active 态触发；首次上线走自动补建目录+首扫，已在线则走增量缓存重建。"""
    if str(getattr(account, "runtime_status", "") or "").strip().lower() != "active":
        return False
    if schedule_post_probe_init_and_cache_rebuild(
        account,
        was_active=was_active,
        was_first_probe=was_first_probe,
        has_static_cache=has_static_cache,
        source=source,
    ):
        return True
    fallback_rebuild(int(account.id), source=source, rebuild_dynamic=True, rebuild_static=False)
    return True


def schedule_post_probe_init_and_cache_rebuild(
    account: DriveAccount,
    *,
    was_active: bool,
    was_first_probe: bool,
    has_static_cache: bool,
    source: str = "api.drive_accounts.probe",
) -> bool:
    """探测在线后收口：新建账号首探自动在云盘补建默认业务目录（如 /转存目录、/媒体库），并清除未探测前的缓存失败态触发首扫。"""
    if not bool(getattr(account, "enabled", False)) or str(getattr(account, "runtime_status", "") or "") != "active":
        return False
    account_id = int(account.id)
    from app.services import drive_account_lsdir_refresh_status as refresh_status
    from app.services.background_jobs import background_job_manager
    from app.services.drive_account_lsdir_scan import rebuild_drive_account_lsdir_cache_for_current_302_path
    from app.services.drive_account_roles import is_non_ingest_role
    from app.services.drive_accounts import log_drive_cache_refresh_result, resolve_drive_account_config

    st = refresh_status.get_status(account_id) or {}
    st_err = str(st.get("error") or "").strip().lower()
    had_preprobe_fail = str(st.get("state") or "") == "failed" and any(
        tok in st_err for tok in ("not_active", "inactive", "尚未完成", "在线探测")
    )
    if not (was_first_probe or (not was_active) or had_preprobe_fail):
        return False

    cfg = resolve_drive_account_config(account)
    role = str(cfg.get("account_role") or "standalone").strip().lower()
    dirs_to_ensure: list[str] = []
    if was_first_probe and not is_non_ingest_role(role):
        for k in ("default_transfer_dir", "default_library_root"):
            raw_d = str(cfg.get(k) or "").strip().replace("\\", "/")
            if raw_d and not raw_d.startswith("/"):
                raw_d = "/" + raw_d
            norm_d = raw_d.rstrip("/")
            if norm_d and norm_d != "/" and norm_d not in dirs_to_ensure:
                dirs_to_ensure.append(norm_d)

    def _run_init_and_rebuild() -> None:
        if dirs_to_ensure:
            from app.services.drive_provider_service import provider_ensure_dir

            for target_dir in dirs_to_ensure:
                try:
                    provider_ensure_dir(account_id, target_dir, create_if_missing=True)
                except Exception as exc:
                    logger.warning(
                        "首探自动建默认业务目录失败 account_id=%s dir=%s err=%s",
                        account_id,
                        target_dir,
                        exc,
                    )
        try:
            res = rebuild_drive_account_lsdir_cache_for_current_302_path(
                account_id,
                source=source,
                rebuild_dynamic=True,
                rebuild_static=bool(has_static_cache),
            )
            log_drive_cache_refresh_result(account_id, res, source=source)
        except Exception as exc:
            logger.debug("post-probe lsdir rebuild skipped account_id=%s err=%s", account_id, exc)

    if os.getenv("XXM_TESTING") == "1":
        _run_init_and_rebuild()
        return True

    background_job_manager.submit(
        "drive_init_dirs",
        _run_init_and_rebuild,
        name=f"drive_post_probe_init:{account_id}",
        dedup_key=f"drive_post_probe_init:{account_id}",
    )
    return True
