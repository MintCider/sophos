"""表情包管理 API。"""

from __future__ import annotations

from typing import Any

import asyncpg
from aiohttp import web

from sophos.file_store import FileStore, FileStoreError, InvalidImageError
from sophos.stickers import StickerRecord, StickerStore

routes = web.RouteTableDef()

_ALLOWED_STATUSES = frozenset({"active", "candidate", "deleted", "blocked"})


def _require_sticker_store(request: web.Request) -> StickerStore:
    store: StickerStore | None = request.app.get("sticker_store")
    if store is None:
        raise web.HTTPServiceUnavailable(reason="sticker store not initialized")
    return store


def _require_file_store(request: web.Request) -> FileStore:
    store: FileStore | None = request.app.get("file_store")
    if store is None:
        raise web.HTTPServiceUnavailable(reason="file store not initialized")
    return store


def _parse_aliases(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        parts = raw.replace("，", ",").split(",")
        return [p.strip() for p in parts if p.strip()]
    return []


@routes.get("/api/stickers")
async def list_stickers(request: web.Request) -> web.Response:
    pool: asyncpg.Pool = request.app["pool"]
    status = request.query.get("status", "active").strip()
    query = request.query.get("q", "").strip()
    scope_type = request.query.get("scope_type", "").strip()
    try:
        limit = max(1, min(int(request.query.get("limit", "80")), 200))
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid limit") from None

    conditions: list[str] = []
    args: list[Any] = []
    if status and status != "all":
        if status not in _ALLOWED_STATUSES:
            raise web.HTTPBadRequest(reason="invalid status")
        args.append(status)
        conditions.append(f"s.status = ${len(args)}")
    if scope_type:
        if scope_type not in {"global", "conversation"}:
            raise web.HTTPBadRequest(reason="invalid scope_type")
        args.append(scope_type)
        conditions.append(f"s.scope_type = ${len(args)}")
    if query:
        args.append(f"%{query}%")
        ph = f"${len(args)}"
        conditions.append(
            f"(s.usage ILIKE {ph} OR s.image_text ILIKE {ph} "
            f"OR s.description ILIKE {ph} OR array_to_string(s.aliases, ' ') ILIKE {ph})"
        )

    where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    args.append(limit)
    rows = await pool.fetch(
        f"""
        SELECT s.*,
               (SELECT COUNT(*)::int FROM sticker_sightings sg WHERE sg.sticker_id = s.id) AS sighting_count,
               (SELECT COUNT(*)::int FROM sticker_variants sv WHERE sv.sticker_id = s.id) AS variant_count
        FROM stickers s
        {where}
        ORDER BY s.updated_at DESC, s.id DESC
        LIMIT ${len(args)}
        """,
        *args,
    )
    count_rows = await pool.fetch("SELECT status, COUNT(*)::int AS cnt FROM stickers GROUP BY status")
    counts = {s: 0 for s in _ALLOWED_STATUSES}
    for row in count_rows:
        counts[str(row["status"])] = int(row["cnt"])

    items = [
        {
            **StickerRecord.from_row(row).to_dict(),
            "sighting_count": int(row["sighting_count"] or 0),
            "variant_count": int(row["variant_count"] or 0),
        }
        for row in rows
    ]
    return web.json_response({"items": items, "counts": counts})


@routes.post("/api/stickers")
async def create_sticker(request: web.Request) -> web.Response:
    sticker_store = _require_sticker_store(request)
    file_store = _require_file_store(request)
    provider_mgr = request.app.get("provider_mgr")
    embedding_provider = provider_mgr.get_embedding_provider() if provider_mgr else None
    vision_provider = provider_mgr.get_vision_provider() if provider_mgr else None

    usage = ""
    image_text = ""
    description = ""
    aliases: list[str] = []
    scope_type = "global"
    scope_id = 0
    file_id: int | None = None
    upload_bytes: bytes | None = None

    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        while True:
            part = await reader.next()
            if part is None:
                break
            field_name = part.name or ""
            if field_name == "file":
                upload_bytes = await part.read(decode=False)
            elif field_name == "usage":
                usage = (await part.text()).strip()
            elif field_name == "image_text":
                image_text = (await part.text()).strip()
            elif field_name == "description":
                description = (await part.text()).strip()
            elif field_name == "aliases":
                aliases = _parse_aliases(await part.text())
            elif field_name == "scope_type":
                scope_type = (await part.text()).strip() or "global"
            elif field_name == "scope_id":
                raw_sid = (await part.text()).strip()
                scope_id = int(raw_sid) if raw_sid else 0
            elif field_name == "file_id":
                raw_fid = (await part.text()).strip()
                file_id = int(raw_fid) if raw_fid else None
    else:
        payload = await request.json()
        usage = str(payload.get("usage") or "").strip()
        image_text = str(payload.get("image_text") or "").strip()
        description = str(payload.get("description") or "").strip()
        aliases = _parse_aliases(payload.get("aliases"))
        scope_type = str(payload.get("scope_type") or "global").strip()
        scope_id = int(payload.get("scope_id") or 0)
        if payload.get("file_id") is not None:
            file_id = int(payload["file_id"])

    if upload_bytes is not None:
        if not upload_bytes:
            raise web.HTTPBadRequest(reason="上传文件为空")
        try:
            stored = await file_store.put_bytes(upload_bytes, kind="image")
        except (FileStoreError, InvalidImageError) as exc:
            raise web.HTTPBadRequest(reason=str(exc)) from None
        file_id = stored.id

    if file_id is None:
        raise web.HTTPBadRequest(reason="必须提供图片文件或 file_id")

    try:
        record = await sticker_store.save_sticker(
            file_id=file_id,
            usage=usage,
            image_text=image_text,
            description=description,
            aliases=aliases,
            scope_type=scope_type,
            scope_id=scope_id,
            source="webui",
            embedding_provider=embedding_provider,
        )
    except (ValueError, FileStoreError) as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None

    if not usage and vision_provider is not None:
        annotated = await sticker_store.annotate_and_embed(
            record.id,
            vision_provider=vision_provider,
            embedding_provider=embedding_provider,
        )
        if annotated is not None:
            record = annotated

    return web.json_response({"sticker": record.to_dict()}, status=201)


@routes.patch("/api/stickers/{id}")
async def update_sticker(request: web.Request) -> web.Response:
    sticker_store = _require_sticker_store(request)
    try:
        sticker_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid sticker id") from None

    payload = await request.json()
    provider_mgr = request.app.get("provider_mgr")
    embedding_provider = provider_mgr.get_embedding_provider() if provider_mgr else None

    aliases = _parse_aliases(payload["aliases"]) if "aliases" in payload else None
    try:
        updated = await sticker_store.update_sticker(
            sticker_id,
            usage=payload.get("usage") if "usage" in payload else None,
            image_text=payload.get("image_text") if "image_text" in payload else None,
            description=payload.get("description") if "description" in payload else None,
            aliases=aliases,
            scope_type=payload.get("scope_type") if "scope_type" in payload else None,
            scope_id=int(payload["scope_id"]) if payload.get("scope_id") is not None else None,
            status=payload.get("status") if "status" in payload else None,
            embedding_provider=embedding_provider,
        )
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None

    if updated is None:
        raise web.HTTPNotFound(reason="sticker not found")
    return web.json_response({"sticker": updated.to_dict()})


@routes.post("/api/stickers/{id}/promote")
async def promote_sticker(request: web.Request) -> web.Response:
    sticker_store = _require_sticker_store(request)
    try:
        sticker_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid sticker id") from None

    payload: dict[str, Any] = {}
    if request.can_read_body:
        try:
            raw = await request.json()
            if isinstance(raw, dict):
                payload = raw
        except Exception:
            payload = {}

    provider_mgr = request.app.get("provider_mgr")
    vision_provider = provider_mgr.get_vision_provider() if provider_mgr else None
    embedding_provider = provider_mgr.get_embedding_provider() if provider_mgr else None

    try:
        promoted = await sticker_store.promote_candidate(
            sticker_id,
            scope_type=str(payload.get("scope_type") or "global"),
            scope_id=int(payload.get("scope_id") or 0),
            usage=payload.get("usage"),
            vision_provider=vision_provider,
            embedding_provider=embedding_provider,
        )
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from None

    return web.json_response({"sticker": promoted.to_dict()})


@routes.delete("/api/stickers/{id}")
async def delete_sticker(request: web.Request) -> web.Response:
    sticker_store = _require_sticker_store(request)
    try:
        sticker_id = int(request.match_info["id"])
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid sticker id") from None

    block = request.query.get("block", "").lower() in {"1", "true", "yes"}
    deleted = await sticker_store.delete_sticker(sticker_id, block=block)
    if deleted is None:
        raise web.HTTPNotFound(reason="sticker not found")
    return web.json_response({"sticker": deleted.to_dict()})
