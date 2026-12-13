"""v2.29.0 AI 智能体（Agent）REST API 路由（挂载 `/api/ai-agent`）。"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.core.deps import (
    CurrentUser,
    get_current_user,
    get_current_user_scoped,
    require_permissions,
    require_permissions_scoped,
)
from app.core.errors import bad_request
from app.core.permissions import TASK_READ, TASK_WRITE
from app.core.net_safety import get_client_ip
from app.db.session import get_db
from app.schemas.ai_agent import (
    AgentApprovalRejectIn,
    AgentChatIn,
    AgentSessionCreateIn,
    AgentSettingsTestIn,
    AgentSettingsUpdateIn,
)
from app.services import audit, wecom_agent
from app.services.ai_agent import (
    approve_action,
    approve_action_scoped,
    create_session,
    delete_session,
    delete_wecom_agent_menu_scoped,
    get_session_detail,
    get_wecom_agent_menu_scoped,
    list_sessions,
    list_tool_catalog,
    load_agent_config,
    read_agent_upload_file,
    reject_action,
    save_agent_config,
    send_chat_message,
    send_chat_message_scoped,
    sync_wecom_agent_menu_scoped,
    test_agent_connection,
    test_agent_connection_scoped,
    test_wecom_agent_send_scoped,
)

router = APIRouter()


def _run_with_optional_override_db(request: Request, *, with_db, scoped):
    """长 I/O 路由默认走短会话零 get_db；若单测显式 override get_db 则透传测试会话。"""
    overrides = getattr(getattr(request, "app", None), "dependency_overrides", None) or {}
    override_fn = overrides.get(get_db)
    if callable(override_fn):
        res = override_fn()
        if hasattr(res, "__next__"):
            test_db = next(res)
            try:
                return with_db(test_db)
            finally:
                next(res, None)
        return with_db(res)
    return scoped()


@router.get("/settings", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_settings(db: Session = Depends(get_db)) -> dict[str, Any]:
    return load_agent_config(db).describe()


@router.put("/settings", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_agent_settings(
    payload: AgentSettingsUpdateIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    try:
        cfg = save_agent_config(
            db,
            payload.model_dump(exclude_unset=True),
            updated_by=str(getattr(current.user, "username", "") or ""),
        )
    except ValueError as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))
    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action="ai_agent.settings_update",
        target_type="system_config",
        target_id="ai_agent_settings",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return cfg.describe()


@router.post("/settings/test", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_agent_settings_test(
    request: Request,
    payload: AgentSettingsTestIn | None = None,
) -> dict[str, Any]:
    try:
        override = payload.model_dump(exclude_unset=True) if payload is not None else None
        return _run_with_optional_override_db(
            request,
            with_db=lambda test_db: test_agent_connection(test_db, override=override),
            scoped=lambda: test_agent_connection_scoped(override=override),
        )
    except ValueError as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))


@router.get("/tools", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_tools(current: CurrentUser = Depends(get_current_user)) -> dict[str, Any]:
    items = list_tool_catalog(current)
    return {"total": len(items), "items": items}


@router.get("/sessions", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_sessions(
    limit: int = Query(default=40, ge=1, le=100),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    items = list_sessions(db, current, limit=limit)
    return {"total": len(items), "items": items}


@router.post("/sessions", dependencies=[Depends(require_permissions(TASK_READ))])
def post_agent_session(
    payload: AgentSessionCreateIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    title = payload.title if payload is not None else None
    return create_session(db, current, title=title)


@router.get("/sessions/{session_id:int}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_session(
    session_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return get_session_detail(db, current, session_id)


@router.delete("/sessions/{session_id:int}", dependencies=[Depends(require_permissions(TASK_READ))])
def delete_agent_session(
    session_id: int,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    return delete_session(db, current, session_id)


@router.post("/sessions/{session_id:int}/chat", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def post_agent_chat(
    session_id: int,
    payload: AgentChatIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    return _run_with_optional_override_db(
        request,
        with_db=lambda test_db: send_chat_message(
            test_db, current, session_id=session_id, content=payload.content, images=payload.images
        ),
        scoped=lambda: send_chat_message_scoped(
            current, session_id=session_id, content=payload.content, images=payload.images
        ),
    )


@router.get("/sessions/{session_id:int}/uploads/{filename}", dependencies=[Depends(require_permissions(TASK_READ))])
def get_agent_upload_image(
    session_id: int,
    filename: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> Response:
    """v2.42.1: 鉴权读取 AI 助手多模态图片附件（严格校验会话归属与文件名白名单）。"""
    raw, mime = read_agent_upload_file(db, current, session_id=session_id, filename=filename)
    return Response(
        content=raw,
        media_type=mime,
        headers={
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/approvals/{approval_id:int}/approve", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def post_agent_approval_approve(
    approval_id: int,
    request: Request,
    current: CurrentUser = Depends(get_current_user_scoped),
) -> dict[str, Any]:
    client_ip = get_client_ip(request)
    ua = request.headers.get("user-agent")
    return _run_with_optional_override_db(
        request,
        with_db=lambda test_db: approve_action(
            test_db, current, approval_id=approval_id, ip=client_ip, user_agent=ua
        ),
        scoped=lambda: approve_action_scoped(
            current, approval_id=approval_id, ip=client_ip, user_agent=ua
        ),
    )


@router.post("/approvals/{approval_id:int}/reject", dependencies=[Depends(require_permissions(TASK_READ))])
def post_agent_approval_reject(
    approval_id: int,
    request: Request,
    payload: AgentApprovalRejectIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    reason = payload.reason if payload is not None else None
    return reject_action(
        db,
        current,
        approval_id=approval_id,
        reason=reason,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
    )


class WecomAgentConfigIn(BaseModel):
    enabled: bool | None = None
    corp_id: str | None = Field(default=None, max_length=128)
    corp_secret: str | None = Field(default=None, max_length=256)
    agent_id: str | None = Field(default=None, max_length=64)
    token: str | None = Field(default=None, max_length=128)
    encoding_aes_key: str | None = Field(default=None, max_length=64)
    api_origin: str | None = Field(default=None, max_length=256)
    allowed_users: list[str] | str | None = None
    allow_all_users: bool | None = None
    default_touser: str | None = Field(default=None, max_length=128)
    auto_save_links: bool | None = None
    sync_notify: bool | None = None
    notify_enabled: bool | None = None


class WecomAgentTestIn(BaseModel):
    to_user: str | None = Field(default=None, max_length=128)


class WecomMenuSyncIn(BaseModel):
    buttons: list[dict[str, Any]] | None = None


@router.get("/wecom", dependencies=[Depends(require_permissions(TASK_READ))])
def get_wecom_agent_config_api(db: Session = Depends(get_db)) -> dict[str, Any]:
    """v2.37.13: 获取企业微信 AI 智能体回调配置（敏感字段脱敏，支持自动继承通知设置 QYWX_AM）。"""
    return wecom_agent.mask_wecom_agent_config(wecom_agent.load_wecom_agent_config(db))


@router.put("/wecom", dependencies=[Depends(require_permissions(TASK_WRITE))])
def put_wecom_agent_config_api(
    payload: WecomAgentConfigIn,
    request: Request,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> dict[str, Any]:
    """v2.37.13: 保存企业微信 AI 智能体回调配置（凭据经 Fernet 加密落库）。"""
    try:
        saved = wecom_agent.save_wecom_agent_config(db, payload.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))
    audit.write_audit_log(
        db,
        actor_user_id=int(current.user.id),
        action="ai_agent.wecom_update",
        target_type="system_config",
        target_id="wecom_agent_config",
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
    )
    db.commit()
    return wecom_agent.mask_wecom_agent_config(saved)


@router.post("/wecom/test", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_wecom_agent_test_api(
    request: Request,
    payload: WecomAgentTestIn | None = None,
) -> dict[str, Any]:
    """v2.37.13: 发送企业微信自建应用测试消息，验证 CorpID/Secret/AgentID 连通性。"""
    to_user = payload.to_user if payload else None
    return _run_with_optional_override_db(
        request,
        with_db=lambda test_db: wecom_agent.test_wecom_agent_send(test_db, to_user=to_user),
        scoped=lambda: test_wecom_agent_send_scoped(to_user=to_user),
    )


@router.get("/wecom/menu", dependencies=[Depends(require_permissions_scoped(TASK_READ))])
def get_wecom_agent_menu_api(request: Request) -> dict[str, Any]:
    """获取企业微信自建应用默认菜单模板及当前线上自定义菜单。"""
    return _run_with_optional_override_db(
        request,
        with_db=lambda test_db: wecom_agent.get_wecom_agent_menu(test_db),
        scoped=get_wecom_agent_menu_scoped,
    )


@router.post("/wecom/menu/sync", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def post_wecom_agent_menu_sync_api(
    request: Request,
    payload: WecomMenuSyncIn | None = None,
) -> dict[str, Any]:
    """将默认或自定义菜单下发同步到企业微信自建应用底部菜单栏。"""
    buttons = payload.buttons if payload else None
    try:
        return _run_with_optional_override_db(
            request,
            with_db=lambda test_db: wecom_agent.sync_wecom_agent_menu(test_db, buttons=buttons),
            scoped=lambda: sync_wecom_agent_menu_scoped(buttons=buttons),
        )
    except ValueError as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))
    except Exception as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))


@router.delete("/wecom/menu", dependencies=[Depends(require_permissions_scoped(TASK_WRITE))])
def delete_wecom_agent_menu_api(request: Request) -> dict[str, Any]:
    """清空企业微信自建应用的自定义菜单。"""
    try:
        return _run_with_optional_override_db(
            request,
            with_db=lambda test_db: wecom_agent.delete_wecom_agent_menu(test_db),
            scoped=delete_wecom_agent_menu_scoped,
        )
    except Exception as exc:
        raise bad_request("AI_AGENT_CONFIG_INVALID", str(exc))
