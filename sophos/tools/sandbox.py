"""Actor 侧沙箱异步任务派发与查询工具。"""

from __future__ import annotations

import json
from typing import Any

from sophos import permission
from sophos.sandbox import ExecutorService, SandboxError
from sophos.tools.base import Tool
from sophos.wakeup import MAX_WAKEUP_DEPTH

SANDBOX_TOOL_NAMES = frozenset({"dispatch_task", "check_tasks", "cancel_task"})


async def _check_sandbox_permission(context: dict[str, Any]) -> dict[str, Any] | None:
    uid = context.get("sandbox_user_id", context.get("user_id"))
    if uid is None:
        return {"error": "当前触发来源没有 sandbox.exec 权限"}
    allowed = await permission.has_permission(
        context["pool"],
        int(uid),
        "conversation",
        int(context["conversation_id"]),
        "sandbox.exec",
    )
    if not allowed:
        return {"error": "当前触发用户没有 sandbox.exec 权限，无法执行沙箱操作"}
    return None


class DispatchTaskTool(Tool):
    """将需要写脚本、跑命令、处理数据/音视频/文档的任务异步派发给后台 Executor 节点。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "sandbox"

    @property
    def name(self) -> str:
        return "dispatch_task"

    @property
    def description(self) -> str:
        return (
            "将需要写脚本、跑命令、数据处理、格式转换或生成图表/文件的任务异步派发给后台沙箱 Executor 执行。"
            "调用后立刻返回 task_id，无需等待；执行完毕后系统会自动唤醒你并带回精炼结果摘要与产物 file_id"
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "清晰描述要达成的目标与期望产出（如需要导出文件/图表请写明）",
                },
                "instructions": {
                    "type": "string",
                    "description": "补充要求、细节约束或参考上下文（可选）",
                },
                "input_file_ids": {
                    "type": "array",
                    "items": {"type": "integer"},
                    "description": "需要导入到沙箱 /workspace/inputs/ 的已有 file_id 列表（可选）",
                },
                "reply_to_message_id": {
                    "type": "integer",
                    "description": "原请求消息的内部 ID，供完成后防串楼引用（可选）",
                },
            },
            "required": ["goal"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        if err := await _check_sandbox_permission(context):
            return err
        wakeup_depth = int(context.get("wakeup_depth") or 0)
        if wakeup_depth >= MAX_WAKEUP_DEPTH:
            return {"error": "已达到自动唤醒链递归深度上限，当前轮次不可继续派发新的沙箱任务"}
        executor: ExecutorService | None = context.get("executor_service")
        if executor is None or not executor.is_available():
            return {"error": "沙箱执行服务未启用"}

        try:
            res = await executor.dispatch_task(
                conversation_id=int(context["conversation_id"]),
                requested_by_user_id=context.get("sandbox_user_id", context.get("user_id")),
                goal=str(params["goal"]),
                instructions=str(params.get("instructions") or ""),
                input_file_ids=[int(x) for x in (params.get("input_file_ids") or [])],
                reply_to_message_id=(
                    int(params["reply_to_message_id"]) if params.get("reply_to_message_id") is not None else None
                ),
                wakeup_depth=wakeup_depth,
            )
        except SandboxError as exc:
            return {"error": str(exc)}
        return res


class CheckTasksTool(Tool):
    """查看当前会话进行中或历史异步沙箱任务的状态、摘要与产物 file_id。"""

    @property
    def category(self) -> str:
        return "input"

    @property
    def group(self) -> str:
        return "sandbox"

    @property
    def name(self) -> str:
        return "check_tasks"

    @property
    def description(self) -> str:
        return "查询当前会话进行中或历史的后台沙箱任务状态、结果摘要及导出的 file_id"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task_id": {
                    "type": "string",
                    "description": "可选：查询指定 task_id 详情",
                },
                "limit": {
                    "type": "integer",
                    "description": "返回数量上限（默认 10，最多 30）",
                },
            },
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        if err := await _check_sandbox_permission(context):
            return err
        pool = context["pool"]
        conv_id = int(context["conversation_id"])
        task_id = params.get("task_id")
        if task_id:
            row = await pool.fetchrow(
                "SELECT * FROM sandbox_tasks WHERE task_id = $1 AND conversation_id = $2",
                str(task_id),
                conv_id,
            )
            if row is None:
                return {"error": f"未找到任务 {task_id}"}
            return {"task": _serialize_task(row)}

        limit = max(1, min(int(params.get("limit") or 10), 30))
        rows = await pool.fetch(
            """
            SELECT * FROM sandbox_tasks
            WHERE conversation_id = $1
            ORDER BY created_at DESC, id DESC
            LIMIT $2
            """,
            conv_id,
            limit,
        )
        return {"tasks": [_serialize_task(r) for r in rows], "count": len(rows)}


class CancelTaskTool(Tool):
    """取消一个排队中或正在运行的后台沙箱任务。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "sandbox"

    @property
    def name(self) -> str:
        return "cancel_task"

    @property
    def description(self) -> str:
        return "取消当前会话中排队或运行中的后台沙箱任务"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "task_id": {"type": "string", "description": "要取消的 task_id"},
            },
            "required": ["task_id"],
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> dict[str, Any]:
        if err := await _check_sandbox_permission(context):
            return err
        executor: ExecutorService | None = context.get("executor_service")
        if executor is None:
            return {"error": "沙箱执行服务未启用"}
        return await executor.cancel_task(
            str(params["task_id"]),
            conversation_id=int(context["conversation_id"]),
        )


def _serialize_task(row: Any) -> dict[str, Any]:
    artifacts = row["artifacts"]
    if isinstance(artifacts, str):
        artifacts = json.loads(artifacts)
    return {
        "task_id": row["task_id"],
        "status": row["status"],
        "goal": row["goal"],
        "brief": row["brief"],
        "artifacts": artifacts or [],
        "workspace_changes": list(row["workspace_changes"] or ()),
        "error": row["error"],
        "rounds_used": int(row["rounds_used"] or 0),
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "completed_at": row["completed_at"].isoformat() if row["completed_at"] else None,
    }


SANDBOX_TOOLS: list[Tool] = [
    DispatchTaskTool(),
    CheckTasksTool(),
    CancelTaskTool(),
]
