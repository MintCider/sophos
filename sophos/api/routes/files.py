"""本地文件读取、存储概览与绘图历史 API。"""

from __future__ import annotations

import json
from typing import Any

import asyncpg
from aiohttp import web

from sophos import runtime_config
from sophos.cleanup import run_file_cleanup
from sophos.file_store import (
    PINNED_REF_TABLES,
    FileExpiredError,
    FileMissingError,
    FileStore,
    FileStoreError,
    InvalidImageError,
)
from sophos.tools.image_assets import ASSET_KINDS, normalize_asset_slug, serialize_image_asset

routes = web.RouteTableDef()


def _require_file_store(request: web.Request) -> FileStore:
    store: FileStore | None = request.app.get("file_store")
    if store is None:
        raise web.HTTPServiceUnavailable(reason="file store not initialized")
    return store


def _serialize_file(row: Any) -> dict[str, Any]:
    return {
        "id": int(row["id"]),
        "sha256": bytes(row["sha256"]).hex(),
        "md5": bytes(row["md5"]).hex(),
        "size_bytes": int(row["size_bytes"]),
        "kind": row["kind"],
        "mime_type": row["mime_type"],
        "width": row["width"],
        "height": row["height"],
        "frame_count": row["frame_count"],
        "has_alpha": row["has_alpha"],
        "stored": bool(row["stored"]),
        "pinned": bool(row.get("pinned", False)),
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "last_used_at": row["last_used_at"].isoformat() if row["last_used_at"] else None,
    }


@routes.get("/api/files")
async def list_files(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    try:
        limit = max(1, min(int(request.query.get("limit", "60")), 200))
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid limit") from None

    conditions: list[str] = []
    args: list[Any] = []
    if kind := request.query.get("kind"):
        if kind not in {"image", "file"}:
            raise web.HTTPBadRequest(reason="invalid kind")
        args.append(kind)
        conditions.append(f"f.kind = ${len(args)}")
    if request.query.get("stored_only", "true").lower() in {"1", "true", "yes"}:
        conditions.append("f.stored = true")

    pinned_expr = (
        " OR ".join(f"EXISTS (SELECT 1 FROM {table} ref WHERE ref.{col} = f.id)" for table, col in PINNED_REF_TABLES)
        if PINNED_REF_TABLES
        else "FALSE"
    )
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    args.append(limit)
    rows = await pool.fetch(
        f"""
        SELECT f.*,
               ({pinned_expr}) AS pinned
        FROM files f
        {where}
        ORDER BY f.last_used_at DESC, f.id DESC
        LIMIT ${len(args)}
        """,
        *args,
    )
    return web.json_response({"items": [_serialize_file(row) for row in rows]})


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


@routes.get("/api/image-assets")
async def list_image_assets(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    conditions: list[str] = []
    args: list[Any] = []
    if kind := request.query.get("kind"):
        if kind not in ASSET_KINDS:
            raise web.HTTPBadRequest(reason="invalid kind")
        args.append(kind)
        conditions.append(f"kind = ${len(args)}")
    if scope_type := request.query.get("scope_type"):
        if scope_type not in {"global", "conversation"}:
            raise web.HTTPBadRequest(reason="invalid scope_type")
        args.append(scope_type)
        conditions.append(f"scope_type = ${len(args)}")
    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    rows = await pool.fetch(
        f"SELECT * FROM image_assets {where} ORDER BY scope_type DESC, kind ASC, slug ASC",
        *args,
    )
    return web.json_response({"items": [serialize_image_asset(row) for row in rows]})


@routes.post("/api/image-assets")
async def create_image_asset(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    store = _require_file_store(request)

    raw_bytes: bytes | None = None
    fields: dict[str, Any] = {}
    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            name = part.name or ""
            if name == "file":
                raw_bytes = await part.read(decode=False)
            elif name:
                fields[name] = (await part.text()).strip()
    else:
        fields = await request.json()

    try:
        slug = normalize_asset_slug(str(fields.get("slug") or ""))
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None

    kind = str(fields.get("kind") or "other")
    if kind not in ASSET_KINDS:
        raise web.HTTPBadRequest(reason="invalid kind")
    scope_type = str(fields.get("scope_type") or "global")
    if scope_type not in {"global", "conversation"}:
        raise web.HTTPBadRequest(reason="invalid scope_type")
    try:
        scope_id = int(fields.get("scope_id") or 0) if scope_type == "conversation" else 0
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid scope_id") from None

    try:
        if raw_bytes is not None:
            stored = await store.put_bytes(raw_bytes, kind="image")
        elif fields.get("file_id") is not None:
            stored, _ = await store.materialize(int(fields["file_id"]))
            if stored.kind != "image":
                raise web.HTTPBadRequest(reason="file_id must refer to an image")
        else:
            raise web.HTTPBadRequest(reason="file or file_id is required")
    except (InvalidImageError, ValueError) as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None
    except FileStoreError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None

    title = str(fields.get("title") or "").strip()
    description = str(fields.get("description") or "").strip()
    row = await pool.fetchrow(
        """
        INSERT INTO image_assets (slug, kind, title, description, file_id, scope_type, scope_id)
        VALUES ($1, $2, $3, $4, $5, $6, $7)
        ON CONFLICT (slug) DO UPDATE SET
            kind = EXCLUDED.kind,
            title = EXCLUDED.title,
            description = EXCLUDED.description,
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
    return web.json_response({"asset": serialize_image_asset(row)}, status=201)


@routes.patch("/api/image-assets/{id}")
async def update_image_asset(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    try:
        asset_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid asset id") from None

    existing = await pool.fetchrow("SELECT * FROM image_assets WHERE id = $1", asset_id)
    if existing is None:
        raise web.HTTPNotFound(reason="asset not found")

    payload = await request.json()
    slug = existing["slug"]
    if "slug" in payload and payload["slug"] is not None:
        try:
            slug = normalize_asset_slug(str(payload["slug"]))
        except ValueError as exc:
            raise web.HTTPBadRequest(reason=str(exc)) from None
    kind = str(payload.get("kind", existing["kind"]))
    if kind not in ASSET_KINDS:
        raise web.HTTPBadRequest(reason="invalid kind")
    title = str(payload.get("title", existing["title"])).strip()
    description = str(payload.get("description", existing["description"])).strip()

    try:
        row = await pool.fetchrow(
            """
            UPDATE image_assets
            SET slug = $2, kind = $3, title = $4, description = $5, updated_at = now()
            WHERE id = $1
            RETURNING *
            """,
            asset_id,
            slug,
            kind,
            title,
            description,
        )
    except asyncpg.UniqueViolationError:
        raise web.HTTPConflict(reason=f"slug '{slug}' already exists") from None
    return web.json_response({"asset": serialize_image_asset(row)})


@routes.delete("/api/image-assets/{id}")
async def delete_image_asset(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    try:
        asset_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid asset id") from None
    result = await pool.execute("DELETE FROM image_assets WHERE id = $1", asset_id)
    if result == "DELETE 0":
        raise web.HTTPNotFound(reason="asset not found")
    return web.json_response({"status": "ok", "id": asset_id})
