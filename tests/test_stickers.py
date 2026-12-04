"""Tests for Phase 5 sticker system (StickerStore, tools, promotion, scope, HTTP API)."""

from __future__ import annotations

import hashlib
import io
import tempfile
import unittest
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from sophos.api import create_app
from sophos.config import settings
from sophos.file_store import FileStore, StoredFile
from sophos.platform import SentMessage
from sophos.stickers import (
    StickerStore,
    format_top_stickers_block,
    parse_annotation_payload,
    phash_distance,
    sticker_embedding_text,
)
from sophos.tools.stickers import (
    DeleteStickerTool,
    SaveStickerTool,
    SearchStickersTool,
    SendStickerTool,
    UpdateStickerTool,
)


def _make_png(color: tuple[int, int, int], size: tuple[int, int] = (32, 32)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return buf.getvalue()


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
    def __init__(self) -> None:
        self.stickers: dict[int, dict[str, Any]] = {}
        self.variants: dict[bytes, dict[str, Any]] = {}
        self.sightings: list[dict[str, Any]] = []
        self._next_id = 1

    @asynccontextmanager
    async def acquire(self):
        yield _FakeConn(self)

    async def fetchval(self, sql: str, *args: Any) -> Any:
        if "FROM embedding_config" in sql:
            return "none"
        if "FROM image_cache" in sql:
            return None
        return None

    async def execute(self, sql: str, *args: Any) -> str:
        q = " ".join(sql.split())
        if q.startswith("INSERT INTO sticker_variants"):
            sha = bytes(args[0])
            if sha not in self.variants:
                self.variants[sha] = {
                    "sha256": sha,
                    "md5": bytes(args[1]),
                    "sticker_id": int(args[2]),
                    "phash": str(args[3]),
                    "width": args[4],
                    "height": args[5],
                }
            return "INSERT 0 1"
        if q.startswith("INSERT INTO sticker_sightings"):
            self.sightings.append(
                {
                    "sticker_id": int(args[0]),
                    "conversation_id": int(args[1]),
                    "sender_identity_id": args[2],
                    "message_id": args[3],
                    "seen_at": datetime.now(UTC),
                }
            )
            return "INSERT 0 1"
        if "SET send_count = send_count + 1" in q:
            row = self.stickers.get(int(args[0]))
            if row:
                row["send_count"] += 1
                row["last_sent_at"] = datetime.now(UTC)
            return "UPDATE 1"
        return "OK"

    async def fetchrow(self, sql: str, *args: Any) -> Any:
        q = " ".join(sql.split())
        if q == "SELECT * FROM stickers WHERE id = $1":
            return self.stickers.get(int(args[0]))
        if "FROM sticker_variants v JOIN stickers s" in q:
            sha, md5 = bytes(args[0]), bytes(args[1])
            for v in self.variants.values():
                if v["sha256"] == sha or v["md5"] == md5:
                    return self.stickers.get(v["sticker_id"])
            return None
        if q.startswith("INSERT INTO stickers (") and "'candidate'" in q:
            now = datetime.now(UTC)
            sid = self._next_id
            self._next_id += 1
            row = {
                "id": sid,
                "file_id": args[0],
                "phash": args[1],
                "animated": args[2],
                "width": args[3],
                "height": args[4],
                "status": "candidate",
                "source": "auto",
                "scope_type": "conversation",
                "scope_id": args[5],
                "usage": "",
                "image_text": "",
                "description": args[6],
                "aliases": [],
                "send_count": 0,
                "last_sent_at": None,
                "created_at": now,
                "updated_at": now,
                "deleted_at": None,
            }
            self.stickers[sid] = row
            return row
        if q.startswith("INSERT INTO stickers (") and "'active'" in q:
            now = datetime.now(UTC)
            sid = self._next_id
            self._next_id += 1
            row = {
                "id": sid,
                "file_id": args[0],
                "phash": args[1],
                "animated": args[2],
                "width": args[3],
                "height": args[4],
                "status": "active",
                "source": args[5],
                "scope_type": args[6],
                "scope_id": args[7],
                "usage": args[8],
                "image_text": args[9],
                "description": args[10],
                "aliases": list(args[11]),
                "send_count": 0,
                "last_sent_at": None,
                "created_at": now,
                "updated_at": now,
                "deleted_at": None,
            }
            self.stickers[sid] = row
            return row
        if "COUNT(DISTINCT conversation_id) AS conv_cnt" in q:
            sid = int(args[0])
            items = [s for s in self.sightings if s["sticker_id"] == sid]
            return {
                "conv_cnt": len({s["conversation_id"] for s in items}),
                "sender_cnt": len({s["sender_identity_id"] for s in items if s["sender_identity_id"] is not None}),
            }
        if "status = 'active', scope_type = $3, scope_id = $4" in q and "status = 'candidate'" in q:
            row = self.stickers.get(int(args[0]))
            if row and row["status"] == "candidate":
                row["file_id"] = args[1]
                row["status"] = "active"
                row["scope_type"] = args[2]
                row["scope_id"] = args[3]
                row["updated_at"] = datetime.now(UTC)
                return row
            return None
        if "SET scope_type = CASE WHEN $2 THEN 'global'" in q:
            row = self.stickers.get(int(args[0]))
            if row:
                if args[1]:
                    row["scope_type"] = "global"
                    row["scope_id"] = 0
                if args[2] is not None:
                    row["file_id"] = args[2]
                if args[3]:
                    row["width"] = args[4]
                    row["height"] = args[5]
                row["updated_at"] = datetime.now(UTC)
            return row
        if q.startswith("UPDATE stickers SET usage = $2") and "scope_type = $6" in q:
            row = self.stickers.get(int(args[0]))
            if row:
                row["usage"] = args[1]
                row["image_text"] = args[2]
                row["description"] = args[3]
                row["aliases"] = list(args[4])
                row["scope_type"] = args[5]
                row["scope_id"] = args[6]
                row["status"] = args[7]
                row["deleted_at"] = args[8]
                row["updated_at"] = datetime.now(UTC)
            return row
        if q.startswith("UPDATE stickers SET status = $2, deleted_at = COALESCE"):
            row = self.stickers.get(int(args[0]))
            if row:
                row["status"] = args[1]
                row["deleted_at"] = row["deleted_at"] or datetime.now(UTC)
                row["updated_at"] = datetime.now(UTC)
            return row
        return None

    async def fetch(self, sql: str, *args: Any) -> list[Any]:
        q = " ".join(sql.split())
        if q == "SELECT * FROM stickers WHERE animated = $1":
            return [r for r in self.stickers.values() if r["animated"] == args[0]]
        if "GROUP BY status" in q:
            counts: dict[str, int] = {}
            for r in self.stickers.values():
                counts[r["status"]] = counts.get(r["status"], 0) + 1
            return [{"status": k, "cnt": v} for k, v in counts.items()]
        if "AS sighting_count" in q:
            valid_statuses = {"active", "candidate", "deleted", "blocked"}
            status_filter = args[0] if len(args) >= 2 and args[0] in valid_statuses else None
            out = []
            for r in self.stickers.values():
                if status_filter and r["status"] != status_filter:
                    continue
                out.append(
                    {
                        **r,
                        "sighting_count": sum(1 for s in self.sightings if s["sticker_id"] == r["id"]),
                        "variant_count": sum(1 for v in self.variants.values() if v["sticker_id"] == r["id"]),
                    }
                )
            return out
        if "ILIKE" in q:
            conv_id = args[0] if len(args) == 2 else None
            needle = str(args[-1]).strip("%").lower()
            out = []
            for r in self.stickers.values():
                if r["status"] != "active" or r["file_id"] is None:
                    continue
                if conv_id is not None and not (
                    r["scope_type"] == "global" or (r["scope_type"] == "conversation" and r["scope_id"] == conv_id)
                ):
                    continue
                hay = f"{r['usage']} {r['image_text']} {r['description']} {' '.join(r['aliases'])}".lower()
                if needle in hay:
                    out.append(r)
            return out
        return []


class _FakeFileStore:
    def __init__(self) -> None:
        self._blobs: dict[int, tuple[StoredFile, bytes]] = {}
        self._next_id = 1
        self.put_calls = 0

    def make_unstored(self, data: bytes, *, phash: str = "a" * 16, width: int = 32, height: int = 32) -> StoredFile:
        fid = self._next_id
        self._next_id += 1
        stored = StoredFile(
            id=fid,
            sha256=hashlib.sha256(data).digest(),
            md5=hashlib.md5(data).digest(),
            size_bytes=len(data),
            kind="image",
            mime_type="image/png",
            width=width,
            height=height,
            frame_count=1,
            has_alpha=False,
            phash=phash,
            stored=False,
        )
        self._blobs[fid] = (stored, data)
        return stored

    async def put_bytes(self, data: bytes, *, kind: str = "image", **_kwargs: Any) -> StoredFile:
        self.put_calls += 1
        fid = self._next_id
        self._next_id += 1
        stored = StoredFile(
            id=fid,
            sha256=hashlib.sha256(data).digest(),
            md5=hashlib.md5(data).digest(),
            size_bytes=len(data),
            kind=kind,
            mime_type="image/png",
            width=32,
            height=32,
            frame_count=1,
            has_alpha=False,
            phash="a" * 16,
            stored=True,
        )
        self._blobs[fid] = (stored, data)
        return stored

    async def materialize(self, file_id: int, **_kwargs: Any) -> tuple[StoredFile, bytes]:
        return self._blobs[file_id]


class TestStickerHelpers(unittest.TestCase):
    def test_phash_distance_and_annotation_parse(self) -> None:
        self.assertEqual(phash_distance("0000", "0000"), 0)
        self.assertEqual(phash_distance("0000", "000f"), 4)
        self.assertEqual(phash_distance("abc", "abcd"), 999)

        parsed = parse_annotation_payload('```json\n{"usage": "无语", "image_text": "就这", "safe": true}\n```')
        self.assertEqual(parsed["usage"], "无语")
        self.assertEqual(parsed["image_text"], "就这")
        self.assertTrue(parsed["safe"])

        emb_text = sticker_embedding_text("无语", "就这", "猫猫翻白眼", ["汗颜"])
        self.assertIn("用途：无语", emb_text)
        self.assertIn("文字：就这", emb_text)
        self.assertIn("别名：汗颜", emb_text)

        block = format_top_stickers_block(
            [{"id": 12, "usage": "无语翻白眼", "image_text": "就这？"}]
        )
        assert block is not None
        self.assertIn("#s12 无语翻白眼「就这？」", block)


class TestStickerLifecycleAndScope(unittest.IsolatedAsyncioTestCase):
    async def test_zero_waste_candidate_promotion_and_scope_upgrade(self) -> None:
        pool = _FakePool()
        fs = _FakeFileStore()
        store = StickerStore(pool, fs)  # type: ignore[arg-type]

        png_a = _make_png((200, 100, 50))
        png_b = _make_png((201, 100, 50))  # different bytes, same phash -> variant merge
        s1 = fs.make_unstored(png_a, phash="0000000000000000")
        s2 = fs.make_unstored(png_b, phash="0000000000000001")  # hamming dist 1

        # 1st sighting: stays candidate, zero bytes persisted to disk
        r1 = await store.observe_inbound(
            stored=s1,
            image_bytes=png_a,
            conversation_id=10,
            sender_identity_id=101,
            message_id=1,
        )
        assert r1 is not None
        self.assertEqual(r1.status, "candidate")
        self.assertEqual(fs.put_calls, 0)

        # 2nd sighting by another sender in same group -> promotes to conversation-scoped active + persists!
        r2 = await store.observe_inbound(
            stored=s2,
            image_bytes=png_b,
            conversation_id=10,
            sender_identity_id=102,
            message_id=2,
        )
        assert r2 is not None
        self.assertEqual(r2.id, r1.id)
        self.assertEqual(r2.status, "active")
        self.assertEqual(r2.scope_type, "conversation")
        self.assertEqual(r2.scope_id, 10)
        self.assertEqual(fs.put_calls, 1)
        self.assertEqual(len(pool.variants), 2)

        # Sighted in a second conversation -> auto-upgrades to global!
        r3 = await store.observe_inbound(
            stored=s1,
            image_bytes=png_a,
            conversation_id=20,
            sender_identity_id=103,
            message_id=3,
        )
        assert r3 is not None
        self.assertEqual(r3.scope_type, "global")
        self.assertEqual(r3.scope_id, 0)

    async def test_tools_save_search_send_scope_update_delete(self) -> None:
        pool = _FakePool()
        fs = _FakeFileStore()
        store = StickerStore(pool, fs)  # type: ignore[arg-type]

        png = _make_png((50, 150, 220))
        stored = await fs.put_bytes(png)

        save_tool = SaveStickerTool()
        search_tool = SearchStickersTool()
        send_tool = SendStickerTool()
        update_tool = UpdateStickerTool()
        delete_tool = DeleteStickerTool()

        msg_svc = MagicMock()
        msg_svc.send_message = AsyncMock(
            return_value=SentMessage(message_id=555, conversation_id=10, external_message_id="ext1")
        )
        ctx = {
            "sticker_store": store,
            "conversation_id": 10,
            "message_service": msg_svc,
        }

        saved = await save_tool.execute(
            {"file_id": stored.id, "usage": "加油打气", "image_text": "冲冲冲", "scope": "conversation"},
            ctx,
        )
        self.assertEqual(saved["status"], "saved")
        sid = saved["sticker"]["id"]

        # Visible in conv 10, hidden in conv 99
        found_10 = await search_tool.execute({"query": "冲冲冲"}, ctx)
        self.assertEqual(found_10["count"], 1)
        found_99 = await search_tool.execute({"query": "冲冲冲"}, {**ctx, "conversation_id": 99})
        self.assertEqual(found_99["count"], 0)

        # Cannot send conv-10 sticker in conv 99
        denied = await send_tool.execute({"sticker_id": sid}, {**ctx, "conversation_id": 99})
        self.assertIn("error", denied)

        # Can send in conv 10
        sent = await send_tool.execute({"sticker_id": sid}, ctx)
        self.assertEqual(sent["status"], "sent")
        self.assertEqual(sent["message_id"], 555)
        self.assertEqual(pool.stickers[sid]["send_count"], 1)

        # Update to global
        upd = await update_tool.execute({"sticker_id": sid, "scope": "global", "usage": "元气加油"}, ctx)
        self.assertEqual(upd["sticker"]["scope_type"], "global")
        self.assertEqual(upd["sticker"]["usage"], "元气加油")

        # Soft delete with block
        deleted = await delete_tool.execute({"sticker_id": sid, "block": True, "reason": "不合适"}, ctx)
        self.assertEqual(deleted["status"], "blocked")


class TestStickerHTTPAPI(unittest.IsolatedAsyncioTestCase):
    async def test_list_create_delete_routes(self) -> None:
        pool = _FakePool()
        fs = _FakeFileStore()
        sticker_store = StickerStore(pool, fs)  # type: ignore[arg-type]

        with tempfile.TemporaryDirectory() as tmp:
            real_fs = FileStore(MagicMock(), data_dir=Path(tmp))
            real_fs.put_bytes = fs.put_bytes  # type: ignore[method-assign]
            app = await create_app(
                pool=pool,  # type: ignore[arg-type]
                provider_mgr=MagicMock(get_embedding_provider=lambda: None, get_vision_provider=lambda: None),
                memory_store=None,
                file_store=real_fs,
                sticker_store=sticker_store,
            )
            png = _make_png((90, 200, 90))
            stored = await fs.put_bytes(png)

            with patch.object(settings, "webui_password", ""):
                async with TestClient(TestServer(app)) as client:
                    create_resp = await client.post(
                        "/api/stickers",
                        json={"file_id": stored.id, "usage": "开心", "scope_type": "global"},
                    )
                    self.assertEqual(create_resp.status, 201)
                    sid = (await create_resp.json())["sticker"]["id"]

                    list_resp = await client.get("/api/stickers?status=active")
                    self.assertEqual(list_resp.status, 200)
                    body = await list_resp.json()
                    self.assertEqual(len(body["items"]), 1)
                    self.assertEqual(body["counts"]["active"], 1)

                    del_resp = await client.delete(f"/api/stickers/{sid}?block=true")
                    self.assertEqual(del_resp.status, 200)
                    self.assertEqual((await del_resp.json())["sticker"]["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
