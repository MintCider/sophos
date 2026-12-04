"""Tests for Phase 4 avatar system (AvatarService, ViewAvatarTool, notices, HTTP API)."""

from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from sophos.api import create_app
from sophos.avatars import AvatarRecord, AvatarService, build_avatar_change_notice
from sophos.config import settings
from sophos.file_store import FileStore, StoredFile
from sophos.onebot_adapter import OneBot11Adapter
from sophos.platform import Capability, ConversationKind
from sophos.tools.avatars import ViewAvatarTool


def _make_png(color: tuple[int, int, int]) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        self.status = status
        self._body = body
        self.headers = headers or {}
        self.content = self

    async def iter_chunked(self, _n: int):
        if self._body:
            yield self._body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args: Any):
        return False


class _FakeSession:
    def __init__(self, responses: list[_FakeResponse]) -> None:
        self._responses = list(responses)
        self.calls: list[tuple[str, dict[str, str]]] = []

    def get(self, url: str, *, headers: dict[str, str] | None = None, **_kwargs: Any):
        self.calls.append((url, dict(headers or {})))
        return self._responses.pop(0)


class _FakeConn:
    def __init__(self, pool: _FakePool) -> None:
        self._pool = pool

    @asynccontextmanager
    async def transaction(self):
        yield

    async def execute(self, sql: str, *args: Any):
        return await self._pool.execute(sql, *args)

    async def fetchrow(self, sql: str, *args: Any):
        return await self._pool.fetchrow(sql, *args)


class _FakePool:
    """In-memory subset of DB tables used by AvatarService."""

    def __init__(self) -> None:
        self.identities: dict[int, dict[str, Any]] = {
            10: {
                "id": 10,
                "user_id": 100,
                "platform": "qq",
                "identity_namespace": "global",
                "external_user_id": "123456",
                "display_name": "Alice",
            }
        }
        self.conversations: dict[int, dict[str, Any]] = {
            20: {
                "id": 20,
                "kind": "group",
                "external_conversation_id": "987654",
                "account_id": 1,
                "platform": "qq",
                "identity_namespace": "global",
            },
            21: {
                "id": 21,
                "kind": "direct",
                "external_conversation_id": "123456",
                "account_id": 1,
                "platform": "qq",
                "identity_namespace": "global",
            },
        }
        self.avatars: list[dict[str, Any]] = []
        self._next_avatar_id = 1

    @asynccontextmanager
    async def acquire(self):
        yield _FakeConn(self)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "FROM user_identities" in sql and "WHERE user_id = $1" in sql:
            for item in self.identities.values():
                if item["user_id"] == args[0]:
                    return item["id"]
            return None
        if "SELECT 1 FROM user_identities WHERE id = $1" in sql:
            return 1 if args[0] in self.identities else None
        if "FROM user_identities" in sql and "external_user_id = $3" in sql:
            for item in self.identities.values():
                if (
                    item["platform"] == args[0]
                    and item["identity_namespace"] == args[1]
                    and item["external_user_id"] == args[2]
                ):
                    return item["id"]
            return None
        return None

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        if "SELECT platform, external_user_id FROM user_identities" in sql:
            return self.identities.get(args[0])
        if "FROM conversations c" in sql:
            return self.conversations.get(args[0])
        if "FROM avatars" in sql and "is_current = true" in sql and "UPDATE" not in sql:
            st, sid = args[0], args[1]
            for row in self.avatars:
                if row["subject_type"] == st and row["subject_id"] == sid and row["is_current"]:
                    return row
            return None
        if sql.strip().startswith("UPDATE avatars SET last_checked_at = now() WHERE id = $1"):
            for row in self.avatars:
                if row["id"] == args[0]:
                    row["last_checked_at"] = datetime.now(UTC)
                    return row
            return None
        if sql.strip().startswith("UPDATE avatars") and "SET file_id = $2" in sql:
            for row in self.avatars:
                if row["id"] == args[0]:
                    row["file_id"] = args[1]
                    if args[2]:
                        row["etag"] = args[2]
                    if args[3]:
                        row["last_modified"] = args[3]
                    row["last_checked_at"] = datetime.now(UTC)
                    return row
            return None
        if sql.strip().startswith("INSERT INTO avatars"):
            now = datetime.now(UTC)
            row = {
                "id": self._next_avatar_id,
                "subject_type": args[0],
                "subject_id": args[1],
                "sha256": args[2],
                "file_id": args[3],
                "description": None,
                "etag": args[4],
                "last_modified": args[5],
                "first_seen_at": now,
                "last_checked_at": now,
                "is_current": True,
            }
            self._next_avatar_id += 1
            self.avatars.append(row)
            return row
        return None

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        if "FROM avatars" in sql and "ORDER BY first_seen_at DESC" in sql:
            st, sid = args[0], args[1]
            return [r for r in reversed(self.avatars) if r["subject_type"] == st and r["subject_id"] == sid]
        return []

    async def execute(self, sql: str, *args: Any) -> str:
        if "SET is_current = false, file_id = NULL" in sql:
            st, sid = args[0], args[1]
            for row in self.avatars:
                if row["subject_type"] == st and row["subject_id"] == sid and row["is_current"]:
                    row["is_current"] = False
                    row["file_id"] = None
            return "UPDATE 1"
        if "SET description = $2 WHERE id = $1" in sql:
            for row in self.avatars:
                if row["id"] == args[0]:
                    row["description"] = args[1]
            return "UPDATE 1"
        return "OK"


