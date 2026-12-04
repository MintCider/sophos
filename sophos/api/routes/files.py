"""本地文件读取、存储概览与绘图历史 API。"""

from __future__ import annotations

import json
from typing import Any

import asyncpg
from aiohttp import web

from sophos import runtime_config
from sophos.cleanup import run_file_cleanup
from sophos.file_store import FileExpiredError, FileMissingError, FileStore

routes = web.RouteTableDef()


def _require_file_store(request: web.Request) -> FileStore:
    store: FileStore | None = request.app.get("file_store")
    if store is None:
        raise web.HTTPServiceUnavailable(reason="file store not initialized")
    return store


@routes.get("/api/files/{id}")
async def get_file(request: web.Request) -> web.Response:
    store = _require_file_store(request)
    try:
        file_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid file id") from None

    try:
        stored, data = await store.materialize(file_id)
    except FileMissingError:
        raise web.HTTPNotFound(reason="file not found") from None
    except FileExpiredError as exc:
        raise web.HTTPGone(reason=str(exc)) from None

    headers = {
        "X-Content-Type-Options": "nosniff",
        "Content-Security-Policy": "sandbox",
        "Cache-Control": "private, max-age=31536000, immutable",
    }
    if stored.kind != "image":
        headers["Content-Disposition"] = "attachment"
    return web.Response(body=data, content_type=stored.mime_type, headers=headers)


@routes.get("/api/storage/stats")
async def get_storage_stats(request: web.Request) -> web.Response:
    store = _require_file_store(request)
    stats = await store.storage_stats()
    stats["cache"]["max_bytes"] = int(runtime_config.get("cleanup_files_cache_max_bytes"))
    return web.json_response(stats)


@routes.post("/api/storage/cleanup")
async def trigger_storage_cleanup(request: web.Request) -> web.Response:
    store = _require_file_store(request)
    result = await run_file_cleanup(store, include_disk_sweep=True)
    stats = await store.storage_stats()
    stats["cache"]["max_bytes"] = int(runtime_config.get("cleanup_files_cache_max_bytes"))
    return web.json_response({"result": result, "stats": stats})


def _serialize_generation(row: Any) -> dict[str, Any]:
    params = row["params"]
    if isinstance(params, str):
        params = json.loads(params)
    return {
        "id": int(row["id"]),
        "task_id": row["task_id"],
        "conversation_id": row["conversation_id"],
        "message_id": row["message_id"],
        "callback_message_id": row["callback_message_id"],
        "file_id": row["file_id"],
        "status": row["status"],
        "provider_alias": row["provider_alias"],
        "model_name": row["model_name"],
        "api_type": row["api_type"],
        "prompt": row["prompt"],
        "callback_text": row["callback_text"],
        "params": params or {},
        "reference_file_ids": list(row["reference_file_ids"] or ()),
        "mask_file_id": row["mask_file_id"],
        "error": row["error"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "completed_at": row["completed_at"].isoformat() if row["completed_at"] else None,
    }


@routes.get("/api/image-generations")
async def list_image_generations(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    try:
        limit = max(1, min(int(request.query.get("limit", "50")), 200))
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid limit") from None

    conditions: list[str] = []
    args: list[Any] = []

    if conv := request.query.get("conversation_id"):
        try:
            args.append(int(conv))
        except ValueError:
            raise web.HTTPBadRequest(reason="invalid conversation_id") from None
        conditions.append(f"conversation_id = ${len(args)}")

    if status := request.query.get("status"):
        if status not in {"pending", "completed", "failed"}:
            raise web.HTTPBadRequest(reason="invalid status")
        args.append(status)
        conditions.append(f"status = ${len(args)}")

    if q := (request.query.get("q") or "").strip():
        args.append(f"%{q}%")
        conditions.append(f"prompt ILIKE ${len(args)}")

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    args.append(limit)
    rows = await pool.fetch(
        f"""
        SELECT *
        FROM image_generations
        {where}
        ORDER BY created_at DESC, id DESC
        LIMIT ${len(args)}
        """,
        *args,
    )
    return web.json_response({"items": [_serialize_generation(row) for row in rows]})
