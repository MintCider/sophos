"""视觉相关工具。"""

from typing import Any

from sophos.message_store import MessageStore
from sophos.tools.base import Tool


class CorrectImageDescriptionTool(Tool):
    """纠正图片描述（懒加载）。

    将修正信息写入 image_cache，下次该图片再出现时强制 VLM 重新识别。
    """

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "vision"

    @property
    def name(self) -> str:
        return "correct_image_description"

    @property
    def description(self) -> str:
        return "纠正图片描述。从聊天记录中的 [图片#f123: ...] 获取 file_id，提供正确描述后，下次该图片出现时会重新识别"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "file_id": {
                    "type": "integer",
                    "description": "文件 ID（从上下文中 [图片#f123: ...] 获取数字部分，如 123）",
                },
                "image_hash": {
                    "type": "string",
                    "description": "旧消息的感知哈希（仅历史消息无 #f{id} 时作为回退）",
                },
                "correct_description": {
                    "type": "string",
                    "description": "用户指出的正确描述或修正提示",
                },
            },
            "required": ["correct_description"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        store: MessageStore = context["store"]
        correction = params["correct_description"]
        image_hash = params.get("image_hash")

        if params.get("file_id") is not None:
            file_id = int(params["file_id"])
            phash = await store.pool.fetchval("SELECT phash FROM files WHERE id = $1", file_id)
            if not phash:
                return {"error": f"未找到 file_id={file_id} 对应的图片记录"}
            image_hash = str(phash)

        if not image_hash:
            return {"error": "必须提供 file_id 或 image_hash"}

        result = await store.pool.execute(
            """
            UPDATE image_cache
            SET correction_hint = $2, pending_correction = true
            WHERE hash = $1
            """,
            image_hash,
            correction,
        )
        if result == "UPDATE 0":
            return {"error": f"未找到哈希为 {image_hash} 的图片缓存"}
        return {"status": "ok", "message": "已记录纠正，下次该图片出现时将重新识别"}


VISION_TOOLS: list[Tool] = [
    CorrectImageDescriptionTool(),
]
