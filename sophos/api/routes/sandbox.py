"""可控沙箱与异步执行器管理 API。"""

from __future__ import annotations

import contextlib
import json
from typing import Any

import asyncpg
from aiohttp import web

from sophos import runtime_config
from sophos.sandbox import ExecutorService, SandboxError

routes = web.RouteTableDef()

_QUOTA_SPECS: dict[str, tuple[type[int] | type[float], int | float, int | float]] = {
    "sandbox_user_cpu": (float, 0.25, 4.0),
    "sandbox_user_memory_mb": (int, 128, 4096),
    "sandbox_user_disk_mb": (int, 64, 10240),
    "sandbox_user_cooldown_seconds": (int, 0, 3600),
    "sandbox_user_max_rounds": (int, 1, 50),
    "sandbox_user_exec_timeout": (int, 5, 600),
    "sandbox_master_cpu": (float, 0.25, 8.0),
    "sandbox_master_memory_mb": (int, 128, 8192),
    "sandbox_master_disk_mb": (int, 64, 20480),
    "sandbox_master_max_rounds": (int, 1, 100),
    "sandbox_master_exec_timeout": (int, 5, 600),
    "sandbox_max_queue_size": (int, 1, 20),
}


def _require_executor(request: web.Request) -> ExecutorService:
    svc: ExecutorService | None = request.app.get("executor_service")
    if svc is None:
        raise web.HTTPServiceUnavailable(reason="executor service not initialized")
    return svc


def _quota_settings() -> dict[str, Any]:
    return {key: runtime_config.get(key) for key in _QUOTA_SPECS}


@routes.get("/api/sandbox/overview")
async def get_sandbox_overview(request: web.Request) -> web.Response:
    executor: ExecutorService | None = request.app.get("executor_service")
    provider_mgr = request.app.get("provider_mgr")
    info = provider_mgr.current_info() if provider_mgr else {}
    runner = await executor.client.health() if executor is not None else {"status": "unconfigured"}
    scheduler = executor.status_snapshot() if executor is not None else {
        "active_task_id": None,
        "active_conversation_id": None,
        "active_is_master": False,
        "queued_task_ids": [],
        "queue_length": 0,
    }
    return web.json_response(
        {
            "runner": runner,
            "scheduler": scheduler,
            "executor_slot": {
                "alias": info.get("executor_alias", ""),
                "model": info.get("executor_model", ""),
                "api_type": info.get("executor_api_type", ""),
            },
            "default_slot": {
                "alias": info.get("alias", ""),
                "model": info.get("model", ""),
                "api_type": info.get("api_type", ""),
            },
            "settings": _quota_settings(),
        }
    )


@routes.put("/api/sandbox/settings")
async def update_sandbox_settings(request: web.Request) -> web.Response:
    payload = await request.json()
    if not isinstance(payload, dict):
        raise web.HTTPBadRequest(reason="payload must be an object")
    parsed: dict[str, int | float] = {}
    for key, raw in payload.items():
        spec = _QUOTA_SPECS.get(key)
        if spec is None:
            continue
        typ, lo, hi = spec
        try:
            val = typ(raw)
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(reason=f"{key} 必须是数字") from None
        if not (lo <= val <= hi):
            raise web.HTTPBadRequest(reason=f"{key} 超出允许范围 [{lo}, {hi}]")
        parsed[key] = val
    for key, val in parsed.items():
        await runtime_config.set_value(key, val)
    return web.json_response({"settings": _quota_settings()})


