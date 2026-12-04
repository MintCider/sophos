"""头像读取与刷新 API。"""

from __future__ import annotations

from typing import Any

from aiohttp import web

from sophos.avatars import AvatarService
from sophos.file_store import FileExpiredError, FileMissingError, FileStore

routes = web.RouteTableDef()

_ALLOWED_SUBJECT_TYPES = frozenset({"user", "identity", "conversation"})


def _require_avatar_service(request: web.Request) -> AvatarService:
    service: AvatarService | None = request.app.get("avatar_service")
    if service is None:
        raise web.HTTPServiceUnavailable(reason="avatar service not initialized")
    return service


def _require_file_store(request: web.Request) -> FileStore:
    store: FileStore | None = request.app.get("file_store")
    if store is None:
        raise web.HTTPServiceUnavailable(reason="file store not initialized")
    return store


@routes.get("/api/avatars/{subject_type}/{subject_id}")
async def get_avatar(request: web.Request) -> web.Response:
    subject_type = request.match_info["subject_type"]
    if subject_type not in _ALLOWED_SUBJECT_TYPES:
        raise web.HTTPBadRequest(reason="invalid subject_type")
    try:
        subject_id = int(request.match_info["subject_id"])
        if subject_id <= 0:
            raise ValueError
    except ValueError:
        raise web.HTTPBadRequest(reason="invalid subject_id") from None

    service = _require_avatar_service(request)
    store = _require_file_store(request)

    record = await service.ensure_avatar(subject_type, subject_id)
    if record is None or record.file_id is None:
        raise web.HTTPNotFound(reason="avatar not available")

    etag = f'"{record.sha256_hex}"'
    if request.headers.get("If-None-Match") == etag:
        return web.Response(
            status=304,
            headers={
                "ETag": etag,
                "Cache-Control": "private, max-age=3600",
            },
        )

    try:
        stored, data = await store.materialize(record.file_id)
    except (FileMissingError, FileExpiredError):
        refreshed = await service.ensure_avatar(subject_type, subject_id, force_refresh=True)
        if refreshed is None or refreshed.file_id is None:
            raise web.HTTPNotFound(reason="avatar not available") from None
        try:
            stored, data = await store.materialize(refreshed.file_id)
        except (FileMissingError, FileExpiredError):
            raise web.HTTPNotFound(reason="avatar not available") from None
        etag = f'"{refreshed.sha256_hex}"'

    return web.Response(
        body=data,
        content_type=stored.mime_type,
        headers={
            "ETag": etag,
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox",
        },
    )


@routes.post("/api/avatars/refresh")
async def refresh_avatars(request: web.Request) -> web.Response:
    service = _require_avatar_service(request)
    payload: dict[str, Any] = {}
    if request.can_read_body:
        try:
            raw = await request.json()
            if isinstance(raw, dict):
                payload = raw
        except Exception:
            payload = {}

    subject_type = payload.get("subject_type")
    subject_id = payload.get("subject_id")
    if subject_type is not None or subject_id is not None:
        if subject_type not in _ALLOWED_SUBJECT_TYPES:
            raise web.HTTPBadRequest(reason="invalid subject_type")
        try:
            parsed_id = int(subject_id)  # type: ignore[arg-type]
            if parsed_id <= 0:
                raise ValueError
        except (TypeError, ValueError):
            raise web.HTTPBadRequest(reason="invalid subject_id") from None
        record = await service.ensure_avatar(str(subject_type), parsed_id, force_refresh=True)
        if record is None:
            raise web.HTTPNotFound(reason="avatar not available")
        return web.json_response(
            {
                "avatar": {
                    "id": record.id,
                    "subject_type": record.subject_type,
                    "subject_id": record.subject_id,
                    "file_id": record.file_id,
                    "description": record.description,
                    "first_seen_at": record.first_seen_at.isoformat(),
                    "last_checked_at": record.last_checked_at.isoformat(),
                }
            }
        )

    result = await service.refresh_active_avatars(force=bool(payload.get("force", False)))
    return web.json_response(result)
