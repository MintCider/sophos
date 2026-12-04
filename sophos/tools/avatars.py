"""头像查看工具。"""

from __future__ import annotations

import logging
from typing import Any

from sophos.avatars import AvatarService
from sophos.platform import Capability
from sophos.tools.base import Tool

logger = logging.getLogger(__name__)


class ViewAvatarTool(Tool):
    """查看用户或群聊当前头像、VLM 描述及近 30 天换头像记录。"""

    @property
    def category(self) -> str:
        return "input"

    @property
    def group(self) -> str:
        return "vision"

    @property
    def required_capabilities(self) -> frozenset[str]:
        return frozenset({Capability.AVATAR.value})

    @property
    def name(self) -> str:
        return "view_avatar"

    @property
    def description(self) -> str:
        return (
            "查看用户或群聊的当前头像（返回 file_id、画面描述和近 30 天更换记录）；"
            "返回的 file_id 可直接用于生图改图或保存参考素材"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "user_id": {
                    "type": "integer",
                    "description": "内部用户 ID（查看该用户头像；传 Bot 自己的 user_id 可看自己头像）",
                },
                "conversation_id": {
                    "type": "integer",
                    "description": "内部会话 ID（查看群聊头像；与 user_id 都省略时默认查看当前会话头像）",
                },
                "refresh": {
                    "type": "boolean",
                    "description": "是否向平台实时拉取最新头像（默认 false；对方刚换头像时可传 true）",
                },
            },
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        avatar_service: AvatarService | None = context.get("avatar_service")
        if avatar_service is None:
            file_store = context.get("file_store")
            pool = context.get("pool")
            if file_store is None or pool is None:
                return {"error": "头像服务未初始化"}
            avatar_service = AvatarService(pool, file_store)

        user_id = params.get("user_id")
        conv_id = params.get("conversation_id")
        refresh = bool(params.get("refresh", False))

        if user_id is not None:
            subject_type = "user"
            subject_id = int(user_id)
        else:
            subject_type = "conversation"
            raw_conv = conv_id if conv_id is not None else context.get("conversation_id")
            if raw_conv is None:
                return {"error": "缺少 user_id 或 conversation_id"}
            subject_id = int(raw_conv)

        record = await avatar_service.ensure_avatar(subject_type, subject_id, force_refresh=refresh)
        if record is None:
            return {"error": f"未能获取 {subject_type}#{subject_id} 的头像（可能未设置或平台不支持）"}

        description = record.description
        warning: str | None = None
        if not description:
            vision_provider = context.get("vision_provider")
            if vision_provider is not None and record.file_id is not None:
                try:
                    description = await avatar_service.describe_avatar(
                        record,
                        vision_provider=vision_provider,
                        conversation_id=context.get("conversation_id"),
                    )
                except Exception as exc:
                    logger.warning("Avatar VLM describe failed for %s:%d: %s", subject_type, subject_id, exc)
                    warning = f"头像视觉解读失败：{exc}"
            else:
                warning = "未配置视觉模型，仅返回 file_id"

        history = await avatar_service.get_history(subject_type, subject_id, days=30, limit=6)
        recent_changes = [
            {
                "first_seen_at": item.first_seen_at.isoformat(),
                "description": item.description or "（未解读）",
            }
            for item in history
            if not item.is_current
        ]

        result: dict[str, Any] = {
            "subject_type": record.subject_type,
            "subject_id": record.subject_id,
            "file_id": record.file_id,
            "description": description,
            "first_seen_at": record.first_seen_at.isoformat(),
            "last_checked_at": record.last_checked_at.isoformat(),
            "recent_changes": recent_changes,
        }
        if warning:
            result["warning"] = warning
        return result


AVATAR_TOOLS: list[Tool] = [
    ViewAvatarTool(),
]