class _FakeFileStore:
    def __init__(self) -> None:
        self._blobs: dict[int, tuple[StoredFile, bytes]] = {}
        self._next_id = 1

    async def put_bytes(self, data: bytes, *, kind: str = "image", **_kwargs: Any) -> StoredFile:
        sha = hashlib.sha256(data).digest()
        md5 = hashlib.md5(data).digest()
        fid = self._next_id
        self._next_id += 1
        stored = StoredFile(
            id=fid,
            sha256=sha,
            md5=md5,
            size_bytes=len(data),
            kind=kind,
            mime_type="image/png",
            width=16,
            height=16,
            frame_count=1,
            has_alpha=False,
            phash="0" * 16,
            stored=True,
        )
        self._blobs[fid] = (stored, data)
        return stored

    async def materialize(self, file_id: int, **_kwargs: Any) -> tuple[StoredFile, bytes]:
        return self._blobs[file_id]


class TestOneBotAvatarURL(unittest.TestCase):
    def test_resolve_avatar_url(self) -> None:
        self.assertIn(Capability.AVATAR, OneBot11Adapter.capabilities)
        self.assertEqual(
            OneBot11Adapter.resolve_avatar_url("identity", "123456"),
            "https://q1.qlogo.cn/g?b=qq&nk=123456&s=640",
        )
        self.assertEqual(
            OneBot11Adapter.resolve_avatar_url("conversation", "987654", conversation_kind=ConversationKind.GROUP),
            "https://p.qlogo.cn/gh/987654/987654/640",
        )
        self.assertIsNone(OneBot11Adapter.resolve_avatar_url("identity", "not-a-number"))


class TestAvatarService(unittest.IsolatedAsyncioTestCase):
    async def test_canonical_subject_resolution(self) -> None:
        pool = _FakePool()
        fs = _FakeFileStore()
        service = AvatarService(pool, fs)  # type: ignore[arg-type]

        self.assertEqual(await service.resolve_canonical_subject("user", 100), ("identity", 10))
        self.assertEqual(await service.resolve_canonical_subject("conversation", 20), ("conversation", 20))
        # Direct conversation resolves to peer user identity
        self.assertEqual(await service.resolve_canonical_subject("conversation", 21), ("identity", 10))
        self.assertIsNone(await service.resolve_canonical_subject("user", 999))

    async def test_fetch_cache_304_and_change_rotation(self) -> None:
        pool = _FakePool()
        fs = _FakeFileStore()
        service = AvatarService(pool, fs)  # type: ignore[arg-type]

        png1 = _make_png((255, 0, 0))
        png2 = _make_png((0, 0, 255))
        session = _FakeSession(
            [
                _FakeResponse(200, png1, {"ETag": '"v1"', "Last-Modified": "Mon, 01 Jan 2026 00:00:00 GMT"}),
                _FakeResponse(304),
                _FakeResponse(200, png2, {"ETag": '"v2"'}),
            ]
        )

        # 1. Initial fetch stores blob & creates row
        rec1 = await service.ensure_avatar("user", 100, session=session)  # type: ignore[arg-type]
        assert rec1 is not None
        self.assertEqual(rec1.subject_type, "identity")
        self.assertEqual(rec1.subject_id, 10)
        self.assertEqual(rec1.file_id, 1)
        self.assertEqual(len(session.calls), 1)

        # 2. Cached fast path avoids HTTP
        rec_cached = await service.ensure_avatar("user", 100, session=session)  # type: ignore[arg-type]
        assert rec_cached is not None
        self.assertEqual(rec_cached.id, rec1.id)
        self.assertEqual(len(session.calls), 1)

        # 3. Force refresh sends conditional headers & handles 304
        rec_304 = await service.ensure_avatar("user", 100, force_refresh=True, session=session)  # type: ignore[arg-type]
        assert rec_304 is not None
        self.assertEqual(rec_304.id, rec1.id)
        self.assertEqual(session.calls[1][1].get("If-None-Match"), '"v1"')

        # Add a description to old row before change
        await pool.execute("UPDATE avatars SET description = $2 WHERE id = $1", rec1.id, "红色方块")

        # 4. Changed bytes rotate current row & null old file_id while keeping old description
        rec2 = await service.ensure_avatar("user", 100, force_refresh=True, session=session)  # type: ignore[arg-type]
        assert rec2 is not None
        self.assertNotEqual(rec2.id, rec1.id)
        self.assertEqual(rec2.file_id, 2)
        old_row = pool.avatars[0]
        self.assertFalse(old_row["is_current"])
        self.assertIsNone(old_row["file_id"])
        self.assertEqual(old_row["description"], "红色方块")

    async def test_describe_avatar_and_view_tool(self) -> None:
        pool = _FakePool()
        fs = _FakeFileStore()
        service = AvatarService(pool, fs)  # type: ignore[arg-type]

        png1 = _make_png((10, 200, 10))
        session = _FakeSession([_FakeResponse(200, png1)])
        await service.ensure_avatar("conversation", 20, session=session)  # type: ignore[arg-type]

        tool = ViewAvatarTool()
        mock_vision = MagicMock()
        mock_chat = AsyncMock(return_value={"message": {"content": "绿色简约头像"}})
        with patch("sophos.avatars.observability.chat", new=mock_chat):
            res = await tool.execute(
                {},
                {
                    "avatar_service": service,
                    "conversation_id": 20,
                    "vision_provider": mock_vision,
                },
            )
        self.assertEqual(res["file_id"], 1)
        self.assertEqual(res["description"], "绿色简约头像")
        self.assertEqual(pool.avatars[0]["description"], "绿色简约头像")


