"""持久参考素材库工具（人设图、画风参考、常用角色与局部改图蒙版）。"""

from __future__ import annotations

import re
from typing import Any

from sophos.file_store import FileStore, FileStoreError
from sophos.tools.base import Tool

ASSET_KINDS = ("persona", "subject", "style", "mask", "other")
_ASSET_KIND_SET = frozenset(ASSET_KINDS)
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def normalize_asset_slug(value: str) -> str:
    slug = value.strip().lower()
    if not _SLUG_RE.fullmatch(slug):
        raise ValueError("slug 必须是 1~64 位小写字母、数字、下划线或连字符，且以字母或数字开头")
    return slug


def serialize_image_asset(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "slug": row["slug"],
        "kind": row["kind"],
        "title": row["title"],
        "description": row["description"],
        "file_id": int(row["file_id"]),
        "scope_type": row["scope_type"],
        "scope_id": int(row["scope_id"]),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
    }


class ListImageAssetsTool(Tool):
    """列出持久参考素材（全局 + 当前会话）。"""

    @property
    def category(self) -> str:
        return "input"

    @property
    def group(self) -> str:
        return "image_generation"

    @property
    def name(self) -> str:
        return "list_image_assets"

    @property
    def description(self) -> str:
        return "列出长期保存的参考图片素材（人设图、画风参考、常用主体、蒙版等）及其 file_id，供生图或改图引用"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "kind": {
                    "type": "string",
                    "enum": list(ASSET_KINDS),
                    "description": "按素材类别筛选（可选）",
                },
            },
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        pool = context["pool"]
        conversation_id = context.get("conversation_id")
        kind = params.get("kind")
        if kind is not None and kind not in _ASSET_KIND_SET:
            return {"error": f"kind 必须是 {', '.join(ASSET_KINDS)} 之一"}

        conditions = ["(scope_type = 'global' OR (scope_type = 'conversation' AND scope_id = $1))"]
        args: list[Any] = [int(conversation_id) if isinstance(conversation_id, int) else -1]
        if kind:
            args.append(kind)
            conditions.append(f"kind = ${len(args)}")

        rows = await pool.fetch(
            f"""
            SELECT *
            FROM image_assets
            WHERE {' AND '.join(conditions)}
            ORDER BY scope_type DESC, kind ASC, slug ASC
            """,
            *args,
        )
        items = [serialize_image_asset(row) for row in rows]
        return {"assets": items, "count": len(items)}


class SaveImageAssetTool(Tool):
    """将指定 file_id 永久钉住为参考素材。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "image_generation"

    @property
    def name(self) -> str:
        return "save_image_asset"

    @property
    def description(self) -> str:
        return (
            "将指定 file_id 的图片永久保存为参考素材（如自设人设图、画风参考、常用角色或蒙版），"
            "受保护不会被缓存淘汰；同 slug 则更新"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "file_id": {
                    "type": "integer",
                    "description": "要保存的图片 file_id（来自上下文 #f123、check_image_queue 或 view_image）",
                },
                "slug": {
                    "type": "string",
                    "description": "唯一标识名（小写字母/数字/_/-，如 self_main、style_watercolor）",
                },
                "kind": {
                    "type": "string",
                    "enum": list(ASSET_KINDS),
                    "description": "素材类别：persona（人设）/ subject（主体角色）/ style（画风）/ mask（蒙版）/ other",
                },
                "title": {
                    "type": "string",
                    "description": "简短名称（可选）",
                },
                "description": {
                    "type": "string",
                    "description": "用途或画面说明（可选）",
                },
                "scope": {
                    "type": "string",
                    "enum": ["global", "conversation"],
                    "description": "可见范围：global（全部会话共享，默认）或 conversation（仅当前会话）",
                },
            },
            "required": ["file_id", "slug", "kind"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        pool = context["pool"]
        file_store: FileStore | None = context.get("file_store")
        if file_store is None:
            return {"error": "文件存储未初始化"}

        try:
            slug = normalize_asset_slug(str(params["slug"]))
        except ValueError as exc:
            return {"error": str(exc)}

        kind = str(params["kind"])
        if kind not in _ASSET_KIND_SET:
            return {"error": f"kind 必须是 {', '.join(ASSET_KINDS)} 之一"}

        scope_type = str(params.get("scope") or "global")
        if scope_type not in {"global", "conversation"}:
            return {"error": "scope 必须是 global 或 conversation"}
        scope_id = 0
        if scope_type == "conversation":
            conv_id = context.get("conversation_id")
            if not isinstance(conv_id, int):
                return {"error": "当前会话 ID 缺失，无法保存会话级素材"}
            scope_id = conv_id

        file_id = int(params["file_id"])
        try:
            stored, _ = await file_store.materialize(file_id)
        except FileStoreError as exc:
            return {"error": str(exc)}
        if stored.kind != "image":
            return {"error": f"文件 #{file_id} 不是图片（kind={stored.kind}）"}

        title = str(params.get("title") or "").strip()
        description = str(params.get("description") or "").strip()
        row = await pool.fetchrow(
            """
            INSERT INTO image_assets (slug, kind, title, description, file_id, scope_type, scope_id)
            VALUES ($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (slug) DO UPDATE SET
                kind = EXCLUDED.kind,
                title = CASE WHEN EXCLUDED.title <> '' THEN EXCLUDED.title ELSE image_assets.title END,
                description = CASE
                    WHEN EXCLUDED.description <> '' THEN EXCLUDED.description
                    ELSE image_assets.description
                END,
                file_id = EXCLUDED.file_id,
                scope_type = EXCLUDED.scope_type,
                scope_id = EXCLUDED.scope_id,
                updated_at = now()
            RETURNING *
            """,
            slug,
            kind,
            title,
            description,
            stored.id,
            scope_type,
            scope_id,
        )
        return {"status": "ok", "asset": serialize_image_asset(row)}


class DeleteImageAssetTool(Tool):
    """删除持久参考素材条目。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "image_generation"

    @property
    def name(self) -> str:
        return "delete_image_asset"

    @property
    def description(self) -> str:
        return "按 slug 删除持久参考素材条目"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "slug": {
                    "type": "string",
                    "description": "要删除的素材 slug",
                },
            },
            "required": ["slug"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        pool = context["pool"]
        slug = str(params["slug"]).strip().lower()
        result = await pool.execute("DELETE FROM image_assets WHERE slug = $1", slug)
        if result == "DELETE 0":
            return {"error": f"未找到 slug 为 '{slug}' 的素材"}
        return {"status": "ok", "deleted_slug": slug}


IMAGE_ASSET_TOOLS: list[Tool] = [
    ListImageAssetsTool(),
    SaveImageAssetTool(),
    DeleteImageAssetTool(),
]
