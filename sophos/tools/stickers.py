"""表情包发送、检索与管理工具。"""

from __future__ import annotations

from typing import Any

from sophos.file_store import FileStoreError
from sophos.platform import Capability, SendMessageRequest
from sophos.stickers import StickerStore
from sophos.tools.base import Tool


def _require_sticker_store(context: dict[str, Any]) -> StickerStore | None:
    store: StickerStore | None = context.get("sticker_store")
    if store is not None:
        return store
    pool = context.get("pool")
    file_store = context.get("file_store")
    if pool is not None and file_store is not None:
        return StickerStore(pool, file_store)
    return None


class SendStickerTool(Tool):
    """按 sticker_id 发送一张表情包到当前对话。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "stickers"

    @property
    def required_capabilities(self) -> frozenset[str]:
        return frozenset({Capability.MESSAGE_SEND.value, Capability.MESSAGE_IMAGE.value})

    @property
    def name(self) -> str:
        return "send_sticker"

    @property
    def description(self) -> str:
        return (
            "发送一张表情包到当前对话（独立成条，可单独回复或与 send_message 同轮配合）。"
            "sticker_id 来自上下文 [常用表情包] 的 #s12 或 search_stickers 返回结果"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "sticker_id": {
                    "type": "integer",
                    "description": "要发送的表情包 ID（如 #s12 传 12）",
                },
                "reply_to_message_id": {
                    "type": "integer",
                    "description": "可选：要引用回复的内部消息 ID",
                },
            },
            "required": ["sticker_id"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        sticker_store = _require_sticker_store(context)
        if sticker_store is None:
            return {"error": "表情包存储未初始化"}

        sticker_id = int(params["sticker_id"])
        conversation_id = int(context["conversation_id"])
        sticker = await sticker_store.get(sticker_id)
        if sticker is None or sticker.status != "active" or sticker.file_id is None:
            return {"error": f"表情包 #s{sticker_id} 不存在或不可用"}
        if sticker.scope_type == "conversation" and sticker.scope_id != conversation_id:
            return {"error": f"表情包 #s{sticker_id} 仅限其他会话使用"}

        reply_to = params.get("reply_to_message_id")
        desc = sticker.usage or sticker.description or "表情包"
        if sticker.image_text and sticker.image_text not in desc:
            desc = f"{desc}「{sticker.image_text}」"

        try:
            sent = await context["message_service"].send_message(
                SendMessageRequest(
                    conversation_id=conversation_id,
                    reply_to_message_id=int(reply_to) if reply_to is not None else None,
                    attachment_ids=(sticker.file_id,),
                    metadata={
                        "is_sticker": True,
                        "sticker_id": sticker.id,
                        "images": [
                            {
                                "file_id": sticker.file_id,
                                "sticker_id": sticker.id,
                                "hash": sticker.phash,
                                "description": desc,
                                "status": "completed",
                            }
                        ],
                    },
                )
            )
        except Exception as exc:
            return {"error": f"发送表情包失败: {exc}"}

        await sticker_store.record_sent(sticker.id)
        return {
            "status": "sent",
            "message_id": sent.message_id,
            "sticker_id": sticker.id,
            "file_id": sticker.file_id,
            "usage": sticker.usage,
        }


class SearchStickersTool(Tool):
    """按语义或关键词检索当前会话可用的表情包候选。"""

    @property
    def category(self) -> str:
        return "input"

    @property
    def group(self) -> str:
        return "stickers"

    @property
    def name(self) -> str:
        return "search_stickers"

    @property
    def description(self) -> str:
        return (
            "按情绪、场景、台词或画面关键词搜索表情包"
            "（只查不发，返回候选 sticker_id、用途与图上文字供挑选后 send_sticker）"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "想表达的情绪、场景、台词或画面关键词；留空则返回最常用的表情包",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回数量上限（默认 8，最多 20）",
                },
            },
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        sticker_store = _require_sticker_store(context)
        if sticker_store is None:
            return {"error": "表情包存储未初始化"}

        query = str(params.get("query") or "")
        limit = max(1, min(int(params.get("limit") or 8), 20))
        conversation_id = context.get("conversation_id")
        embedding_provider = context.get("embedding_provider")
        if embedding_provider is None and context.get("provider_mgr") is not None:
            embedding_provider = context["provider_mgr"].get_embedding_provider()

        items = await sticker_store.search_stickers(
            query=query,
            conversation_id=int(conversation_id) if isinstance(conversation_id, int) else None,
            limit=limit,
            embedding_provider=embedding_provider,
        )
        results = [
            {
                "sticker_id": item["sticker_id"],
                "file_id": item["file_id"],
                "usage": item["usage"],
                "image_text": item["image_text"],
                "description": item["description"],
                "aliases": item["aliases"],
                "animated": item["animated"],
                "scope_type": item["scope_type"],
            }
            for item in items
        ]
        return {"stickers": results, "count": len(results)}


class SaveStickerTool(Tool):
    """将指定 file_id 的图片主动收藏到表情包库。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "stickers"

    @property
    def name(self) -> str:
        return "save_sticker"

    @property
    def description(self) -> str:
        return "将指定 file_id 的图片（聊天图、生图产物等）收藏进表情包库并自动去重；可设置全局或仅当前会话可用"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "file_id": {
                    "type": "integer",
                    "description": "要收藏的图片 file_id（来自上下文 #f123 或绘图历史）",
                },
                "usage": {
                    "type": "string",
                    "description": "简短用途/情绪标签（如：无语翻白眼、开心贴贴、加油打气）",
                },
                "image_text": {
                    "type": "string",
                    "description": "图上文字内容（可选）",
                },
                "aliases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "近义检索词列表（可选）",
                },
                "scope": {
                    "type": "string",
                    "enum": ["conversation", "global"],
                    "description": "可见范围：conversation（仅当前会话，默认，适合群内梗）或 global（全局通用）",
                },
            },
            "required": ["file_id", "usage"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        sticker_store = _require_sticker_store(context)
        if sticker_store is None:
            return {"error": "表情包存储未初始化"}

        scope = str(params.get("scope") or "conversation")
        conv_id = context.get("conversation_id")
        if scope == "conversation" and isinstance(conv_id, int):
            scope_type, scope_id = "conversation", conv_id
        else:
            scope_type, scope_id = "global", 0

        embedding_provider = context.get("embedding_provider")
        if embedding_provider is None and context.get("provider_mgr") is not None:
            embedding_provider = context["provider_mgr"].get_embedding_provider()

        try:
            record = await sticker_store.save_sticker(
                file_id=int(params["file_id"]),
                usage=str(params["usage"]),
                image_text=str(params.get("image_text") or ""),
                aliases=[str(a) for a in (params.get("aliases") or [])],
                scope_type=scope_type,
                scope_id=scope_id,
                source="model",
                embedding_provider=embedding_provider,
            )
        except (ValueError, FileStoreError) as exc:
            return {"error": str(exc)}

        return {"status": "saved", "sticker": record.to_dict()}


class UpdateStickerTool(Tool):
    """更新表情包的用途、文字、别名或作用域。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "stickers"

    @property
    def name(self) -> str:
        return "update_sticker"

    @property
    def description(self) -> str:
        return "更新已有表情包的用途说明、图上文字、别名或作用域（global / conversation）"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "sticker_id": {"type": "integer", "description": "表情包 ID"},
                "usage": {"type": "string", "description": "新的用途/情绪标签（可选）"},
                "image_text": {"type": "string", "description": "新的图上文字（可选）"},
                "aliases": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "新的近义检索词列表（可选）",
                },
                "scope": {
                    "type": "string",
                    "enum": ["conversation", "global"],
                    "description": "新的可见范围（可选）",
                },
            },
            "required": ["sticker_id"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        sticker_store = _require_sticker_store(context)
        if sticker_store is None:
            return {"error": "表情包存储未初始化"}

        scope_type = params.get("scope")
        scope_id: int | None = None
        if scope_type == "conversation":
            conv_id = context.get("conversation_id")
            scope_id = int(conv_id) if isinstance(conv_id, int) else 0
        elif scope_type == "global":
            scope_id = 0

        embedding_provider = context.get("embedding_provider")
        if embedding_provider is None and context.get("provider_mgr") is not None:
            embedding_provider = context["provider_mgr"].get_embedding_provider()

        try:
            updated = await sticker_store.update_sticker(
                int(params["sticker_id"]),
                usage=params.get("usage"),
                image_text=params.get("image_text"),
                aliases=params.get("aliases"),
                scope_type=scope_type,
                scope_id=scope_id,
                embedding_provider=embedding_provider,
            )
        except ValueError as exc:
            return {"error": str(exc)}

        if updated is None:
            return {"error": f"未找到表情包 #s{params['sticker_id']}"}
        return {"status": "updated", "sticker": updated.to_dict()}


class DeleteStickerTool(Tool):
    """软删除或屏蔽表情包（7 天内可在 WebUI 撤销，屏蔽后永不再自动收录）。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "stickers"

    @property
    def name(self) -> str:
        return "delete_sticker"

    @property
    def description(self) -> str:
        return "删除指定表情包（软删除，7 天内可在 WebUI 恢复）；若 block=true 则永久屏蔽不再自动收录"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "sticker_id": {"type": "integer", "description": "要删除的表情包 ID"},
                "reason": {"type": "string", "description": "删除原因（可选）"},
                "block": {
                    "type": "boolean",
                    "description": "是否永久屏蔽（默认 false；不合适的图传 true 防止再次自动收集）",
                },
            },
            "required": ["sticker_id"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        sticker_store = _require_sticker_store(context)
        if sticker_store is None:
            return {"error": "表情包存储未初始化"}

        block = bool(params.get("block", False))
        deleted = await sticker_store.delete_sticker(int(params["sticker_id"]), block=block)
        if deleted is None:
            return {"error": f"未找到表情包 #s{params['sticker_id']}"}
        return {
            "status": deleted.status,
            "sticker_id": deleted.id,
            "reason": str(params.get("reason") or ""),
        }


STICKER_TOOLS: list[Tool] = [
    SendStickerTool(),
    SearchStickersTool(),
    SaveStickerTool(),
    UpdateStickerTool(),
    DeleteStickerTool(),
]
