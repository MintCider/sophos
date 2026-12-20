import base64
import io
import tempfile
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from sophos.api import create_app
from sophos.file_store import FileStore, StoredFile
from sophos.media_prep import ensure_min_image_area, prepare_mask_image, prepare_reference_images
from sophos.tools.image_assets import DeleteImageAssetTool, ListImageAssetsTool, SaveImageAssetTool
from sophos.tools.image_gen import (
    ImageGenerationTool,
    _generate_and_send,
    _sync_slot_cache,
    add_image_slot,
    format_image_binding,
    persist_image_config,
)
from sophos.tools.vision import CorrectImageDescriptionTool
from sophos.tools.web import ViewImageTool
from tests.test_file_store import _FakeFilePool, _make_png


def _make_gif() -> bytes:
    buf = io.BytesIO()
    f1 = Image.new("RGB", (20, 20), (255, 0, 0))
    f2 = Image.new("RGB", (20, 20), (0, 255, 0))
    f1.save(buf, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return buf.getvalue()


def _make_mask(size: tuple[int, int] = (16, 16), *, transparent: bool = True) -> bytes:
    img = Image.new("RGBA", size, (0, 0, 0, 255))
    if transparent:
        for x in range(4, 12):
            for y in range(4, 12):
                img.putpixel((x, y), (0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _make_opaque_rgb_png(size: tuple[int, int] = (16, 16)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, (255, 255, 255)).save(buf, format="PNG")
    return buf.getvalue()


class MediaPrepTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.pool = _FakeFilePool()
        self.store = FileStore(self.pool, data_dir=self._tmp.name, min_free_bytes=0)  # type: ignore[arg-type]

    def tearDown(self) -> None:
        self._tmp.cleanup()

    async def test_gif_reference_converted_to_static_image(self) -> None:
        gif_file = await self.store.put_bytes(_make_gif(), kind="image")
        prepared = await prepare_reference_images(self.store, [gif_file.id])
        self.assertEqual(len(prepared), 1)
        self.assertIn(prepared[0].mime_type, {"image/png", "image/jpeg"})
        self.assertEqual((prepared[0].width, prepared[0].height), (20, 20))

    async def test_mask_validation_and_dimension_alignment(self) -> None:
        bad_rgb = await self.store.put_bytes(_make_opaque_rgb_png(), kind="image")
        with self.assertRaisesRegex(ValueError, "Alpha"):
            await prepare_mask_image(self.store, bad_rgb.id, target_size=(32, 24))

        opaque_rgba = await self.store.put_bytes(_make_mask(transparent=False), kind="image")
        with self.assertRaisesRegex(ValueError, "透明区域"):
            await prepare_mask_image(self.store, opaque_rgba.id, target_size=(32, 24))

        valid_mask = await self.store.put_bytes(_make_mask((16, 16), transparent=True), kind="image")
        aligned = await prepare_mask_image(self.store, valid_mask.id, target_size=(32, 24))
        self.assertEqual((aligned.width, aligned.height), (32, 24))
        self.assertEqual(aligned.mime_type, "image/png")

        binary = await prepare_mask_image(self.store, valid_mask.id, target_size=(16, 16), binary=True)
        self.assertEqual(binary.mime_type, "image/png")
        with Image.open(io.BytesIO(binary.data)) as img:
            self.assertEqual(img.mode, "RGB")
            self.assertEqual(img.getpixel((0, 0)), (0, 0, 0))
            self.assertEqual(img.getpixel((8, 8)), (255, 255, 255))

        small_ref = (await prepare_reference_images(self.store, [bad_rgb.id]))[0]
        upscaled = await ensure_min_image_area(small_ref, min_area=512 * 512)
        self.assertGreaterEqual(upscaled.width * upscaled.height, 512 * 512)
        self.assertIs(await ensure_min_image_area(upscaled, min_area=512 * 512), upscaled)


class AdvancedImageGenTests(unittest.IsolatedAsyncioTestCase):
    async def test_rejects_mask_without_base_and_rejects_imagen_with_refs(self) -> None:
        pool = AsyncMock()
        tool = ImageGenerationTool()

        err1 = await tool.execute({"prompt": "edit", "mask_file_id": 5}, {"pool": pool, "conversation_id": 1})
        self.assertIn("error", err1)
        self.assertIn("底图", err1["error"])

        pool.fetchrow.return_value = {
            "provider_alias": "google",
            "model_name": "imagen-3.0-generate-002",
            "api_type": "gemini",
            "send_as": "image_url",
            "config": {},
        }
        err2 = await tool.execute(
            {"prompt": "edit", "reference_file_ids": [1]},
            {"pool": pool, "conversation_id": 1},
        )
        self.assertIn("error", err2)
        self.assertIn("Imagen", err2["error"])

    async def test_openai_edits_multipart_and_gemini_content_multimodal(self) -> None:
        out_png = _make_png((10, 200, 100, 255))
        out_b64 = base64.b64encode(out_png).decode("ascii")
        received_openai: dict = {}
        received_gemini: dict = {}

        async def openai_edits_handler(request: web.Request) -> web.Response:
            reader = await request.multipart()
            fields: list[tuple[str, str]] = []
            while True:
                part = await reader.next()
                if part is None:
                    break
                name = part.name or ""
                if name in {"image", "image[]", "mask"}:
                    data = await part.read(decode=False)
                    fields.append((name, f"bytes:{len(data)}:{part.headers.get('Content-Type')}"))
                else:
                    fields.append((name, await part.text()))
            received_openai["fields"] = fields
            return web.json_response({"data": [{"b64_json": out_b64}]})

        async def gemini_content_handler(request: web.Request) -> web.Response:
            received_gemini["body"] = await request.json()
            return web.json_response(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"text": "done"},
                                    {"inlineData": {"mimeType": "image/png", "data": out_b64}},
                                ]
                            }
                        }
                    ]
                }
            )

        app = web.Application()
        app.router.add_post("/v1/images/edits", openai_edits_handler)
        app.router.add_post("/v1beta/models/gemini-2.5-flash-image:generateContent", gemini_content_handler)

        with tempfile.TemporaryDirectory() as tmp:
            pool = _FakeFilePool()
            fstore = FileStore(pool, data_dir=tmp, min_free_bytes=0)  # type: ignore[arg-type]
            ref1 = await fstore.put_bytes(_make_png((200, 10, 10, 255), (32, 24)), kind="image")
            ref2 = await fstore.put_bytes(_make_png((10, 10, 200, 255), (32, 24)), kind="image")
            mask = await fstore.put_bytes(_make_mask((16, 16), transparent=True), kind="image")
            prep_refs = await prepare_reference_images(fstore, [ref1.id, ref2.id])
            prep_mask = await prepare_mask_image(fstore, mask.id, target_size=(32, 24))

            async with TestServer(app) as server:
                tool = ImageGenerationTool()
                url, b64 = await tool._call_openai(
                    f"http://127.0.0.1:{server.port}/v1",
                    "sk-test",
                    "gpt-image-1",
                    "fuse them",
                    background="transparent",
                    prepared_refs=prep_refs,
                    prepared_mask=prep_mask,
                )
                self.assertIsNone(url)
                self.assertEqual(b64, out_b64)
                field_names = [k for k, _ in received_openai["fields"]]
                self.assertEqual(field_names.count("image[]"), 2)
                self.assertEqual(field_names.count("mask"), 1)
                self.assertIn(("background", "transparent"), received_openai["fields"])

                g_url, g_b64 = await tool._call_gemini(
                    f"http://127.0.0.1:{server.port}/v1beta",
                    "g-key",
                    "gemini-2.5-flash-image",
                    "swap hat",
                    size="2048x1152",
                    background="transparent",
                    prepared_refs=prep_refs,
                    prepared_mask=prep_mask,
                )
                self.assertIsNone(g_url)
                self.assertEqual(g_b64, out_b64)
                g_body = received_gemini["body"]
                parts = g_body["contents"][0]["parts"]
                self.assertEqual(sum("inlineData" in p for p in parts), 3)
                self.assertIn("inpainting mask", parts[-1]["text"])
                self.assertEqual(g_body["generationConfig"]["responseModalities"], ["TEXT", "IMAGE"])
                self.assertEqual(
                    g_body["generationConfig"]["imageConfig"],
                    {"aspectRatio": "16:9", "imageSize": "2K"},
                )

    async def test_gemini_nano_banana_3_config_binary_mask_and_skips_thought_parts(self) -> None:
        draft_b64 = base64.b64encode(_make_png((255, 0, 0, 255))).decode("ascii")
        svg_b64 = base64.b64encode(b"<svg></svg>").decode("ascii")
        final_b64 = base64.b64encode(_make_png((0, 255, 0, 255))).decode("ascii")
        received: dict = {}

        async def banana3_handler(request: web.Request) -> web.Response:
            received["body"] = await request.json()
            return web.json_response(
                {
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"thought": True, "inlineData": {"mimeType": "image/png", "data": draft_b64}},
                                    {"inlineData": {"mimeType": "image/svg+xml", "data": svg_b64}},
                                    {"inlineData": {"mimeType": "image/png", "data": final_b64}},
                                ]
                            }
                        }
                    ]
                }
            )

        app = web.Application()
        app.router.add_post("/v1beta1/models/gemini-nano-banana-3:generateContent", banana3_handler)

        with tempfile.TemporaryDirectory() as tmp:
            pool = _FakeFilePool()
            fstore = FileStore(pool, data_dir=tmp, min_free_bytes=0)  # type: ignore[arg-type]
            ref = await fstore.put_bytes(_make_png((200, 10, 10, 255), (32, 24)), kind="image")
            style_ref = await fstore.put_bytes(_make_png((10, 10, 200, 255), (32, 24)), kind="image")
            mask = await fstore.put_bytes(_make_mask((16, 16), transparent=True), kind="image")
            prep_refs = await prepare_reference_images(fstore, [ref.id, style_ref.id], max_count=14)
            prep_mask = await prepare_mask_image(fstore, mask.id, target_size=(32, 24), binary=True)

            async with TestServer(app) as server:
                tool = ImageGenerationTool()
                url, b64 = await tool._call_gemini(
                    f"http://127.0.0.1:{server.port}/v1beta1",
                    "g-key",
                    "gemini-nano-banana-3",
                    "replace mug",
                    size="8K",
                    fmt="jpeg",
                    quality="high",
                    aspect_ratio="16:9",
                    background="transparent",
                    prepared_refs=prep_refs,
                    prepared_mask=prep_mask,
                )
                self.assertIsNone(url)
                self.assertEqual(b64, final_b64)
                body = received["body"]
                self.assertEqual(
                    body["generationConfig"]["imageConfig"],
                    {
                        "aspectRatio": "16:9",
                        "imageSize": "8K",
                        "background": "TRANSPARENT",
                        "imageOutputOptions": {"mimeType": "image/png"},
                    },
                )
                self.assertEqual(
                    body["generationConfig"]["thinkingConfig"],
                    {"thinkingLevel": "HIGH"},
                )
                parts = body["contents"][0]["parts"]
                self.assertEqual(parts[0]["imageMetadata"], {"referenceType": "BASE_IMAGE"})
                self.assertNotIn("imageMetadata", parts[1])
                self.assertEqual(parts[2]["imageMetadata"], {"referenceType": "MASK"})
                self.assertEqual(parts[-1]["text"], "replace mug")

    async def test_deliver_false_stores_without_sending_message(self) -> None:
        png = _make_png()
        b64 = base64.b64encode(png).decode("ascii")
        stored = StoredFile(
            id=88,
            sha256=b"z" * 32,
            md5=b"m" * 16,
            size_bytes=len(png),
            kind="image",
            mime_type="image/png",
            width=32,
            height=24,
            frame_count=1,
            has_alpha=True,
            phash="draftphash",
            stored=True,
        )
        file_store = SimpleNamespace(put_bytes=AsyncMock(return_value=stored))
        message_service = SimpleNamespace(send_message=AsyncMock())
        store = SimpleNamespace(update_image_metadata=AsyncMock())
        pool = AsyncMock()

        with patch("sophos.tools.image_gen.ImageGenerationTool._call_openai", AsyncMock(return_value=(None, b64))):
            await _generate_and_send(
                task_id="img_draft",
                base_url="https://api.example/v1",
                api_key="k",
                model_name="gpt-image-1",
                api_type="openai",
                prompt="draft sticker",
                callback_text="ignored when deliver=false",
                request_timeout=60,
                size="auto",
                fmt="png",
                quality="auto",
                deliver=False,
                context={
                    "pool": pool,
                    "store": store,
                    "message_service": message_service,
                    "file_store": file_store,
                    "conversation_id": 20,
                },
            )

        file_store.put_bytes.assert_awaited_once_with(png, kind="image")
        message_service.send_message.assert_not_awaited()
        update_args = pool.execute.await_args.args
        self.assertEqual(update_args[1], "img_draft")
        self.assertEqual(update_args[2], "completed")
        self.assertEqual(update_args[3], 88)
        self.assertIsNone(update_args[4])


