"""v3.2.2: AI 智能体长 I/O 短会话编排器（LLM HTTP / 外部工具 / 企微 HTTP 期间零持 DB 连接）。"""

from __future__ import annotations

from datetime import datetime
import json
import time
from typing import Any
import uuid

from sqlalchemy import select, update as _sa_update

from app.core.deps import CurrentUser
from app.core.errors import bad_request, forbidden, not_found
from app.db.session import session_scope
from app.models.ai_agent import AgentActionApproval, AgentMessage, AgentSession
from app.services import audit, wecom_agent
from app.services.ai_agent import runtime as _rt
from app.services.ai_agent.config import AgentConfig, load_agent_config, test_agent_connection
from app.services.ai_agent.tools import (
    TOOL_MAP,
    execute_tool,
    get_openai_tools_for_user,
    has_tool_permission,
    truncate_tool_output,
)


def _normalize_tool_calls(tool_calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    for tc in tool_calls:
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        call_id = str(tc.get("id") or f"call_{uuid.uuid4().hex[:12]}")
        name = str(fn.get("name") or "").strip()
        args_str = fn.get("arguments")
        if not isinstance(args_str, str):
            args_str = json.dumps(args_str or {}, ensure_ascii=False)
        normalized.append({"id": call_id, "type": "function", "function": {"name": name, "arguments": args_str}})
    return normalized


def _persist_turn_calls_and_approvals(
    current: CurrentUser,
    *,
    sess_id: int,
    cfg: AgentConfig,
    content: str,
    meta: dict[str, Any],
    normalized_calls: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[tuple[str, str, dict[str, Any], str]], list[tuple[int, str, str, str]]]:
    new_msgs: list[dict[str, Any]] = []
    new_approvals: list[dict[str, Any]] = []
    auto_calls: list[tuple[str, str, dict[str, Any], str]] = []
    pending_summary: list[tuple[int, str, str, str]] = []
    with session_scope() as db:
        stored_calls = _rt._mask_tool_calls_for_storage(normalized_calls)
        assistant_msg = AgentMessage(
            session_id=sess_id,
            role="assistant",
            content=content,
            tool_calls_json=json.dumps(stored_calls, ensure_ascii=False),
            meta_json=json.dumps(meta, ensure_ascii=False),
        )
        db.add(assistant_msg)
        db.flush()
        new_msgs.append(_rt._serialize_message(assistant_msg))

        for tc in normalized_calls:
            call_id = tc["id"]
            tool_name = tc["function"]["name"]
            args = _rt._parse_tool_arguments(tc["function"]["arguments"])
            spec = TOOL_MAP.get(tool_name)
            if spec is None:
                tmsg = AgentMessage(
                    session_id=sess_id,
                    role="tool",
                    tool_name=tool_name,
                    tool_call_id=call_id,
                    content=truncate_tool_output({"ok": False, "error": f"未知工具：{tool_name}"}),
                    meta_json=json.dumps({"risk_level": "read", "ok": False}, ensure_ascii=False),
                )
                db.add(tmsg)
                db.flush()
                new_msgs.append(_rt._serialize_message(tmsg))
                continue

            risk = spec.resolve_risk(args)
            needs_approval = (risk == "high") or (risk == "medium" and not cfg.auto_execute_medium)
            if needs_approval:
                title, summary = spec.build_approval_text(args)
                approval = AgentActionApproval(
                    session_id=sess_id,
                    user_id=int(current.user.id),
                    tool_call_id=call_id,
                    tool_name=tool_name,
                    risk_level=risk,
                    title=title[:255],
                    summary=summary,
                    arguments_json=_rt._encode_approval_args_for_storage(tool_name, args),
                    status="pending",
                )
                db.add(approval)
                db.flush()
                new_approvals.append(_rt._serialize_approval(approval))
                pending_summary.append((int(approval.id), str(risk), str(approval.title), str(approval.summary)))
            else:
                auto_calls.append((call_id, tool_name, args, risk))
        sess_row = db.get(AgentSession, sess_id)
        if sess_row is not None:
            sess_row.updated_at = datetime.utcnow()
        db.commit()
    return new_msgs, new_approvals, auto_calls, pending_summary


def _append_assistant_note_scoped(*, sess_id: int, content: str, meta: dict[str, Any]) -> dict[str, Any]:
    with session_scope() as db:
        msg = AgentMessage(
            session_id=sess_id,
            role="assistant",
            content=content,
            meta_json=json.dumps(meta, ensure_ascii=False),
        )
        db.add(msg)
        sess_row = db.get(AgentSession, sess_id)
        if sess_row is not None:
            sess_row.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(msg)
        return _rt._serialize_message(msg)


def _run_agent_loop_scoped(
    current: CurrentUser,
    *,
    sess_id: int,
    cfg: AgentConfig,
    active_user_msg_id: int | None = None,
    active_images: list[str] | None = None,
) -> dict[str, Any]:
    """多轮 ReAct 短会话循环：每轮仅在读写 DB 时短暂借用连接，发起大模型 HTTP 前彻底归还连接池。"""
    tools_schema = get_openai_tools_for_user(current)
    created_messages: list[dict[str, Any]] = []
    created_approvals: list[dict[str, Any]] = []
    steps_used = 0
    fallback_mode = False
    turn_has_images = bool(active_images)

    with session_scope() as db:
        turn_model = _rt._resolve_multimodal_model(db, cfg, has_images=turn_has_images)

    while steps_used < cfg.max_tool_steps:
        steps_used += 1
        with session_scope() as db:
            messages = _rt._build_openai_messages(
                db,
                sess_id,
                _rt._build_system_prompt(cfg, fallback_json_mode=fallback_mode, tools_schema=tools_schema),
                include_tool_roles=not fallback_mode,
                attach_images_for_msg_id=active_user_msg_id if turn_has_images else None,
                active_images=active_images if turn_has_images else None,
            )

        # DB 会话已关闭归还连接池，LLM 长 HTTP 期间零占用 SQLite/MySQL 连接
        content, tool_calls, meta, used_fb = _rt._call_llm_completion(
            cfg,
            messages=messages,
            tools_schema=[] if fallback_mode else tools_schema,
            session_id=f"cloudautostrm-agent-{sess_id}",
            model_override=turn_model,
            has_images=turn_has_images,
        )
        if used_fb:
            fallback_mode = True

        if not tool_calls:
            created_messages.append(
                _append_assistant_note_scoped(sess_id=sess_id, content=content or "已完成操作。", meta=meta)
            )
            break

        normalized_calls = _normalize_tool_calls(tool_calls)
        msgs_part, aps_part, auto_calls, pending_summary = _persist_turn_calls_and_approvals(
            current,
            sess_id=sess_id,
            cfg=cfg,
            content=content,
            meta=meta,
            normalized_calls=normalized_calls,
        )
        created_messages.extend(msgs_part)
        created_approvals.extend(aps_part)

        for call_id, tool_name, args, risk in auto_calls:
            t0 = time.monotonic()
            with session_scope() as db:
                result = execute_tool(db, current, tool_name, args)
                cost_ms = int((time.monotonic() - t0) * 1000)
                tmsg = AgentMessage(
                    session_id=sess_id,
                    role="tool",
                    tool_name=tool_name,
                    tool_call_id=call_id,
                    content=truncate_tool_output(result),
                    meta_json=json.dumps(
                        {"risk_level": risk, "latency_ms": cost_ms, "ok": bool(result.get("ok", True))},
                        ensure_ascii=False,
                    ),
                )
                db.add(tmsg)
                sess_row = db.get(AgentSession, sess_id)
                if sess_row is not None:
                    sess_row.updated_at = datetime.utcnow()
                db.commit()
                db.refresh(tmsg)
                created_messages.append(_rt._serialize_message(tmsg))

        if pending_summary:
            lines = ["以下操作涉及写入或高危变更，已暂停等待你的确认："]
            for _apid, risk_val, title_val, summary_val in pending_summary:
                badge = "高危" if risk_val == "high" else "中危"
                lines.append(f"- **[{badge}] {title_val}**：{summary_val}")
            lines.append("\n请核对下方确认卡片，点击 **「批准执行」** 后我将继续完成，或点击 **「拒绝」** 取消。")
            created_messages.append(
                _append_assistant_note_scoped(
                    sess_id=sess_id,
                    content="\n".join(lines),
                    meta={"awaiting_approval": True, "approval_ids": [p[0] for p in pending_summary]},
                )
            )
            break
    else:
        created_messages.append(
            _append_assistant_note_scoped(
                sess_id=sess_id,
                content=f"已达到单轮最大工具调用步数上限（{cfg.max_tool_steps} 步），为避免死循环已暂停。如需继续请直接告诉我。",
                meta={"max_steps_reached": True},
            )
        )

    with session_scope() as db:
        detail = _rt.get_session_detail(db, current, sess_id)
    return {
        "ok": True,
        "session": detail["session"],
        "new_messages": created_messages,
        "new_approvals": created_approvals,
        "messages": detail["messages"],
        "approvals": detail["approvals"],
    }


def send_chat_message_scoped(
    current: CurrentUser,
    *,
    session_id: int,
    content: str,
    images: list[str] | None = None,
) -> dict[str, Any]:
    """短会话版 AI 对话入口：避免长 LLM HTTP / 工具 I/O 占用 SQLite 连接池。"""
    text = str(content or "").strip()
    cleaned_images = _rt.validate_chat_images(images)
    if not text and not cleaned_images:
        raise bad_request("AI_AGENT_EMPTY_MESSAGE", "消息内容与图片不能同时为空")
    if not text and cleaned_images:
        text = "请帮我分析这张图片。"

    with session_scope() as db:
        cfg = load_agent_config(db)
        if not cfg.enabled:
            raise bad_request("AI_AGENT_DISABLED", "AI 智能体功能未启用，请先在智能体设置中开启")
        if not cfg.available:
            raise bad_request(
                "AI_AGENT_NOT_CONFIGURED",
                "尚未配置可用的大模型 API（请先在「设置 → AI 识别」配置，或在智能体设置中填写独立 API）",
            )
        sess = _rt._get_owned_session(db, current, session_id)
        pending = (
            db.execute(
                select(AgentActionApproval.id).where(
                    AgentActionApproval.session_id == int(sess.id),
                    AgentActionApproval.status == "pending",
                )
            )
            .scalars()
            .all()
        )
        if pending:
            raise bad_request(
                "AI_AGENT_APPROVAL_PENDING",
                f"当前会话还有 {len(pending)} 项待确认操作，请先点击「批准执行」或「拒绝」后再继续对话",
            )
        if sess.title == "新对话":
            sess.title = text.replace("\n", " ")[:40]
        image_refs = _rt.save_chat_images_to_disk(int(sess.id), cleaned_images) if cleaned_images else []
        user_meta = (
            json.dumps({"image_refs": image_refs, "image_count": len(image_refs)}, ensure_ascii=False)
            if image_refs
            else None
        )
        if user_meta and len(user_meta.encode("utf-8")) > _rt._MAX_META_JSON_BYTES:
            user_meta = json.dumps({"image_count": len(image_refs)}, ensure_ascii=False)
        user_msg = AgentMessage(
            session_id=int(sess.id),
            role="user",
            content=text,
            meta_json=user_meta,
        )
        db.add(user_msg)
        sess.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(user_msg)
        sess_id = int(sess.id)
        user_msg_id = int(user_msg.id)

    return _run_agent_loop_scoped(
        current,
        sess_id=sess_id,
        cfg=cfg,
        active_user_msg_id=user_msg_id,
        active_images=cleaned_images,
    )


def approve_action_scoped(
    current: CurrentUser,
    *,
    approval_id: int,
    expected_session_id: int | None = None,
    allow_high_risk: bool = True,
    ip: str | None = None,
    user_agent: str | None = None,
) -> dict[str, Any]:
    """短会话版审批执行：CAS 抢占、工具执行与后续 LLM 总结分会话提交，零长占 DB 连接。"""
    with session_scope() as db:
        ap = db.get(AgentActionApproval, int(approval_id))
        if ap is None or int(ap.user_id) != int(current.user.id):
            raise not_found("AI_AGENT_APPROVAL_NOT_FOUND", f"待审批操作 #{approval_id} 不存在")
        if expected_session_id is not None and int(ap.session_id) != int(expected_session_id):
            raise not_found("AI_AGENT_APPROVAL_NOT_FOUND", f"待审批操作 #{approval_id} 不存在")
        if ap.status != "pending":
            raise bad_request("AI_AGENT_APPROVAL_ALREADY_DECIDED", f"该操作已处理（当前状态：{ap.status}）")
        if not allow_high_risk and str(ap.risk_level or "").strip().lower() == "high":
            raise forbidden(
                "AI_AGENT_HIGH_RISK_IM_FORBIDDEN",
                f"操作 #{approval_id}（{ap.title}）属于高危敏感操作，禁止在 IM 渠道内批准，请登录 Web 管理台核对后手动批准",
            )
        spec = TOOL_MAP.get(str(ap.tool_name or ""))
        if spec is not None and not has_tool_permission(current, spec.required_permission):
            raise forbidden(
                "AUTH_FORBIDDEN",
                f"当前账号缺少批准并执行 `{ap.tool_name}` 所需权限（{spec.required_permission}）",
            )
        sess = _rt._get_owned_session(db, current, int(ap.session_id))
        sess_id = int(sess.id)
        tool_name = str(ap.tool_name or "")
        tool_call_id = str(ap.tool_call_id or "")
        risk_level = str(ap.risk_level or "medium")
        args = _rt._decode_approval_args_from_storage(ap.arguments_json)
        cas_res = db.execute(
            _sa_update(AgentActionApproval)
            .where(
                AgentActionApproval.id == int(approval_id),
                AgentActionApproval.user_id == int(current.user.id),
                AgentActionApproval.status == "pending",
            )
            .values(status="approved", decided_by=int(current.user.id), decided_at=datetime.utcnow())
        )
        if int(cas_res.rowcount or 0) != 1:
            db.rollback()
            raise bad_request("AI_AGENT_APPROVAL_ALREADY_DECIDED", "该操作已由其他请求处理，请勿重复提交")
        db.commit()

    t0 = time.monotonic()
    with session_scope() as db:
        result = execute_tool(db, current, tool_name, args)
        cost_ms = int((time.monotonic() - t0) * 1000)
        ok_flag = bool(result.get("ok", True))
        ap_row = db.get(AgentActionApproval, int(approval_id))
        if ap_row is not None:
            ap_row.status = "executed" if ok_flag else "failed"
            ap_row.result_json = truncate_tool_output(result)
            if tool_name in _rt._SENSITIVE_APPROVAL_TOOLS or _rt._has_sensitive_arg(args):
                ap_row.arguments_json = json.dumps(_rt._mask_approval_args(args), ensure_ascii=False)
        audit.write_audit_log(
            db,
            actor_user_id=int(current.user.id),
            action=f"ai_agent.approve.{tool_name or 'tool'}",
            target_type="ai_agent_approval",
            target_id=str(approval_id),
            ip=ip,
            user_agent=user_agent,
            success=ok_flag,
            detail=f"session_id={sess_id} latency_ms={cost_ms}",
        )
        tmsg = AgentMessage(
            session_id=sess_id,
            role="tool",
            tool_name=tool_name or "tool",
            tool_call_id=tool_call_id,
            content=truncate_tool_output(result),
            meta_json=json.dumps(
                {"risk_level": risk_level, "approved": True, "latency_ms": cost_ms, "ok": ok_flag},
                ensure_ascii=False,
            ),
        )
        db.add(tmsg)
        sess_row = db.get(AgentSession, sess_id)
        if sess_row is not None:
            sess_row.updated_at = datetime.utcnow()
        db.commit()
        db.refresh(tmsg)
        tmsg_serialized = _rt._serialize_message(tmsg)
        still_pending = (
            db.execute(
                select(AgentActionApproval.id).where(
                    AgentActionApproval.session_id == sess_id,
                    AgentActionApproval.status == "pending",
                )
            )
            .scalars()
            .first()
        )
        cfg = load_agent_config(db)

    if still_pending is None and cfg.available:
        return _run_agent_loop_scoped(current, sess_id=sess_id, cfg=cfg)

    with session_scope() as db:
        detail = _rt.get_session_detail(db, current, sess_id)
    return {
        "ok": True,
        "session": detail["session"],
        "new_messages": [tmsg_serialized],
        "new_approvals": [],
        "messages": detail["messages"],
        "approvals": detail["approvals"],
    }


def test_agent_connection_scoped(override: dict[str, Any] | None = None) -> dict[str, Any]:
    """短会话加载 AI Agent 配置后立即关闭连接，再发起外部 LLM 连通性测试。"""
    with session_scope() as db:
        cfg = load_agent_config(db)
    return test_agent_connection(None, override=override, cfg=cfg)


def test_wecom_agent_send_scoped(*, to_user: str | None = None) -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.test_wecom_agent_send(db, to_user=to_user)


def get_wecom_agent_menu_scoped() -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.get_wecom_agent_menu(db)


def sync_wecom_agent_menu_scoped(*, buttons: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.sync_wecom_agent_menu(db, buttons=buttons)


def delete_wecom_agent_menu_scoped() -> dict[str, Any]:
    with session_scope() as db:
        return wecom_agent.delete_wecom_agent_menu(db)


__all__ = [
    "send_chat_message_scoped",
    "approve_action_scoped",
    "test_agent_connection_scoped",
    "test_wecom_agent_send_scoped",
    "get_wecom_agent_menu_scoped",
    "sync_wecom_agent_menu_scoped",
    "delete_wecom_agent_menu_scoped",
]
