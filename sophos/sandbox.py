"""Sandbox runner HTTP client and async single-slot ExecutorService with Master preemption."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import mimetypes
import time
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import aiohttp
import asyncpg

from sophos import observability, permission, prompts, runtime_config
from sophos.agent.runs import get_run_tracker
from sophos.config import settings
from sophos.file_store import FileStore, FileStoreError, InvalidImageError
from sophos.wakeup import MAX_WAKEUP_DEPTH, WakeupEvent, WakeupService

if TYPE_CHECKING:
    from sophos.llm.provider_manager import ProviderManager

logger = logging.getLogger(__name__)

_IMAGE_MIMES = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp", "image/bmp", "image/tiff", "image/avif"}
)


class SandboxError(RuntimeError):
    """Error returned by sandbox-runner or Executor scheduling."""


@dataclass(frozen=True, slots=True)
class SandboxQuota:
    cpu: float
    memory_mb: int
    disk_mb: int
    max_rounds: int
    exec_timeout: int
    cooldown_seconds: int


def quota_for_user(*, is_master: bool) -> SandboxQuota:
    if is_master:
        return SandboxQuota(
            cpu=float(runtime_config.get("sandbox_master_cpu", 1.5)),
            memory_mb=int(runtime_config.get("sandbox_master_memory_mb", 1536)),
            disk_mb=int(runtime_config.get("sandbox_master_disk_mb", 2048)),
            max_rounds=int(runtime_config.get("sandbox_master_max_rounds", 25)),
            exec_timeout=int(runtime_config.get("sandbox_master_exec_timeout", 300)),
            cooldown_seconds=0,
        )
    return SandboxQuota(
        cpu=float(runtime_config.get("sandbox_user_cpu", 1.0)),
        memory_mb=int(runtime_config.get("sandbox_user_memory_mb", 512)),
        disk_mb=int(runtime_config.get("sandbox_user_disk_mb", 512)),
        max_rounds=int(runtime_config.get("sandbox_user_max_rounds", 12)),
        exec_timeout=int(runtime_config.get("sandbox_user_exec_timeout", 60)),
        cooldown_seconds=int(runtime_config.get("sandbox_user_cooldown_seconds", 60)),
    )


class SandboxClient:
    """Async HTTP client talking to the isolated sandbox-runner service."""

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
    ) -> None:
        self._base_url = (base_url if base_url is not None else settings.sandbox_runner_url).rstrip("/")
        self._token = token if token is not None else settings.sandbox_runner_token
        self._session: aiohttp.ClientSession | None = None

    def is_configured(self) -> bool:
        return bool(self._base_url)

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    async def _json_request(
        self,
        method: str,
        path: str,
        *,
        payload: dict[str, Any] | None = None,
        timeout: float = 30.0,
    ) -> dict[str, Any]:
        if not self._base_url:
            raise SandboxError("沙箱服务未配置 (SANDBOX_RUNNER_URL)")
        url = f"{self._base_url}{path}"
        try:
            async with self._get_session().request(
                method,
                url,
                json=payload,
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as resp:
                text = await resp.text()
                try:
                    data = json.loads(text) if text else {}
                except json.JSONDecodeError:
                    data = {"error": text}
                if resp.status >= 400:
                    raise SandboxError(str(data.get("error") or f"sandbox-runner HTTP {resp.status}"))
                return data
        except SandboxError:
            raise
        except Exception as exc:
            raise SandboxError(f"无法连接沙箱服务: {exc}") from exc

    async def health(self) -> dict[str, Any]:
        if not self._base_url:
            return {"status": "unconfigured"}
        try:
            return await self._json_request("GET", "/health", timeout=5.0)
        except Exception as exc:
            return {"status": "offline", "error": str(exc)}

    async def list_workspaces(self) -> list[dict[str, Any]]:
        data = await self._json_request("GET", "/workspaces", timeout=10.0)
        return list(data.get("items") or [])

    async def fs_list(self, conv_id: int, path: str = "") -> dict[str, Any]:
        return await self._json_request("POST", f"/workspaces/{conv_id}/fs/list", payload={"path": path})

    async def fs_read(
        self,
        conv_id: int,
        path: str,
        *,
        start_line: int | None = None,
        end_line: int | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {"path": path}
        if start_line is not None:
            payload["start_line"] = start_line
        if end_line is not None:
            payload["end_line"] = end_line
        return await self._json_request("POST", f"/workspaces/{conv_id}/fs/read", payload=payload)

    async def fs_write(self, conv_id: int, path: str, content: str, *, max_disk_bytes: int) -> dict[str, Any]:
        return await self._json_request(
            "POST",
            f"/workspaces/{conv_id}/fs/write",
            payload={"path": path, "content": content, "max_disk_bytes": max_disk_bytes},
        )

    async def fs_edit(
        self,
        conv_id: int,
        path: str,
        old_text: str,
        new_text: str,
        *,
        max_disk_bytes: int,
    ) -> dict[str, Any]:
        return await self._json_request(
            "POST",
            f"/workspaces/{conv_id}/fs/edit",
            payload={
                "path": path,
                "old_text": old_text,
                "new_text": new_text,
                "max_disk_bytes": max_disk_bytes,
            },
        )

    async def import_file(self, conv_id: int, *, blob_rel_path: str, dest_name: str) -> dict[str, Any]:
        return await self._json_request(
            "POST",
            f"/workspaces/{conv_id}/import",
            payload={"blob_rel_path": blob_rel_path, "dest_name": dest_name},
        )

    async def export_file(self, conv_id: int, path: str, *, max_bytes: int) -> tuple[bytes, str]:
        if not self._base_url:
            raise SandboxError("沙箱服务未配置")
        url = f"{self._base_url}/workspaces/{conv_id}/export"
        async with self._get_session().post(
            url,
            json={"path": path, "max_bytes": max_bytes},
            headers=self._headers(),
            timeout=aiohttp.ClientTimeout(total=60.0),
        ) as resp:
            if resp.status >= 400:
                text = await resp.text()
                try:
                    err = json.loads(text).get("error", text)
                except Exception:
                    err = text
                raise SandboxError(str(err))
            data = await resp.read()
            filename = resp.headers.get("X-Export-Filename") or path.rsplit("/", 1)[-1]
            return data, filename

    async def exec_command(
        self,
        conv_id: int,
        command: str,
        *,
        timeout: int,
        cpu: float,
        memory_mb: int,
        disk_mb: int,
        network_mode: str,
    ) -> dict[str, Any]:
        return await self._json_request(
            "POST",
            f"/workspaces/{conv_id}/exec",
            payload={
                "command": command,
                "timeout": timeout,
                "cpu": cpu,
                "memory_mb": memory_mb,
                "disk_mb": disk_mb,
                "network_mode": network_mode,
            },
            timeout=timeout + 30.0,
        )

    async def stop_workspace(self, conv_id: int) -> dict[str, Any]:
        return await self._json_request("POST", f"/workspaces/{conv_id}/stop", timeout=20.0)

    async def reset_workspace(self, conv_id: int) -> dict[str, Any]:
        return await self._json_request("POST", f"/workspaces/{conv_id}/reset", timeout=30.0)


_EXECUTOR_TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "list_dir",
            "description": "列出工作区目录中的文件与子目录",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 /workspace 的目录路径（留空列出根目录）"},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "read_file",
            "description": "读取工作区文本文件内容（带行号）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 /workspace 的文件路径"},
                    "start_line": {"type": "integer", "description": "起始行号（从 1 开始，可选）"},
                    "end_line": {"type": "integer", "description": "结束行号（可选）"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "write_file",
            "description": "在工作区创建或覆盖写入文本文件（写多行脚本优先使用此工具）",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 /workspace 的文件路径"},
                    "content": {"type": "string", "description": "完整文件内容"},
                },
                "required": ["path", "content"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "edit_file",
            "description": "精确替换工作区文件中的指定片段",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 /workspace 的文件路径"},
                    "old_text": {"type": "string", "description": "要替换的原文本（精确匹配）"},
                    "new_text": {"type": "string", "description": "替换后的新文本"},
                },
                "required": ["path", "old_text", "new_text"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "shell_exec",
            "description": (
                "在隔离 Linux 容器 /workspace 中执行 bash 命令"
                "（预装 python3/uv/Pillow/numpy/matplotlib/pandas/openpyxl/ffmpeg/node/中文字体）"
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {"type": "string", "description": "要执行的 bash 命令"},
                    "timeout": {"type": "integer", "description": "超时秒数（可选）"},
                },
                "required": ["command"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "export_file",
            "description": "将工作区产物导出到 Sophos 文件库并获得 file_id，供 Actor 发送图片/文件或继续生图",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "相对 /workspace 的产物文件路径"},
                    "kind": {
                        "type": "string",
                        "enum": ["auto", "image", "file"],
                        "description": "导出类型：auto（默认自动识别图片或通用文件）/ image / file",
                    },
                    "summary": {"type": "string", "description": "一句话说明该产物的用途/内容"},
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "sandbox_reset",
            "description": "清空当前工作区并重置容器（仅当环境损坏或任务明确要求清空时调用）",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish_task",
            "description": "任务完成或确认无法完成时调用，向 Actor 回传简明结构化结果摘要（Brief）",
            "parameters": {
                "type": "object",
                "properties": {
                    "brief": {
                        "type": "string",
                        "description": "简洁准确的结果摘要：获取的信息、完成的操作、关键文件路径与 file_id",
                    },
                    "status": {
                        "type": "string",
                        "enum": ["completed", "failed"],
                        "description": "最终状态（默认 completed）",
                    },
                },
                "required": ["brief"],
            },
        },
    },
]


async def fail_interrupted_sandbox_tasks(pool: asyncpg.Pool) -> int:
    """Mark any queued/running sandbox tasks left over from a previous process as interrupted."""
    rows = await pool.fetch(
        """
        UPDATE sandbox_tasks
        SET status = 'interrupted',
            error = COALESCE(error, '服务重启中断'),
            completed_at = now()
        WHERE status IN ('queued', 'running')
        RETURNING id
        """
    )
    return len(rows)


class ExecutorService:
    """Global single-slot async sandbox Executor with Master preemption & Wakeup callbacks."""

    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        file_store: FileStore,
        provider_mgr: ProviderManager,
        sandbox_client: SandboxClient,
        wakeup_service: WakeupService,
    ) -> None:
        self._pool = pool
        self._file_store = file_store
        self._provider_mgr = provider_mgr
        self._client = sandbox_client
        self._wakeup = wakeup_service

        self._queue: list[tuple[bool, str]] = []  # (is_master, task_id)
        self._queue_event = asyncio.Event()
        self._scheduler_task: asyncio.Task[None] | None = None
        self._active_task_id: str | None = None
        self._active_is_master: bool = False
        self._active_conv_id: int | None = None
        self._active_runner: asyncio.Task[None] | None = None
        self._preempted_ids: set[str] = set()
        self._cancelled_ids: set[str] = set()
        self._user_last_dispatch: dict[int, float] = {}

    @property
    def client(self) -> SandboxClient:
        return self._client

    def is_available(self) -> bool:
        return self._client.is_configured()

    def start(self) -> None:
        if self._scheduler_task is None or self._scheduler_task.done():
            self._scheduler_task = asyncio.create_task(self._scheduler_loop())

    async def close(self) -> None:
        if self._scheduler_task is not None:
            self._scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._scheduler_task
            self._scheduler_task = None
        if self._active_runner is not None and not self._active_runner.done():
            self._active_runner.cancel()
        await self._client.close()

    def status_snapshot(self) -> dict[str, Any]:
        return {
            "active_task_id": self._active_task_id,
            "active_conversation_id": self._active_conv_id,
            "active_is_master": self._active_is_master,
            "queued_task_ids": [tid for _, tid in self._queue],
            "queue_length": len(self._queue),
        }

    async def _ensure_workspace_row(self, conversation_id: int) -> dict[str, Any]:
        row = await self._pool.fetchrow(
            """
            INSERT INTO sandbox_workspaces (conversation_id)
            VALUES ($1)
            ON CONFLICT (conversation_id) DO UPDATE SET last_used_at = now()
            RETURNING *
            """,
            conversation_id,
        )
        return dict(row)

    async def dispatch_task(
        self,
        *,
        conversation_id: int,
        requested_by_user_id: int | None,
        goal: str,
        instructions: str = "",
        input_file_ids: list[int] | tuple[int, ...] = (),
        reply_to_message_id: int | None = None,
        wakeup_depth: int = 0,
    ) -> dict[str, Any]:
        if not self._client.is_configured():
            raise SandboxError("沙箱服务未启用")
        if wakeup_depth >= MAX_WAKEUP_DEPTH:
            raise SandboxError("已达到自动唤醒派单深度上限，请由用户确认后再发起新任务")

        clean_goal = goal.strip()
        if not clean_goal:
            raise SandboxError("任务目标 goal 不能为空")

        is_master = bool(requested_by_user_id is not None and permission.is_master(requested_by_user_id))
        quota = quota_for_user(is_master=is_master)

        if not is_master:
            if requested_by_user_id is not None and quota.cooldown_seconds > 0:
                last = self._user_last_dispatch.get(requested_by_user_id, 0.0)
                rem = quota.cooldown_seconds - (time.monotonic() - last)
                if rem > 0:
                    raise SandboxError(f"沙箱冷却中，请 {int(rem) + 1} 秒后再试")
            max_q = int(runtime_config.get("sandbox_max_queue_size", 3))
            if len(self._queue) >= max_q:
                raise SandboxError(f"沙箱任务队列已满（当前排队 {len(self._queue)} 个），请稍后再试")

        await self._ensure_workspace_row(conversation_id)
        task_id = f"sb_{uuid.uuid4().hex[:10]}"
        clean_inputs = [int(fid) for fid in input_file_ids]

        await self._pool.execute(
            """
            INSERT INTO sandbox_tasks (
                task_id, conversation_id, requested_by_user_id, reply_to_message_id,
                is_master, status, goal, instructions, input_file_ids, wakeup_depth
            )
            VALUES ($1, $2, $3, $4, $5, 'queued', $6, $7, $8, $9)
            """,
            task_id,
            conversation_id,
            requested_by_user_id,
            reply_to_message_id,
            is_master,
            clean_goal,
            instructions.strip(),
            clean_inputs,
            wakeup_depth,
        )

        if not is_master and requested_by_user_id is not None:
            self._user_last_dispatch[requested_by_user_id] = time.monotonic()

        # Priority insertion: Master tasks jump ahead of non-Master tasks and preempt active non-Master task!
        if is_master:
            insert_idx = 0
            while insert_idx < len(self._queue) and self._queue[insert_idx][0]:
                insert_idx += 1
            self._queue.insert(insert_idx, (True, task_id))
            if (
                self._active_task_id is not None
                and not self._active_is_master
                and self._active_runner is not None
                and not self._active_runner.done()
            ):
                logger.info(
                    "Master task %s preempting non-master task %s (conv=%s)",
                    task_id,
                    self._active_task_id,
                    self._active_conv_id,
                )
                self._preempted_ids.add(self._active_task_id)
                self._active_runner.cancel()
        else:
            self._queue.append((False, task_id))

        self.start()
        self._queue_event.set()
        pos = next((i + 1 for i, (_, tid) in enumerate(self._queue) if tid == task_id), 1)
        immediate = self._active_task_id is None and pos == 1
        get_run_tracker().stage(
            "executor",
            conversation_id,
            {"status": "dispatched", "task_id": task_id, "activity": "已派发" if immediate else f"排队 #{pos}"},
        )
        return {
            "task_id": task_id,
            "status": "running" if immediate else "queued",
            "queue_position": 0 if immediate else pos,
            "is_master": is_master,
        }

    async def cancel_task(self, task_id: str, *, conversation_id: int | None = None) -> dict[str, Any]:
        if conversation_id is not None:
            owner_row = await self._pool.fetchrow(
                "SELECT conversation_id FROM sandbox_tasks WHERE task_id = $1",
                task_id,
            )
            if owner_row is None or int(owner_row["conversation_id"]) != int(conversation_id):
                return {"error": f"未找到任务 {task_id}"}

        # Remove from pending queue if queued
        for idx, (_, tid) in enumerate(self._queue):
            if tid == task_id:
                self._queue.pop(idx)
                await self._pool.execute(
                    """
                    UPDATE sandbox_tasks
                    SET status = 'cancelled', error = '已取消', completed_at = now()
                    WHERE task_id = $1 AND status = 'queued'
                    """,
                    task_id,
                )
                return {"task_id": task_id, "status": "cancelled"}

        if self._active_task_id == task_id and self._active_runner is not None and not self._active_runner.done():
            self._cancelled_ids.add(task_id)
            self._active_runner.cancel()
            return {"task_id": task_id, "status": "cancelling"}

        row = await self._pool.fetchrow("SELECT status FROM sandbox_tasks WHERE task_id = $1", task_id)
        if row is None:
            return {"error": f"未找到任务 {task_id}"}
        return {"task_id": task_id, "status": row["status"], "message": "任务已结束"}

    async def _scheduler_loop(self) -> None:
        while True:
            while not self._queue:
                self._queue_event.clear()
                await self._queue_event.wait()

            is_master, task_id = self._queue.pop(0)
            row = await self._pool.fetchrow("SELECT * FROM sandbox_tasks WHERE task_id = $1", task_id)
            if row is None or row["status"] != "queued":
                continue

            conv_id = int(row["conversation_id"])
            self._active_task_id = task_id
            self._active_is_master = is_master
            self._active_conv_id = conv_id
            self._active_runner = asyncio.create_task(self._execute_task(dict(row)))
            try:
                await self._active_runner
            except asyncio.CancelledError:
                was_preempted = task_id in self._preempted_ids
                was_cancelled = task_id in self._cancelled_ids
                self._preempted_ids.discard(task_id)
                self._cancelled_ids.discard(task_id)
                with contextlib.suppress(Exception):
                    await self._client.stop_workspace(conv_id)
                final_status = "preempted" if was_preempted else "cancelled" if was_cancelled else "interrupted"
                err_msg = (
                    "被管理员高优任务抢占中断"
                    if was_preempted
                    else "任务已被手动取消"
                    if was_cancelled
                    else "任务被中断"
                )
                await self._pool.execute(
                    """
                    UPDATE sandbox_tasks
                    SET status = $2, error = $3, completed_at = now()
                    WHERE task_id = $1
                    """,
                    task_id,
                    final_status,
                    err_msg,
                )
                if was_preempted:
                    get_run_tracker().stage(
                        "executor",
                        conv_id,
                        {"status": "wakeup", "task_id": task_id, "activity": "已抢占 · 唤醒通知"},
                    )
                    await self._wakeup.enqueue(
                        WakeupEvent(
                            source="task_done",
                            conversation_id=conv_id,
                            trigger_user_id=row.get("requested_by_user_id"),
                            priority="high",
                            entry_node="actor",
                            wakeup_depth=int(row.get("wakeup_depth") or 0),
                            payload={
                                "task_id": task_id,
                                "status": "preempted",
                                "goal": row["goal"],
                                "error": err_msg,
                                "reply_to_message_id": row.get("reply_to_message_id"),
                            },
                        )
                    )
                else:
                    get_run_tracker().stage(
                        "executor",
                        conv_id,
                        {"status": final_status, "task_id": task_id, "activity": err_msg},
                    )
            except Exception:
                logger.exception("Unhandled error in sandbox task %s", task_id)
            finally:
                self._active_task_id = None
                self._active_is_master = False
                self._active_conv_id = None
                self._active_runner = None

    async def _execute_task(self, task: dict[str, Any]) -> None:
        task_id = str(task["task_id"])
        conv_id = int(task["conversation_id"])
        is_master = bool(task["is_master"])
        quota = quota_for_user(is_master=is_master)
        started = time.monotonic()

        await self._pool.execute(
            "UPDATE sandbox_tasks SET status = 'running', started_at = now() WHERE task_id = $1",
            task_id,
        )
        get_run_tracker().stage(
            "executor",
            conv_id,
            {"status": "running", "task_id": task_id, "activity": "执行中"},
        )
        ws_row = await self._ensure_workspace_row(conv_id)
        network_mode = str(ws_row.get("network_mode") or "egress")

        # 1. Materialize & import input_file_ids into /workspace/inputs/
        imported_notes: list[str] = []
        for raw_fid in task.get("input_file_ids") or []:
            fid = int(raw_fid)
            try:
                stored, _ = await self._file_store.materialize(fid)
                ext = mimetypes.guess_extension(stored.mime_type) or ""
                if ext == ".jpe":
                    ext = ".jpg"
                dest_name = f"f{fid}{ext}"
                sha_hex = stored.sha256_hex
                blob_rel = f"{sha_hex[:2]}/{sha_hex[2:4]}/{sha_hex}"
                imp = await self._client.import_file(conv_id, blob_rel_path=blob_rel, dest_name=dest_name)
                imported_notes.append(f"- #f{fid} ({stored.mime_type}) -> {imp['container_path']}")
            except Exception as exc:
                imported_notes.append(f"- #f{fid} 导入失败: {exc}")

        nickname = settings.bot_nickname or "Sophos"
        system_prompt = prompts.render("persona.executor", {"nickname": nickname}).text
        user_lines = [
            f"任务 ID：{task_id}",
            f"任务目标：{task['goal']}",
        ]
        if task.get("instructions"):
            user_lines.append(f"补充要求：{task['instructions']}")
        if imported_notes:
            user_lines.append("已导入的输入文件：\n" + "\n".join(imported_notes))
        user_lines.append(
            f"环境约束：网络={network_mode}，单次命令超时上限 {quota.exec_timeout}s，"
            f"工作区配额 {quota.disk_mb} MiB，最多执行 {quota.max_rounds} 轮工具调用。"
        )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": "\n\n".join(user_lines)},
        ]

        artifacts: list[dict[str, Any]] = []
        changes_set: set[str] = set()
        exec_log: list[dict[str, Any]] = []
        final_brief = ""
        final_status = "completed"
        final_error: str | None = None
        rounds_used = 0
        max_disk_bytes = quota.disk_mb * 1024 * 1024

        try:
            provider = self._provider_mgr.get_executor_provider()
            max_tokens = int(runtime_config.get("executor_max_tokens", 16384))
            finished = False
            for round_idx in range(1, quota.max_rounds + 1):
                rounds_used = round_idx
                msg: dict[str, Any] = {}
                tool_calls: list[Any] = []
                finish_reason = ""
                truncated_or_empty = False
                for attempt in range(2):
                    with observability.scope(conversation_id=conv_id):
                        response = await observability.chat(
                            provider,
                            messages,
                            slot="executor",
                            tools=_EXECUTOR_TOOL_SCHEMAS,
                            max_tokens=max_tokens,
                        )
                    msg = response["message"]
                    tool_calls = msg.get("tool_calls") or []
                    finish_reason = str(response.get("finish_reason") or "")
                    content = str(msg.get("content") or "").strip()
                    truncated_or_empty = not tool_calls and (finish_reason == "length" or not content)
                    if not truncated_or_empty:
                        break
                    if attempt == 0:
                        logger.warning(
                            "Executor task %s round %d returned %s without tool_calls; retrying once",
                            task_id,
                            round_idx,
                            finish_reason or "empty",
                        )

                if truncated_or_empty:
                    final_status = "failed"
                    if finish_reason == "length":
                        final_error = f"Executor 输出达到 max_tokens 上限 ({max_tokens}) 被截断，未完成任务"
                    else:
                        final_error = "Executor 返回空响应且未调用工具，未完成任务"
                    final_brief = final_error
                    finished = True
                    break

                messages.append(msg)

                if not tool_calls:
                    final_brief = str(msg.get("content") or "").strip()
                    finished = True
                    break

                for tc in tool_calls:
                    fn = tc.get("function") or {}
                    tname = str(fn.get("name") or "")
                    raw_args = fn.get("arguments")
                    parse_error = False
                    try:
                        params = json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        if not isinstance(params, dict):
                            parse_error = True
                            params = {}
                    except json.JSONDecodeError:
                        parse_error = True
                        params = {}

                    t_start = time.monotonic()
                    get_run_tracker().stage(
                        "executor",
                        conv_id,
                        {"status": "running", "task_id": task_id, "activity": f"第 {round_idx} 轮 · {tname}"},
                    )
                    if parse_error:
                        result: dict[str, Any] = {
                            "error": (
                                f"工具参数 JSON 不完整（finish_reason={finish_reason or 'unknown'}，"
                                f"可能因输出达到 max_tokens={max_tokens} 被截断），请精简或分段写入"
                            )
                        }
                    else:
                        try:
                            result = await self._run_executor_tool(
                                tname,
                                params,
                                conv_id=conv_id,
                                quota=quota,
                                network_mode=network_mode,
                                max_disk_bytes=max_disk_bytes,
                                artifacts=artifacts,
                                changes_set=changes_set,
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            result = {"error": str(exc)}

                    dur_ms = int((time.monotonic() - t_start) * 1000)
                    exec_log.append(
                        {
                            "round": round_idx,
                            "tool": tname,
                            "summary": _summarize_tool_call(tname, params),
                            "ok": "error" not in result,
                            "duration_ms": dur_ms,
                            "exit_code": result.get("exit_code"),
                        }
                    )

                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": tc.get("id", ""),
                            "name": tname,
                            "content": json.dumps(result, ensure_ascii=False, default=str),
                        }
                    )

                    if tname == "finish_task" and "error" not in result:
                        final_brief = str(params.get("brief") or "").strip()
                        final_status = "failed" if params.get("status") == "failed" else "completed"
                        finished = True
                        break

                if finished:
                    break

            if not finished:
                final_status = "failed"
                final_error = f"达到最大执行轮次上限 ({quota.max_rounds})"
                final_brief = final_brief or final_error

        except asyncio.CancelledError:
            raise
        except Exception as exc:
            final_status = "failed"
            final_error = str(exc) or type(exc).__name__
            final_brief = f"执行异常：{final_error}"
            logger.exception("Executor task %s failed", task_id)

        duration_s = round(time.monotonic() - started, 2)
        workspace_changes = sorted(changes_set)[:50]

        await self._pool.execute(
            """
            UPDATE sandbox_tasks
            SET status = $2,
                brief = $3,
                artifacts = $4::jsonb,
                workspace_changes = $5,
                exec_log = $6::jsonb,
                error = $7,
                rounds_used = $8,
                completed_at = now()
            WHERE task_id = $1
            """,
            task_id,
            final_status,
            final_brief,
            json.dumps(artifacts, ensure_ascii=False),
            workspace_changes,
            json.dumps(exec_log[-40:], ensure_ascii=False),
            final_error,
            rounds_used,
        )

        # Wake up Actor asynchronously with concise brief!
        get_run_tracker().stage(
            "executor",
            conv_id,
            {
                "status": "wakeup",
                "task_id": task_id,
                "activity": "已完成 · 唤醒回复" if final_status == "completed" else "失败 · 唤醒回复",
            },
        )
        await self._wakeup.enqueue(
            WakeupEvent(
                source="task_done",
                conversation_id=conv_id,
                trigger_user_id=task.get("requested_by_user_id"),
                priority="high",
                entry_node="actor",
                wakeup_depth=int(task.get("wakeup_depth") or 0),
                payload={
                    "task_id": task_id,
                    "status": final_status,
                    "goal": task["goal"],
                    "brief": final_brief,
                    "artifacts": artifacts,
                    "workspace_changes": workspace_changes,
                    "error": final_error,
                    "duration_seconds": duration_s,
                    "reply_to_message_id": task.get("reply_to_message_id"),
                },
            )
        )

    async def _run_executor_tool(
        self,
        name: str,
        params: dict[str, Any],
        *,
        conv_id: int,
        quota: SandboxQuota,
        network_mode: str,
        max_disk_bytes: int,
        artifacts: list[dict[str, Any]],
        changes_set: set[str],
    ) -> dict[str, Any]:
        if name == "list_dir":
            res = await self._client.fs_list(conv_id, str(params.get("path") or ""))
            await self._update_ws_size(conv_id, res.get("workspace_bytes"))
            return res

        if name == "read_file":
            return await self._client.fs_read(
                conv_id,
                str(params["path"]),
                start_line=params.get("start_line"),
                end_line=params.get("end_line"),
            )

        if name == "write_file":
            res = await self._client.fs_write(
                conv_id,
                str(params["path"]),
                str(params["content"]),
                max_disk_bytes=max_disk_bytes,
            )
            changes_set.add(str(res.get("path") or params["path"]))
            await self._update_ws_size(conv_id, res.get("workspace_bytes"))
            return res

        if name == "edit_file":
            res = await self._client.fs_edit(
                conv_id,
                str(params["path"]),
                str(params["old_text"]),
                str(params["new_text"]),
                max_disk_bytes=max_disk_bytes,
            )
            changes_set.add(str(res.get("path") or params["path"]))
            return res

        if name == "shell_exec":
            req_timeout = int(params.get("timeout") or quota.exec_timeout)
            eff_timeout = max(5, min(req_timeout, quota.exec_timeout))
            res = await self._client.exec_command(
                conv_id,
                str(params["command"]),
                timeout=eff_timeout,
                cpu=quota.cpu,
                memory_mb=quota.memory_mb,
                disk_mb=quota.disk_mb,
                network_mode=network_mode,
            )
            for p in res.get("changed_files") or []:
                changes_set.add(str(p))
            await self._pool.execute(
                """
                UPDATE sandbox_workspaces
                SET container_id = COALESCE($2, container_id),
                    status = CASE WHEN $3 OR $4 THEN 'stopped' ELSE 'running' END,
                    size_bytes = COALESCE($5, size_bytes),
                    last_used_at = now()
                WHERE conversation_id = $1
                """,
                conv_id,
                res.get("container_id"),
                bool(res.get("timed_out")),
                bool(res.get("quota_exceeded")),
                res.get("workspace_bytes"),
            )
            return res

        if name == "export_file":
            rel_path = str(params["path"])
            req_kind = str(params.get("kind") or "auto")
            summary = str(params.get("summary") or "").strip()
            raw_bytes, filename = await self._client.export_file(
                conv_id,
                rel_path,
                max_bytes=settings.file_max_bytes,
            )
            stored = None
            if req_kind == "image":
                stored = await self._file_store.put_bytes(raw_bytes, kind="image", filename=filename)
            elif req_kind == "file":
                stored = await self._file_store.put_bytes(raw_bytes, kind="file", filename=filename)
            else:
                guessed, _ = mimetypes.guess_type(filename)
                if guessed in _IMAGE_MIMES:
                    try:
                        stored = await self._file_store.put_bytes(raw_bytes, kind="image", filename=filename)
                    except (InvalidImageError, FileStoreError):
                        stored = await self._file_store.put_bytes(raw_bytes, kind="file", filename=filename)
                else:
                    stored = await self._file_store.put_bytes(raw_bytes, kind="file", filename=filename)

            art = {
                "file_id": stored.id,
                "path": rel_path,
                "filename": filename,
                "kind": stored.kind,
                "mime_type": stored.mime_type,
                "size_bytes": stored.size_bytes,
                "summary": summary,
            }
            artifacts.append(art)
            return {"status": "exported", **art}

        if name == "sandbox_reset":
            res = await self._client.reset_workspace(conv_id)
            await self._pool.execute(
                """
                UPDATE sandbox_workspaces
                SET container_id = NULL, status = 'stopped', size_bytes = 0, last_used_at = now()
                WHERE conversation_id = $1
                """,
                conv_id,
            )
            return res

        if name == "finish_task":
            return {"status": "accepted"}

        return {"error": f"未知工具: {name}"}

    async def _update_ws_size(self, conv_id: int, size_bytes: int | None) -> None:
        if size_bytes is None:
            return
        await self._pool.execute(
            "UPDATE sandbox_workspaces SET size_bytes = $2, last_used_at = now() WHERE conversation_id = $1",
            conv_id,
            int(size_bytes),
        )


def _summarize_tool_call(name: str, params: dict[str, Any]) -> str:
    if name == "shell_exec":
        return str(params.get("command") or "")[:120]
    if name in {"read_file", "write_file", "edit_file", "export_file", "list_dir"}:
        return str(params.get("path") or "/")[:120]
    if name == "finish_task":
        return str(params.get("brief") or "")[:120]
    return ""