class ImageAssetToolsAndRoutesTests(unittest.IsolatedAsyncioTestCase):
    async def test_asset_tools_and_view_image_file_id(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fpool = _FakeFilePool()
            fstore = FileStore(fpool, data_dir=tmp, min_free_bytes=0)  # type: ignore[arg-type]
            png = _make_png()
            img = await fstore.put_bytes(png, kind="image")

            now = datetime.now(tz=UTC)
            db_pool = AsyncMock()
            asset_row = {
                "id": 1,
                "slug": "self_main",
                "kind": "persona",
                "title": "自设主图",
                "description": "蓝发猫耳少女",
                "file_id": img.id,
                "scope_type": "global",
                "scope_id": 0,
                "created_at": now,
                "updated_at": now,
            }
            db_pool.fetchrow.return_value = asset_row
            db_pool.fetch.return_value = [asset_row]
            db_pool.execute.return_value = "DELETE 1"

            saved = await SaveImageAssetTool().execute(
                {"file_id": img.id, "slug": "Self_Main", "kind": "persona", "title": "自设主图"},
                {"pool": db_pool, "file_store": fstore, "conversation_id": 20},
            )
            self.assertEqual(saved["status"], "ok")
            self.assertEqual(saved["asset"]["slug"], "self_main")

            listed = await ListImageAssetsTool().execute(
                {"kind": "persona"},
                {"pool": db_pool, "conversation_id": 20},
            )
            self.assertEqual(listed["count"], 1)
            self.assertEqual(listed["assets"][0]["file_id"], img.id)

            deleted = await DeleteImageAssetTool().execute({"slug": "self_main"}, {"pool": db_pool})
            self.assertEqual(deleted["status"], "ok")

            with patch("sophos.vision.describe_image", AsyncMock(return_value="一张蓝色测试图")):
                viewed = await ViewImageTool().execute(
                    {"file_id": img.id},
                    {"vision_provider": object(), "file_store": fstore},
                )
            self.assertEqual(viewed, {"description": "一张蓝色测试图", "file_id": img.id})

    async def test_image_assets_api_multipart_upload(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fpool = _FakeFilePool()
            fstore = FileStore(fpool, data_dir=tmp, min_free_bytes=0)  # type: ignore[arg-type]
            now = datetime.now(tz=UTC)
            assets: dict[int, dict] = {}

            async def fake_fetchrow(sql: str, *args):
                q = " ".join(sql.split())
                if q.startswith("INSERT INTO image_assets"):
                    slug, kind, title, desc, fid, stype, sid = args
                    row = {
                        "id": 1,
                        "slug": slug,
                        "kind": kind,
                        "title": title,
                        "description": desc,
                        "file_id": fid,
                        "scope_type": stype,
                        "scope_id": sid,
                        "created_at": now,
                        "updated_at": now,
                    }
                    assets[1] = row
                    return row
                return await fpool.fetchrow(sql, *args)

            async def fake_fetch(sql: str, *args):
                if "FROM image_assets" in sql:
                    return list(assets.values())
                return await fpool.fetch(sql, *args)

            async def fake_execute(sql: str, *args):
                if "DELETE FROM image_assets" in sql:
                    return "DELETE 1" if assets.pop(int(args[0]), None) else "DELETE 0"
                return await fpool.execute(sql, *args)

            api_pool = SimpleNamespace(
                fetchrow=fake_fetchrow,
                fetch=fake_fetch,
                fetchval=fpool.fetchval,
                execute=fake_execute,
            )
            app = await create_app(
                pool=api_pool,  # type: ignore[arg-type]
                provider_mgr=SimpleNamespace(),  # type: ignore[arg-type]
                memory_store=None,
                file_store=fstore,
            )
            async with TestClient(TestServer(app)) as client:
                with patch("sophos.api.middleware.settings.webui_password", ""):
                    form = FormData()
                    form.add_field("slug", "style_ink")
                    form.add_field("kind", "style")
                    form.add_field("title", "水墨风")
                    form.add_field("file", _make_png(), filename="ink.png", content_type="image/png")

                    create_resp = await client.post("/api/image-assets", data=form)
                    self.assertEqual(create_resp.status, 201)
                    created = (await create_resp.json())["asset"]
                    self.assertEqual(created["slug"], "style_ink")
                    self.assertEqual(created["kind"], "style")

                    list_resp = await client.get("/api/image-assets?kind=style")
                    self.assertEqual(list_resp.status, 200)
                    self.assertEqual(len((await list_resp.json())["items"]), 1)

                    del_resp = await client.delete(f"/api/image-assets/{created['id']}")
                    self.assertEqual(del_resp.status, 200)


class MultiSlotImageGenTests(unittest.IsolatedAsyncioTestCase):
    def tearDown(self) -> None:
        _sync_slot_cache([], None)

    async def test_multi_slot_schema_and_routing(self) -> None:
        slots = [
            {
                "name": "gpt",
                "provider_alias": "OpenLux",
                "model_name": "gpt-image-2.6-sunburst",
                "api_type": "openai",
                "request_timeout": 600,
                "description": "排版精准、局部改图稳",
            },
            {
                "name": "banana",
                "provider_alias": "OpenLux",
                "model_name": "gemini-nano-banana-2.1",
                "api_type": "gemini",
                "request_timeout": 600,
                "description": "光影质感强、支持4K与多图融合",
            },
        ]
        _sync_slot_cache(slots, "gpt")
        tool = ImageGenerationTool()
        slot_param = tool.parameters["properties"]["slot"]
        self.assertEqual(slot_param["enum"], ["gpt", "banana"])
        self.assertIn("排版精准", slot_param["description"])
        self.assertIn("光影质感强", slot_param["description"])

        pool = AsyncMock()
        pool.fetchrow.side_effect = [
            {
                "name": "generate_image",
                "display_name": "图像生成",
                "description": "desc",
                "provider_alias": "OpenLux",
                "model_name": "gpt-image-2.6-sunburst",
                "api_type": "openai",
                "send_as": "image_url",
                "config": {"request_timeout": 600, "default_slot": "gpt", "slots": slots},
                "enabled": True,
            },
            {
                "base_urls": {
                    "openai": "https://api.openlux.ai/v1",
                    "gemini": "https://api.openlux.ai/v1beta",
                },
                "api_key": "k",
            },
        ]
        captured: dict = {}

        async def fake_gen(**kwargs):
            captured.update(kwargs)

        with (
            patch("sophos.tools.image_gen._generate_and_send", fake_gen),
            patch("sophos.tools.image_gen._register_generation_task", AsyncMock(return_value="img_slot1")),
        ):
            res = await tool.execute({"prompt": "cat", "slot": "banana"}, {"pool": pool, "conversation_id": 1})
            await __import__("asyncio").sleep(0)

        self.assertEqual(res["slot"], "banana")
        self.assertEqual(res["model"], "gemini-nano-banana-2.1")
        self.assertEqual(captured["api_type"], "gemini")
        self.assertEqual(captured["model_name"], "gemini-nano-banana-2.1")

        # Unknown slot returns clear error
        pool.fetchrow.side_effect = [
            {
                "name": "generate_image",
                "display_name": "图像生成",
                "description": "desc",
                "provider_alias": "OpenLux",
                "model_name": "gpt-image-2.6-sunburst",
                "api_type": "openai",
                "send_as": "image_url",
                "config": {"request_timeout": 600, "default_slot": "gpt", "slots": slots},
                "enabled": True,
            }
        ]
        err = await tool.execute({"prompt": "cat", "slot": "nope"}, {"pool": pool, "conversation_id": 1})
        self.assertIn("未知绘图槽位", err["error"])

    async def test_add_slot_and_format_binding(self) -> None:
        pool = AsyncMock()
        pool.fetchrow.side_effect = [
            {"alias": "OpenLux", "base_urls": {"gemini": "https://api.openlux.ai/v1beta"}},
            {
                "name": "generate_image",
                "display_name": "图像生成",
                "description": "desc",
                "provider_alias": "OpenLux",
                "model_name": "gpt-image-2.6-sunburst",
                "api_type": "openai",
                "send_as": "image_url",
                "config": {"request_timeout": 600},
                "enabled": True,
            },
            {
                "name": "generate_image",
                "display_name": "图像生成",
                "description": "desc",
                "provider_alias": "OpenLux",
                "model_name": "gpt-image-2.6-sunburst",
                "api_type": "openai",
                "send_as": "image_url",
                "config": {"request_timeout": 600},
                "enabled": True,
            },
        ]
        with patch("sophos.tools.image_gen._after_image_config_change"):
            msg = await add_image_slot(
                pool,
                "banana",
                "OpenLux",
                "gemini-nano-banana-2.1",
                api_type="gemini",
                description="高分辨率多图融合",
            )
        self.assertIn("已添加生图槽位 'banana'", msg)

        formatted = format_image_binding(
            {
                "enabled": True,
                "default_slot": "gpt",
                "slots": [
                    {
                        "name": "gpt",
                        "provider_alias": "OpenLux",
                        "model_name": "gpt-image-2.6-sunburst",
                        "api_type": "openai",
                        "request_timeout": 600,
                        "description": "排版精准",
                    },
                    {
                        "name": "banana",
                        "provider_alias": "OpenLux",
                        "model_name": "gemini-nano-banana-2.1",
                        "api_type": "gemini",
                        "request_timeout": 600,
                        "description": "质感好",
                    },
                ],
            }
        )
        self.assertIn("gpt [默认]", formatted)
        self.assertIn("banana", formatted)

    def test_correct_image_description_is_output_and_actor_has_read_helpers(self) -> None:
        from sophos.agent.presets import collector_actor_workflow

        self.assertEqual(CorrectImageDescriptionTool().category, "output")
        wf = collector_actor_workflow()
        actor = next(n for n in wf.nodes if n.node_id == "actor")
        self.assertIn("list_image_assets", actor.tools.include_names)
        self.assertIn("check_image_queue", actor.tools.include_names)
        self.assertIn("view_image", actor.tools.include_names)

    async def test_persist_image_config_supports_multi_slots(self) -> None:
        pool = AsyncMock()
        pool.fetchrow.return_value = None
        with patch("sophos.tools.image_gen._after_image_config_change"):
            saved = await persist_image_config(
                pool,
                {
                    "slots": [
                        {
                            "name": "gpt",
                            "provider_alias": "OpenLux",
                            "model_name": "gpt-image-2.6-sunburst",
                            "api_type": "openai",
                            "request_timeout": 600,
                            "description": "A",
                        },
                        {
                            "name": "banana",
                            "provider_alias": "OpenLux",
                            "model_name": "gemini-nano-banana-2.1",
                            "api_type": "gemini",
                            "request_timeout": 600,
                            "description": "B",
                        },
                    ],
                    "default_slot": "gpt",
                    "enabled": True,
                },
            )
        self.assertEqual(len(saved["slots"]), 2)
        self.assertEqual(saved["provider_alias"], "OpenLux")
        self.assertEqual(saved["model_name"], "gpt-image-2.6-sunburst")


if __name__ == "__main__":
    unittest.main()
