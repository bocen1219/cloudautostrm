"""v2.29.0 AI 智能体（Agent）服务包。"""

from app.services.ai_agent.config import (
    AI_AGENT_CONFIG_KEY,
    AgentConfig,
    load_agent_config,
    save_agent_config,
    test_agent_connection,
)
from app.services.ai_agent.runtime import (
    approve_action,
    create_session,
    delete_session,
    get_session_detail,
    list_sessions,
    read_agent_upload_file,
    reject_action,
    send_chat_message,
)
from app.services.ai_agent.scoped_ops import (
    approve_action_scoped,
    delete_wecom_agent_menu_scoped,
    get_wecom_agent_menu_scoped,
    send_chat_message_scoped,
    sync_wecom_agent_menu_scoped,
    test_agent_connection_scoped,
    test_wecom_agent_send_scoped,
)
from app.services.ai_agent.tools import list_tool_catalog

__all__ = [
    "AI_AGENT_CONFIG_KEY",
    "AgentConfig",
    "load_agent_config",
    "save_agent_config",
    "test_agent_connection",
    "test_agent_connection_scoped",
    "list_tool_catalog",
    "list_sessions",
    "create_session",
    "get_session_detail",
    "delete_session",
    "send_chat_message",
    "send_chat_message_scoped",
    "read_agent_upload_file",
    "approve_action",
    "approve_action_scoped",
    "reject_action",
    "test_wecom_agent_send_scoped",
    "get_wecom_agent_menu_scoped",
    "sync_wecom_agent_menu_scoped",
    "delete_wecom_agent_menu_scoped",
]
