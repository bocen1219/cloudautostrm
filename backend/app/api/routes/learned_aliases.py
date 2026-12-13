"""v3.1.0 (Batch 3 · B-1): AI 自动沉淀本地别名词典薄路由（fat_route_db_calls=0）。"""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field, StrictBool
from sqlalchemy.orm import Session

from app.core.deps import CurrentUser, get_current_user, require_permissions
from app.core.errors import bad_request, not_found
from app.core.net_safety import get_client_ip
from app.core.permissions import TASK_READ, TASK_WRITE
from app.db.session import get_db
from app.services import audit
from app.services.monitor_organize import learned_aliases as svc

router = APIRouter()


class LearnedAliasesSettingsIn(BaseModel):
    auto_learn_enabled: StrictBool


class LearnedAliasUnblockIn(BaseModel):
    alias_key: str = Field(..., min_length=1, max_length=120)


class LearnedAliasesClearIn(BaseModel):
    clear_blocked: StrictBool = False


def _record_audit(db: Session, current: CurrentUser, request: Request, *, action: str, target_type: str, target_id: str, detail: str) -> None:
    audit.write_audit_log(
        db,
        actor_user_id=current.user.id,
        action=action,
        target_type=target_type,
        target_id=target_id,
        ip=get_client_ip(request),
        user_agent=request.headers.get("user-agent"),
        success=True,
        detail=detail,
    )


@router.get("/learned-aliases", dependencies=[Depends(require_permissions(TASK_READ))])
def get_learned_aliases_endpoint(db: Session = Depends(get_db)):
    """纯只读返回 AI 自动沉淀本地别名词典与禁学名单。"""
    return svc.get_learned_aliases_snapshot(db)


@router.patch("/learned-aliases/settings", dependencies=[Depends(require_permissions(TASK_WRITE))])
def update_learned_aliases_settings_endpoint(
    request: Request,
    payload: LearnedAliasesSettingsIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    try:
        res = svc.update_learned_aliases_settings(db, auto_learn_enabled=bool(payload.auto_learn_enabled))
    except ValueError as exc:
        raise bad_request("VALIDATION_ERROR", str(exc)) from exc
    _record_audit(
        db, current, request,
        action="monitor_organize.learned_aliases.settings.update",
        target_type="system_config",
        target_id=svc.LEARNED_TITLE_ALIASES_KEY,
        detail=f"auto_learn_enabled={payload.auto_learn_enabled}",
    )
    db.commit()
    return res


@router.post("/learned-aliases/{alias_id}/promote", dependencies=[Depends(require_permissions(TASK_WRITE))])
def promote_learned_alias_endpoint(
    request: Request,
    alias_id: str,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = svc.promote_learned_alias(db, alias_id)
    if res is None:
        raise not_found("LEARNED_ALIAS_NOT_FOUND", "未找到对应的自动学习别名")
    _record_audit(
        db, current, request,
        action="monitor_organize.learned_aliases.promote",
        target_type="learned_alias",
        target_id=alias_id,
        detail=f"pattern={res.get('pattern')}",
    )
    db.commit()
    return res


@router.delete("/learned-aliases/{alias_id}", dependencies=[Depends(require_permissions(TASK_WRITE))])
def delete_learned_alias_endpoint(
    request: Request,
    alias_id: str,
    block: bool = Query(default=True),
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = svc.delete_learned_alias(db, alias_id, block=bool(block))
    if res is None:
        raise not_found("LEARNED_ALIAS_NOT_FOUND", "未找到对应的自动学习别名")
    _record_audit(
        db, current, request,
        action="monitor_organize.learned_aliases.delete",
        target_type="learned_alias",
        target_id=alias_id,
        detail=f"block={bool(block)}",
    )
    db.commit()
    return res


@router.post("/learned-aliases/unblock", dependencies=[Depends(require_permissions(TASK_WRITE))])
def unblock_learned_alias_endpoint(
    request: Request,
    payload: LearnedAliasUnblockIn,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    res = svc.unblock_learned_alias_key(db, alias_key=payload.alias_key)
    _record_audit(
        db, current, request,
        action="monitor_organize.learned_aliases.unblock",
        target_type="learned_alias",
        target_id=payload.alias_key[:64],
        detail="unblocked",
    )
    db.commit()
    return res


@router.post("/learned-aliases/clear", dependencies=[Depends(require_permissions(TASK_WRITE))])
def clear_learned_aliases_endpoint(
    request: Request,
    payload: LearnedAliasesClearIn | None = None,
    current: CurrentUser = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    body = payload or LearnedAliasesClearIn()
    res = svc.clear_all_learned_aliases(db, clear_blocked=bool(body.clear_blocked))
    _record_audit(
        db, current, request,
        action="monitor_organize.learned_aliases.clear",
        target_type="system_config",
        target_id=svc.LEARNED_TITLE_ALIASES_KEY,
        detail=f"clear_blocked={bool(body.clear_blocked)}",
    )
    db.commit()
    return res