class TestAvatarChangeNotice(unittest.IsolatedAsyncioTestCase):
    async def test_notice_only_when_changed_after_last_reply(self) -> None:
        pool = MagicMock()
        pool.fetchval = AsyncMock(return_value=None)
        pool.fetchrow = AsyncMock(return_value={"file_id": 55, "description": None})
        pool.fetch = AsyncMock(return_value=[{"user_id": 42, "display_name": "Bob", "file_id": 56}])

        now = datetime.now(UTC)
        rows = [
            {"source": "sophos", "timestamp": now - timedelta(hours=2), "user_id": 1},
            {"source": "user", "timestamp": now - timedelta(minutes=5), "user_id": 42, "nickname": "Bob"},
        ]
        notice = await build_avatar_change_notice(
            pool,
            conversation_id=20,
            recent_rows=rows,
            self_user_id=1,
        )
        assert notice is not None
        self.assertIn("[头像变动]", notice)
        self.assertIn("#f55", notice)
        self.assertIn("Bob(u42)", notice)
        self.assertIn("#f56", notice)

    async def test_no_notice_when_nothing_changed(self) -> None:
        pool = MagicMock()
        pool.fetchval = AsyncMock(return_value=None)
        pool.fetchrow = AsyncMock(return_value=None)
        pool.fetch = AsyncMock(return_value=[])
        notice = await build_avatar_change_notice(
            pool,
            conversation_id=20,
            recent_rows=[{"source": "user", "timestamp": datetime.now(UTC), "user_id": 42}],
            self_user_id=1,
        )
        self.assertIsNone(notice)


class TestAvatarHTTPAPI(unittest.IsolatedAsyncioTestCase):
    async def test_get_avatar_etag_and_404(self) -> None:
        png = _make_png((120, 80, 220))
        sha = hashlib.sha256(png).digest()
        now = datetime.now(UTC)
        record = AvatarRecord(
            id=1,
            subject_type="identity",
            subject_id=10,
            sha256=sha,
            file_id=7,
            description=None,
            etag=None,
            last_modified=None,
            first_seen_at=now,
            last_checked_at=now,
            is_current=True,
        )
        stored = StoredFile(
            id=7,
            sha256=sha,
            md5=hashlib.md5(png).digest(),
            size_bytes=len(png),
            kind="image",
            mime_type="image/png",
            width=16,
            height=16,
            frame_count=1,
            has_alpha=False,
            phash="0" * 16,
            stored=True,
        )

        avatar_service = MagicMock()
        avatar_service.ensure_avatar = AsyncMock(side_effect=lambda st, sid, **kw: record if sid == 100 else None)

        with tempfile.TemporaryDirectory() as tmp:
            file_store = FileStore(MagicMock(), data_dir=Path(tmp))
            file_store.materialize = AsyncMock(return_value=(stored, png))  # type: ignore[method-assign]
            app = await create_app(
                pool=MagicMock(),
                provider_mgr=MagicMock(),
                memory_store=None,
                file_store=file_store,
                avatar_service=avatar_service,
            )
            with patch.object(settings, "webui_password", ""):
                async with TestClient(TestServer(app)) as client:
                    resp = await client.get("/api/avatars/user/100")
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.content_type, "image/png")
                    self.assertEqual(await resp.read(), png)
                    etag = resp.headers["ETag"]
                    self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")

                    resp_304 = await client.get("/api/avatars/user/100", headers={"If-None-Match": etag})
                    self.assertEqual(resp_304.status, 304)

                    resp_404 = await client.get("/api/avatars/user/999")
                    self.assertEqual(resp_404.status, 404)

                    resp_400 = await client.get("/api/avatars/invalid/1")
                    self.assertEqual(resp_400.status, 400)


if __name__ == "__main__":
    unittest.main()
