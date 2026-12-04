"""Platform-neutral tools exposed to the model."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg

from sophos.llm.context import format_history_message
from sophos.message_store import MessageStore
from sophos.messaging import MessageService
from sophos.platform import Capability, SendMessageRequest
from sophos.tools.base import Tool


class FinishWithoutReplyTool(Tool):
    category = "output"
    group = "messaging"
    name = "finish_without_reply"
    description = "结束当前工作流，不发送任何消息。无需回复或决定保持沉默时调用；不要把不回复的理由发到会话中。"
    parameters = {"type": "object", "properties": {}}

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        return {"status": "completed", "sent": False}


class SendMessageTool(Tool):
    category = "output"
    group = "messaging"
    name = "send_message"
    description = (
        "向当前或指定内部会话发送消息（支持附带已知 file_id 图片/文件）；"
        "消息、用户、文件和会话参数均使用 Sophos 内部 ID"
    )
    required_capabilities = frozenset({Capability.MESSAGE_SEND.value})
    parameters = {
        "type": "object",
        "properties": {
            "text": {"type": "string", "description": "文本内容（仅发送图片/文件附件时传空字符串 \"\"）"},
            "attachment_file_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "随消息发送的本地文件 ID 列表（来自上下文中的 #f123 等）",
            },
            "conversation_id": {"type": "integer", "description": "目标内部会话 ID；默认当前会话"},
            "reply_to_message_id": {"type": "integer", "description": "要回复的内部消息 ID"},
            "mention_user_ids": {
                "type": "array",
                "items": {"type": "integer"},
                "description": "要提及的内部用户 ID",
            },
            "background": {"type": "string", "description": "跨会话发送时必填的背景摘要"},
        },
        "required": ["text"],
    }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        service: MessageService = context["message_service"]
        current_conversation_id = int(context["conversation_id"])
        conversation_id = int(params.get("conversation_id") or current_conversation_id)
        background = str(params.get("background") or "").strip()
        if conversation_id != current_conversation_id and not background:
            return {"error": "跨会话发送必须提供 background，说明来源、原因和关键信息"}
        raw_text = params.get("text")
        text = re.sub(r"^\[回复[^\]]*\]\s*", "", str(raw_text)) if raw_text else ""
        attachment_ids = tuple(int(fid) for fid in (params.get("attachment_file_ids") or ()))
        if not text and not attachment_ids:
            return {"error": "text 和 attachment_file_ids 不能同时为空"}
        metadata: dict[str, Any] = {}
        if background:
            metadata["cross_context"] = {
                "summary": background,
                "source_conversation_id": current_conversation_id,
            }
        sent = await service.send_message(
            SendMessageRequest(
                conversation_id=conversation_id,
                text=text,
                reply_to_message_id=params.get("reply_to_message_id"),
                mention_user_ids=tuple(params.get("mention_user_ids") or ()),
                attachment_ids=attachment_ids,
                metadata=metadata,
            )
        )
        result: dict[str, Any] = {
            "status": "ok",
            "message_id": sent.message_id,
            "conversation_id": sent.conversation_id,
            "message_text": text,
        }
        if attachment_ids:
            result["attachment_file_ids"] = list(attachment_ids)
        return result


class RecallMessageTool(Tool):
    category = "output"
    group = "messaging"
    name = "recall_message"
    description = "撤回一条由内部消息 ID 指定的消息"
    required_capabilities = frozenset({Capability.MESSAGE_RECALL.value})
    parameters = {
        "type": "object",
        "properties": {"message_id": {"type": "integer", "description": "内部消息 ID"}},
        "required": ["message_id"],
    }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        service: MessageService = context["message_service"]
        await service.recall_message(int(params["message_id"]))
        return {"status": "ok", "message_id": int(params["message_id"])}


class QueryMessagesTool(Tool):
    group = "messaging"
    name = "query_messages"
    description = "按时间查询当前或指定内部会话的历史消息"
    parameters = {
        "type": "object",
        "properties": {
            "conversation_id": {"type": "integer", "description": "内部会话 ID；默认当前会话"},
            "anchor_time": {"type": "string", "description": "锚点时间 YYYY-MM-DD HH:MM；默认当前时间"},
            "before_minutes": {"type": "integer", "description": "锚点前分钟数，默认 5"},
            "after_minutes": {"type": "integer", "description": "锚点后分钟数，默认 0"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 100, "description": "返回数量，默认 30"},
        },
    }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        store: MessageStore = context["store"]
        conversation_id = int(params.get("conversation_id") or context["conversation_id"])
        timezone = ZoneInfo(context.get("timezone") or "Asia/Shanghai")
        anchor_value = params.get("anchor_time")
        try:
            anchor = (
                datetime.strptime(str(anchor_value), "%Y-%m-%d %H:%M").replace(tzinfo=timezone)
                if anchor_value
                else datetime.now(tz=timezone)
            )
        except ValueError:
            return {"error": f"时间格式错误，应为 YYYY-MM-DD HH:MM，收到: {anchor_value}"}
        start = (anchor - timedelta(minutes=int(params.get("before_minutes", 5)))).astimezone(UTC)
        end = (anchor + timedelta(minutes=int(params.get("after_minutes", 0)))).astimezone(UTC)
        limit = min(max(int(params.get("limit", 30)), 1), 100)
        rows = await store.query_by_time_range(
            conversation_id=conversation_id,
            start=start,
            end=end,
            limit=limit,
        )
        await store.touch_accessed([int(row["id"]) for row in rows])
        lines = [format_history_message(row) for row in rows]
        return {
            "conversation_id": conversation_id,
            "messages": "\n".join(lines) if lines else "(无记录)",
            "count": len(lines),
        }


class GetUserTool(Tool):
    group = "directory"
    name = "get_user"
    description = "查询内部用户及其已认证或已观察的平台身份"
    parameters = {
        "type": "object",
        "properties": {"user_id": {"type": "integer", "description": "内部用户 ID"}},
        "required": ["user_id"],
    }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        pool: asyncpg.Pool = context["pool"]
        user_id = int(params["user_id"])
        user = await pool.fetchrow("SELECT id, display_name, metadata FROM users WHERE id = $1", user_id)
        if not user:
            return {"error": f"用户不存在: {user_id}"}
        identities = await pool.fetch(
            """
            SELECT id, platform, identity_namespace, display_name, verification_method, verified_at
            FROM user_identities WHERE user_id = $1 ORDER BY id
            """,
            user_id,
        )
        roles = await pool.fetch("SELECT role FROM user_roles WHERE user_id = $1 ORDER BY role", user_id)
        return {
            "user_id": user_id,
            "display_name": user["display_name"],
            "roles": [row["role"] for row in roles],
            "identities": [dict(row) for row in identities],
        }


class GetConversationTool(Tool):
    group = "directory"
    name = "get_conversation"
    description = "查询内部会话的类型、名称、父会话和当前适配器能力"
    parameters = {
        "type": "object",
        "properties": {"conversation_id": {"type": "integer", "description": "内部会话 ID"}},
        "required": ["conversation_id"],
    }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        conversation_id = int(params["conversation_id"])
        conversation = await context["platform_store"].get_conversation(conversation_id)
        if conversation is None:
            return {"error": f"会话不存在: {conversation_id}"}
        result = {
            "conversation_id": conversation.conversation_id,
            "kind": conversation.kind.value,
            "display_name": conversation.display_name,
            "parent_conversation_id": conversation.parent_conversation_id,
        }
        if conversation.account_id == context.get("account_id"):
            result["capabilities"] = sorted(context.get("adapter_capabilities", ()))
        return result


ALL_MESSAGING_TOOLS: list[Tool] = [
    SendMessageTool(),
    FinishWithoutReplyTool(),
    RecallMessageTool(),
    QueryMessagesTool(),
    GetUserTool(),
    GetConversationTool(),
]