@routes.get("/api/sandbox/workspaces")
async def list_sandbox_workspaces(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    executor: ExecutorService | None = request.app.get("executor_service")
    rows = await pool.fetch(
        """
        SELECT w.*,
               COALESCE(NULLIF(c.display_name, ''), c.kind || ' · ' || c.external_conversation_id) AS conversation_name,
               c.kind AS conversation_kind
        FROM sandbox_workspaces w
        JOIN conversations c ON c.id = w.conversation_id
        ORDER BY w.last_used_at DESC, w.id DESC
        """
    )
    live_map: dict[int, dict[str, Any]] = {}
    if executor is not None and executor.is_available():
        try:
            for item in await executor.client.list_workspaces():
                live_map[int(item["conversation_id"])] = item
        except Exception:
            pass

    items = []
    for row in rows:
        cid = int(row["conversation_id"])
        live = live_map.get(cid)
        items.append(
            {
                "id": int(row["id"]),
                "conversation_id": cid,
                "conversation_name": row["conversation_name"],
                "conversation_kind": row["conversation_kind"],
                "status": live["status"] if live else row["status"],
                "container_id": live.get("container_id") if live else row["container_id"],
                "network_mode": row["network_mode"],
                "pinned": bool(row["pinned"]),
                "size_bytes": int(live["size_bytes"]) if live else int(row["size_bytes"] or 0),
                "last_used_at": row["last_used_at"].isoformat() if row["last_used_at"] else None,
                "created_at": row["created_at"].isoformat() if row["created_at"] else None,
            }
        )
    return web.json_response({"items": items})


@routes.patch("/api/sandbox/workspaces/{conv_id}")
async def update_sandbox_workspace(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    executor: ExecutorService | None = request.app.get("executor_service")
    try:
        conv_id = int(request.match_info["conv_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid conversation_id") from None

    payload = await request.json()
    current = await pool.fetchrow("SELECT * FROM sandbox_workspaces WHERE conversation_id = $1", conv_id)
    if current is None:
        raise web.HTTPNotFound(reason="workspace not found")

    network_mode = str(payload.get("network_mode") or current["network_mode"])
    if network_mode not in {"egress", "none"}:
        raise web.HTTPBadRequest(reason="network_mode 必须是 egress 或 none")
    pinned = bool(payload["pinned"]) if "pinned" in payload else bool(current["pinned"])

    if network_mode != current["network_mode"] and executor is not None and executor.is_available():
        with contextlib.suppress(Exception):
            await executor.client.stop_workspace(conv_id)

    row = await pool.fetchrow(
        """
        UPDATE sandbox_workspaces
        SET network_mode = $2,
            pinned = $3,
            status = CASE WHEN $4 THEN 'stopped' ELSE status END
        WHERE conversation_id = $1
        RETURNING *
        """,
        conv_id,
        network_mode,
        pinned,
        network_mode != current["network_mode"],
    )
    return web.json_response(
        {
            "workspace": {
                "conversation_id": int(row["conversation_id"]),
                "network_mode": row["network_mode"],
                "pinned": bool(row["pinned"]),
                "status": row["status"],
            }
        }
    )


@routes.post("/api/sandbox/workspaces/{conv_id}/stop")
async def stop_sandbox_workspace(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    executor = _require_executor(request)
    try:
        conv_id = int(request.match_info["conv_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid conversation_id") from None
    try:
        await executor.client.stop_workspace(conv_id)
    except SandboxError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None
    await pool.execute(
        "UPDATE sandbox_workspaces SET status = 'stopped' WHERE conversation_id = $1",
        conv_id,
    )
    return web.json_response({"status": "stopped"})


@routes.post("/api/sandbox/workspaces/{conv_id}/reset")
async def reset_sandbox_workspace(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    executor = _require_executor(request)
    try:
        conv_id = int(request.match_info["conv_id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid conversation_id") from None
    try:
        await executor.client.reset_workspace(conv_id)
    except SandboxError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None
    await pool.execute(
        """
        UPDATE sandbox_workspaces
        SET container_id = NULL, status = 'stopped', size_bytes = 0, last_used_at = now()
        WHERE conversation_id = $1
        """,
        conv_id,
    )
    return web.json_response({"status": "reset"})


@routes.get("/api/sandbox/tasks")
async def list_sandbox_tasks(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    status = request.query.get("status", "").strip()
    try:
        limit = max(1, min(int(request.query.get("limit", "40")), 100))
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid limit") from None

    conditions: list[str] = []
    args: list[Any] = []
    if status:
        args.append(status)
        conditions.append(f"t.status = ${len(args)}")
    if conv := request.query.get("conversation_id"):
        try:
            args.append(int(conv))
            conditions.append(f"t.conversation_id = ${len(args)}")
        except ValueError:
            raise web.HTTPBadRequest(reason="invalid conversation_id") from None

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    args.append(limit)
    rows = await pool.fetch(
        f"""
        SELECT t.*,
               COALESCE(NULLIF(c.display_name, ''), c.kind || ' · ' || c.external_conversation_id) AS conversation_name,
               COALESCE(u.display_name, '') AS requester_name
        FROM sandbox_tasks t
        LEFT JOIN conversations c ON c.id = t.conversation_id
        LEFT JOIN users u ON u.id = t.requested_by_user_id
        {where}
        ORDER BY t.created_at DESC, t.id DESC
        LIMIT ${len(args)}
        """,
        *args,
    )
    items = []
    for r in rows:
        artifacts = r["artifacts"]
        if isinstance(artifacts, str):
            artifacts = json.loads(artifacts)
        exec_log = r["exec_log"]
        if isinstance(exec_log, str):
            exec_log = json.loads(exec_log)
        items.append(
            {
                "id": int(r["id"]),
                "task_id": r["task_id"],
                "conversation_id": int(r["conversation_id"]),
                "conversation_name": r["conversation_name"] or f"#{r['conversation_id']}",
                "requested_by_user_id": r["requested_by_user_id"],
                "requester_name": r["requester_name"],
                "is_master": bool(r["is_master"]),
                "status": r["status"],
                "goal": r["goal"],
                "instructions": r["instructions"],
                "input_file_ids": list(r["input_file_ids"] or ()),
                "brief": r["brief"],
                "artifacts": artifacts or [],
                "workspace_changes": list(r["workspace_changes"] or ()),
                "exec_log": exec_log or [],
                "error": r["error"],
                "rounds_used": int(r["rounds_used"] or 0),
                "started_at": r["started_at"].isoformat() if r["started_at"] else None,
                "completed_at": r["completed_at"].isoformat() if r["completed_at"] else None,
                "created_at": r["created_at"].isoformat() if r["created_at"] else None,
            }
        )
    return web.json_response({"items": items})


@routes.post("/api/sandbox/tasks/{task_id}/cancel")
async def cancel_sandbox_task(request: web.Request) -> web.Response:
    executor = _require_executor(request)
    task_id = request.match_info["task_id"]
    result = await executor.cancel_task(task_id)
    if "error" in result:
        raise web.HTTPNotFound(reason=result["error"])
    return web.json_response(result)
