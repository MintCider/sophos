import base64
import hashlib
import io
import json
import os
import tempfile
import time
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from sophos.adapter_router import AdapterRouter
from sophos.api import create_app
from sophos.file_store import (
    FileExpiredError,
    FileStore,
    FileTooLargeError,
    InvalidImageError,
    StorageQuotaExceededError,
    StoredFile,
    normalize_md5_hex,
)
from sophos.llm.context import _build_multi_turn, format_image_descriptions
from sophos.messaging import MessageService
from sophos.onebot_adapter import OneBot11Adapter
from sophos.platform import (
    AdapterSendResult,
    Capability,
    ConversationKind,
    ConversationRef,
    IdentityRef,
    SendMessageRequest,
)
from sophos.tools.image_gen import CheckImageQueueTool, _generate_and_send, fail_interrupted_image_generations
from sophos.tools.messaging import SendMessageTool
from sophos.tools.vision import CorrectImageDescriptionTool


def _make_png(color: tuple[int, int, int, int] = (20, 120, 220, 255), size: tuple[int, int] = (32, 24)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", size, color).save(buf, format="PNG")
    return buf.getvalue()


class _FakeFilePool:
    """Minimal in-memory fake asyncpg pool for FileStore tests."""

    def __init__(self) -> None:
        self.files: dict[int, dict] = {}
        self.by_sha256: dict[bytes, int] = {}
        self.attachments: list[dict] = []
        self.next_id = 1

    async def fetchrow(self, sql: str, *args):
        q = " ".join(sql.split())
        if q.startswith("INSERT INTO files"):
            sha256, md5, size_bytes, kind, mime_type, w, h, frames, alpha, phash, stored = args
            existing_id = self.by_sha256.get(sha256)
            now = datetime.now(tz=UTC)
            if existing_id is not None:
                row = self.files[existing_id]
                row["stored"] = bool(row["stored"] or stored)
                row["last_used_at"] = now
                return dict(row)
            fid = self.next_id
            self.next_id += 1
            row = {
                "id": fid,
                "sha256": sha256,
                "md5": md5,
                "size_bytes": size_bytes,
                "kind": kind,
                "mime_type": mime_type,
                "width": w,
                "height": h,
                "frame_count": frames,
                "has_alpha": alpha,
                "phash": phash,
                "stored": stored,
                "created_at": now,
                "last_used_at": now,
            }
            self.files[fid] = row
            self.by_sha256[sha256] = fid
            return dict(row)
        if q.startswith("SELECT * FROM files WHERE id = $1"):
            row = self.files.get(int(args[0]))
            return dict(row) if row else None
        if q.startswith("UPDATE files SET last_used_at = now() WHERE id = ( SELECT id FROM files WHERE md5 = $1"):
            md5_bytes = args[0]
            stored_only = "AND stored = true" in q
            matches = [
                r for r in self.files.values() if r["md5"] == md5_bytes and (not stored_only or r["stored"])
            ]
            if not matches:
                return None
            row = sorted(matches, key=lambda r: (r["stored"], r["last_used_at"], r["id"]), reverse=True)[0]
            row["last_used_at"] = datetime.now(tz=UTC)
            return dict(row)
        if q.startswith("UPDATE files f SET stored = false WHERE f.id = $1"):
            fid = int(args[0])
            row = self.files.get(fid)
            if row and row["stored"] and row["last_used_at"] == args[1]:
                row["stored"] = False
                return dict(row)
            return None
        if q.startswith("DELETE FROM files f WHERE f.id = $1"):
            fid = int(args[0])
            row = self.files.get(fid)
            if row is None:
                return None
            if any(a["file_id"] == fid for a in self.attachments):
                return None
            del self.files[fid]
            self.by_sha256.pop(row["sha256"], None)
            return dict(row)
        if "COUNT(*) AS total_rows" in q:
            rows = list(self.files.values())
            stored_rows = [r for r in rows if r["stored"]]
            return {
                "total_rows": len(rows),
                "stored_count": len(stored_rows),
                "stored_bytes": sum(r["size_bytes"] for r in stored_rows),
                "metadata_only_count": len(rows) - len(stored_rows),
                "cache_count": len(stored_rows),
                "cache_bytes": sum(r["size_bytes"] for r in stored_rows),
            }
        if "JOIN image_assets ref" in q or "JOIN avatars ref" in q or "JOIN stickers ref" in q:
            return {"count": 0, "bytes": 0}
        raise AssertionError(f"Unexpected fetchrow SQL: {q}")

    async def fetch(self, sql: str, *args):
        q = " ".join(sql.split())
        if "FROM attachments WHERE file_id = $1" in q:
            fid = int(args[0])
            return [a for a in self.attachments if a["file_id"] == fid and a.get("source_url")]
        if "SELECT f.id, f.sha256, f.size_bytes, f.last_used_at FROM files f WHERE f.stored" in q:
            rows = [dict(r) for r in self.files.values() if r["stored"]]
            return sorted(rows, key=lambda r: (r["last_used_at"], r["id"]))
        if "SELECT f.id FROM files f WHERE f.last_used_at" in q:
            unreferenced = [
                {"id": r["id"]}
                for r in self.files.values()
                if not any(a["file_id"] == r["id"] for a in self.attachments)
            ]
            return unreferenced
        if q == "SELECT sha256 FROM files WHERE stored = true":
            return [{"sha256": r["sha256"]} for r in self.files.values() if r["stored"]]
        if "FROM files f" in q and "EXISTS (SELECT 1 FROM image_assets" in q:
            rows = [dict(r, pinned=False) for r in self.files.values() if "f.stored = true" not in q or r["stored"]]
            return sorted(rows, key=lambda r: (r["last_used_at"], r["id"]), reverse=True)
        raise AssertionError(f"Unexpected fetch SQL: {q}")

    async def fetchval(self, sql: str, *args):
        q = " ".join(sql.split())
        if "SELECT COALESCE(SUM(size_bytes), 0) FROM files f WHERE f.stored" in q:
            return sum(r["size_bytes"] for r in self.files.values() if r["stored"])
        if q == "SELECT 1 FROM files WHERE sha256 = $1 AND stored = true":
            fid = self.by_sha256.get(args[0])
            return 1 if fid is not None and self.files[fid]["stored"] else None
        raise AssertionError(f"Unexpected fetchval SQL: {q}")

    async def execute(self, sql: str, *args):
        q = " ".join(sql.split())
        if q.startswith("UPDATE files SET last_used_at = now() WHERE id = $1"):
            row = self.files.get(int(args[0]))
            if row:
                row["last_used_at"] = datetime.now(tz=UTC)
            return "UPDATE 1"
        raise AssertionError(f"Unexpected execute SQL: {q}")


class FileStoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.pool = _FakeFilePool()
        self.store = FileStore(self.pool, data_dir=self._tmp.name, min_free_bytes=0)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_register_bytes_lazy_and_put_bytes_persist_atomic(self) -> None:
        png = _make_png()
        lazy = await self.store.register_bytes(png, kind="image", persist=False)
        self.assertFalse(lazy.stored)
        self.assertEqual((lazy.width, lazy.height, lazy.frame_count), (32, 24, 1))
        self.assertTrue(lazy.has_alpha)
        self.assertEqual(lazy.mime_type, "image/png")
        self.assertIsNotNone(lazy.phash)
        self.assertFalse(self.store.path(lazy).exists())

        persisted = await self.store.put_bytes(png, kind="image")
        self.assertEqual(persisted.id, lazy.id)
        self.assertTrue(persisted.stored)
        self.assertTrue(self.store.path(persisted).exists())
        self.assertEqual(await self.store.read(persisted.id), png)

    async def test_rejects_svg_and_oversized_payload(self) -> None:
        with self.assertRaises(InvalidImageError):
            await self.store.put_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'></svg>", kind="image")

        small_store = FileStore(self.pool, data_dir=self._tmp.name, min_free_bytes=0, max_image_bytes=16)  # type: ignore[arg-type]
        with self.assertRaises(FileTooLargeError):
            await small_store.put_bytes(_make_png(), kind="image")

    async def test_disk_free_space_circuit_breaker(self) -> None:
        guarded = FileStore(self.pool, data_dir=self._tmp.name, min_free_bytes=10**18)  # type: ignore[arg-type]
        with patch("sophos.file_store.observability.record_error", new_callable=AsyncMock) as rec:
            with self.assertRaises(StorageQuotaExceededError):
                await guarded.put_bytes(_make_png(), kind="image")
            rec.assert_awaited_once()

    async def test_materialize_downloads_lazy_file_and_handles_expired(self) -> None:
        png = _make_png((90, 20, 200, 255))
        lazy = await self.store.register_bytes(png, kind="image", persist=False)
        self.pool.attachments.append({"id": 1, "file_id": lazy.id, "source_url": "https://img.example/a.png"})

        with patch.object(self.store, "fetch_bytes", AsyncMock(return_value=png)):
            stored, data = await self.store.materialize(lazy.id)
        self.assertTrue(stored.stored)
        self.assertEqual(data, png)
        self.assertTrue(self.store.path(stored).exists())

        lazy2 = await self.store.register_bytes(_make_png((1, 2, 3, 255)), kind="image", persist=False)
        self.pool.attachments.append({"id": 2, "file_id": lazy2.id, "source_url": "https://img.example/expired.png"})
        with (
            patch.object(self.store, "fetch_bytes", AsyncMock(side_effect=FileExpiredError("HTTP 403"))),
            self.assertRaises(FileExpiredError),
        ):
            await self.store.materialize(lazy2.id)

    async def test_evict_cache_collect_orphans_and_sweep_disk(self) -> None:
        f1 = await self.store.put_bytes(_make_png((10, 20, 30, 255)), kind="image")
        f2 = await self.store.put_bytes(_make_png((200, 100, 50, 255)), kind="image")
        self.pool.attachments.append({"id": 1, "file_id": f1.id, "source_url": "https://img.example/1.png"})

        evicted = await self.store.evict_cache(max_bytes=1)
        self.assertEqual(evicted["evicted_count"], 2)
        self.assertFalse(self.store.path(f1).exists())
        self.assertFalse(self.store.path(f2).exists())
        # Metadata row stays intact; f2 is unreferenced so orphan GC removes it while keeping f1.
        gc = await self.store.collect_orphans(grace_hours=0)
        self.assertEqual(gc["deleted_rows"], 1)
        self.assertIn(f1.id, self.pool.files)
        self.assertNotIn(f2.id, self.pool.files)

        # Stale tmp file and ghost blob are cleaned by sweep_disk.
        stale_tmp = self.store.tmp_dir / "old.tmp"
        stale_tmp.write_bytes(b"stale")
        ghost_hex = hashlib.sha256(b"ghost").hexdigest()
        ghost_blob = self.store.blob_path_for_hex(ghost_hex)
        ghost_blob.parent.mkdir(parents=True, exist_ok=True)
        ghost_blob.write_bytes(b"ghost")
        old_time = time.time() - 100_000
        os.utime(stale_tmp, (old_time, old_time))
        os.utime(ghost_blob, (old_time, old_time))

        swept = await self.store.sweep_disk(tmp_max_age_seconds=60, blob_grace_seconds=60)
        self.assertEqual(swept["tmp_removed"], 1)
        self.assertEqual(swept["blobs_removed"], 1)
        self.assertFalse(stale_tmp.exists())
        self.assertFalse(ghost_blob.exists())

    def test_normalize_md5_hex(self) -> None:
        self.assertEqual(
            normalize_md5_hex("5D13D1B42002E72F0562EEBBE873B67A.png"),
            "5d13d1b42002e72f0562eebbe873b67a",
        )
        self.assertIsNone(normalize_md5_hex("not-an-md5.jpg"))


class MessagingAndContextFileTests(unittest.IsolatedAsyncioTestCase):
    async def test_onebot_normalizes_md5_sticker_and_sends_file_id(self) -> None:
        png = _make_png()
        fake_store = SimpleNamespace(read=AsyncMock(return_value=png))
        platform_store = AsyncMock()
        self_id = IdentityRef(32, 42, "qq", "global", "200", "bot")
        sender = IdentityRef(31, 41, "qq", "global", "100", "u")
        platform_store.resolve_identity.return_value = sender
        platform_store.resolve_conversation.return_value = ConversationRef(20, 10, ConversationKind.GROUP, "300")
        api = AsyncMock()
        api.call.return_value = {"message_id": 999}
        adapter = OneBot11Adapter(
            api=api,
            platform_store=platform_store,
            binding_id=11,
            account_id=10,
            self_identity=self_id,
            file_store=fake_store,  # type: ignore[arg-type]
        )

        event = await adapter.normalize_event(
            {
                "post_type": "message",
                "message_type": "group",
                "message_id": 10,
                "group_id": 300,
                "user_id": 100,
                "sender": {"nickname": "u"},
                "message": [
                    {
                        "type": "image",
                        "data": {
                            "url": "https://qq/img",
                            "file": "5D13D1B42002E72F0562EEBBE873B67A.png",
                            "sub_type": 1,
                            "summary": "[动画表情]",
                        },
                    }
                ],
            }
        )
        assert event is not None
        seg = event.segments[0]["data"]
        self.assertEqual(seg["content_md5"], "5d13d1b42002e72f0562eebbe873b67a")
        self.assertTrue(seg["is_sticker"])

        out = await adapter._to_onebot_segments([{"type": "image", "data": {"file_id": 7, "is_sticker": True}}])
        self.assertEqual(
            out,
            [
                {
                    "type": "image",
                    "data": {
                        "file": f"base64://{base64.b64encode(png).decode('ascii')}",
                        "sub_type": 1,
                        "summary": "[动画表情]",
                    },
                }
            ],
        )

    async def test_message_service_and_send_tool_deliver_attachment_ids(self) -> None:
        stored = StoredFile(
            id=12,
            sha256=b"a" * 32,
            md5=b"b" * 16,
            size_bytes=123,
            kind="image",
            mime_type="image/png",
            width=32,
            height=24,
            frame_count=1,
            has_alpha=True,
            phash="phash123",
            stored=True,
        )
        file_store = SimpleNamespace(get=AsyncMock(return_value=stored))
        store = AsyncMock()
        store.pool = AsyncMock()
        store.pool.fetchval.return_value = "一只猫"
        store.save_outbound_message.return_value = 500
        platform_store = AsyncMock()
        platform_store.get_conversation.return_value = ConversationRef(20, 10, ConversationKind.GROUP, "300")
        adapter = SimpleNamespace(
            binding_id=11,
            account_id=10,
            self_identity=IdentityRef(32, 42, "qq", "global", "200", "bot"),
            capabilities=frozenset({Capability.MESSAGE_SEND, Capability.MESSAGE_IMAGE, Capability.MESSAGE_ATTACHMENT}),
            send_message=AsyncMock(
                return_value=AdapterSendResult(external_message_id="888", occurred_at=datetime.now(tz=UTC))
            ),
        )
        router = AdapterRouter()
        router.register(adapter)  # type: ignore[arg-type]
        service = MessageService(store, platform_store, router, file_store=file_store)  # type: ignore[arg-type]

        result = await SendMessageTool().execute(
            {"text": "", "attachment_file_ids": [12]},
            {"message_service": service, "conversation_id": 20},
        )
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["attachment_file_ids"], [12])
        sent_segments = adapter.send_message.await_args.args[0].segments
        self.assertEqual(sent_segments, [{"type": "image", "data": {"file_id": 12}}])
        saved_meta = store.save_outbound_message.await_args.kwargs["metadata"]
        self.assertEqual(saved_meta["images"][0]["file_id"], 12)
        self.assertEqual(saved_meta["images"][0]["description"], "一只猫")
        store.save_attachments.assert_awaited_once()

        empty_err = await SendMessageTool().execute({"text": ""}, {"message_service": service, "conversation_id": 20})
        self.assertIn("error", empty_err)

    async def test_context_renders_short_file_ids_and_correct_tool_uses_file_id(self) -> None:
        row = {
            "id": 10,
            "source": "user",
            "raw_message": [
                {"type": "image", "data": {"url": "u"}},
                {"type": "file", "data": {"file_id": 456, "name": "report.csv", "size": 100}},
            ],
            "extra": {"images": [{"file_id": 123, "hash": "longphash", "description": "一只橘猫"}]},
        }
        self.assertEqual(format_image_descriptions(row), "[图片#f123: 一只橘猫]")
        with patch.dict("sophos.runtime_config._cache", {"llm_user_schema": "{{message}}"}):
            msg = _build_multi_turn([row], "sys")[1]["content"]
        self.assertEqual(msg, "[图片#f123: 一只橘猫][文件#f456: report.csv 100 B]")

        pool = AsyncMock()
        pool.fetchval.return_value = "phash_from_files"
        pool.execute.return_value = "UPDATE 1"
        res = await CorrectImageDescriptionTool().execute(
            {"file_id": 123, "correct_description": "其实是柴犬"},
            {"store": SimpleNamespace(pool=pool)},
        )
        self.assertEqual(res["status"], "ok")
        self.assertEqual(pool.execute.await_args.args[1:], ("phash_from_files", "其实是柴犬"))


class ImageGenerationPersistenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_generate_and_send_persists_to_file_store_and_db(self) -> None:
        png = _make_png()
        b64 = base64.b64encode(png).decode("ascii")
        stored = StoredFile(
            id=77,
            sha256=b"x" * 32,
            md5=b"y" * 16,
            size_bytes=len(png),
            kind="image",
            mime_type="image/png",
            width=32,
            height=24,
            frame_count=1,
            has_alpha=True,
            phash="genphash",
            stored=True,
        )
        file_store = SimpleNamespace(put_bytes=AsyncMock(return_value=stored))
        message_service = SimpleNamespace(
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=901))
        )
        store = SimpleNamespace(update_image_metadata=AsyncMock())
        pool = AsyncMock()

        with (
            patch("sophos.tools.image_gen.ImageGenerationTool._call_openai", AsyncMock(return_value=(None, b64))),
            patch("sophos.vision.get_or_create_cache_entry", AsyncMock(return_value={"description": ""})),
            patch("sophos.vision.describe_image", AsyncMock(return_value="画了一只蓝猫")),
            patch("sophos.vision.update_cache_after_explore", AsyncMock()),
        ):
            await _generate_and_send(
                task_id="img_test1",
                base_url="https://api.example/v1",
                api_key="k",
                model_name="gpt-image-1",
                api_type="openai",
                prompt="a blue cat",
                callback_text=None,
                request_timeout=60,
                size="auto",
                fmt="png",
                quality="auto",
                context={
                    "pool": pool,
                    "store": store,
                    "message_service": message_service,
                    "file_store": file_store,
                    "conversation_id": 20,
                    "vision_provider": object(),
                },
                provider_alias="openai",
            )

        file_store.put_bytes.assert_awaited_once_with(png, kind="image")
        req: SendMessageRequest = message_service.send_message.await_args.args[0]
        self.assertEqual(req.attachment_ids, (77,))
        self.assertEqual(req.inline_media, ())
        # DB generation completion updated with file_id=77 and message_id=901
        update_args = pool.execute.await_args.args
        self.assertEqual(update_args[1], "img_test1")
        self.assertEqual(update_args[2], "completed")
        self.assertEqual(update_args[3], 77)
        self.assertEqual(update_args[4], 901)
        # VLM metadata includes file_id
        meta = store.update_image_metadata.await_args.args[1][0]
        self.assertEqual(meta["file_id"], 77)
        self.assertEqual(meta["description"], "画了一只蓝猫")

    async def test_check_image_queue_queries_history_and_prompts(self) -> None:
        now = datetime.now(tz=UTC)
        pool = AsyncMock()
        pool.fetch.side_effect = [
            [],
            [
                {
                    "task_id": "img_1",
                    "status": "completed",
                    "conversation_id": 20,
                    "file_id": 77,
                    "message_id": 901,
                    "callback_message_id": None,
                    "provider_alias": "openai",
                    "model_name": "gpt-image-1",
                    "api_type": "openai",
                    "prompt": "a blue cat wearing glasses",
                    "callback_text": None,
                    "params": json.dumps({"size": "1024x1024"}),
                    "error": None,
                    "created_at": now,
                    "completed_at": now,
                }
            ],
        ]
        res = await CheckImageQueueTool().execute(
            {"query": "blue cat", "limit": 5},
            {"pool": pool, "conversation_id": 20},
        )
        self.assertEqual(res["pending_count"], 0)
        self.assertEqual(res["completed_count"], 1)
        self.assertEqual(res["completed"][0]["file_id"], 77)
        self.assertEqual(res["completed"][0]["prompt"], "a blue cat wearing glasses")
        self.assertIn("ILIKE", pool.fetch.await_args_list[1].args[0])

        pool.execute.return_value = "UPDATE 2"
        self.assertEqual(await fail_interrupted_image_generations(pool), 2)


class FileRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def test_file_serving_and_storage_routes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            pool = _FakeFilePool()
            fstore = FileStore(pool, data_dir=tmp, min_free_bytes=0)  # type: ignore[arg-type]
            png = _make_png()
            img = await fstore.put_bytes(png, kind="image")
            doc = await fstore.put_bytes(b"col1,col2\n1,2\n", kind="file", filename="data.csv")

            app = await create_app(
                pool=pool,  # type: ignore[arg-type]
                provider_mgr=SimpleNamespace(),  # type: ignore[arg-type]
                memory_store=None,
                file_store=fstore,
            )
            async with TestClient(TestServer(app)) as client:
                with patch("sophos.api.middleware.settings.webui_password", "secret"):
                    unauth = await client.get(f"/api/files/{img.id}")
                    self.assertEqual(unauth.status, 401)

                with patch("sophos.api.middleware.settings.webui_password", ""):
                    resp = await client.get(f"/api/files/{img.id}")
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers["Content-Type"], "image/png")
                    self.assertEqual(resp.headers["X-Content-Type-Options"], "nosniff")
                    self.assertEqual(resp.headers["Content-Security-Policy"], "sandbox")
                    self.assertNotIn("Content-Disposition", resp.headers)
                    self.assertEqual(await resp.read(), png)

                    doc_resp = await client.get(f"/api/files/{doc.id}")
                    self.assertEqual(doc_resp.status, 200)
                    self.assertEqual(doc_resp.headers["Content-Disposition"], "attachment")

                    missing = await client.get("/api/files/99999")
                    self.assertEqual(missing.status, 404)

                    stats_resp = await client.get("/api/storage/stats")
                    self.assertEqual(stats_resp.status, 200)
                    stats = await stats_resp.json()
                    self.assertEqual(stats["stored_count"], 2)
                    self.assertIn("max_bytes", stats["cache"])

                    list_resp = await client.get("/api/files")
                    self.assertEqual(list_resp.status, 200)
                    self.assertEqual(len((await list_resp.json())["items"]), 2)

                    clean_resp = await client.post("/api/storage/cleanup")
                    self.assertEqual(clean_resp.status, 200)
                    cleaned = await clean_resp.json()
                    self.assertIn("disk_sweep", cleaned["result"])


if __name__ == "__main__":
    unittest.main()
