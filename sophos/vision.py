"""图片识别模块 — 渐进式图片描述（ε-greedy 衰减）。

流水线：
  规范化图片段 → 下载 → 感知哈希 → 缓存查询
    ├─ 探索 → VLM(图片 + 聊天上下文 + 上次描述) → 更新缓存
    └─ 利用 → 直接用缓存描述
  → 返回 {hash, description} 列表
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
import random
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

import aiohttp
import asyncpg

from sophos import observability, prompts, runtime_config
from sophos.config import settings
from sophos.llm.provider import CachePlan, LLMProvider, ProviderRequestOptions

if TYPE_CHECKING:
    from sophos.file_store import FileStore
    from sophos.llm.embedding import EmbeddingProvider
    from sophos.message_store import MessageStore
    from sophos.stickers import StickerStore

logger = logging.getLogger(__name__)

FirstTokenCallback = Callable[[], Awaitable[None]]


class VisionGenerationTimeoutError(TimeoutError):
    """VLM 在总生成时限内没有完成响应。"""


# ── 图片下载 ──────────────────────────────────────────────


async def fetch_image(url: str, session: aiohttp.ClientSession) -> tuple[bytes, str] | None:
    """下载图片，返回 (bytes, mime_type) 或 None。"""
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as resp:
            if resp.status != 200:
                logger.warning("Image fetch failed: %s -> %d", url, resp.status)
                return None
            mime = resp.content_type or "image/png"
            data = await resp.read()
            return data, mime
    except Exception:
        logger.exception("Image fetch error: %s", url)
        return None


# ── 感知哈希 ──────────────────────────────────────────────


async def compute_hash(image_data: bytes) -> str | None:
    """计算感知哈希（CPU 密集，在 executor 中运行）。"""
    loop = asyncio.get_running_loop()
    try:

        def _hash() -> str:
            import imagehash
            from PIL import Image

            img = Image.open(io.BytesIO(image_data))
            return str(imagehash.average_hash(img, hash_size=settings.vision_hash_size))

        return await loop.run_in_executor(None, _hash)
    except Exception:
        logger.exception("Image hash computation failed")
        return None


# ── GIF 帧采样 → 网格图 ──────────────────────────────────


async def maybe_gif_to_grid(image_data: bytes, mime_type: str) -> tuple[bytes, str]:
    """如果是多帧 GIF，抽帧拼网格；否则原样返回。

    返回 (image_bytes, mime_type)。网格图输出为 PNG。
    """
    if mime_type != "image/gif":
        return image_data, mime_type

    loop = asyncio.get_running_loop()

    def _process() -> tuple[bytes, str]:
        from PIL import Image

        img = Image.open(io.BytesIO(image_data))
        n_frames = getattr(img, "n_frames", 1)
        if n_frames <= 2:
            # 静态 GIF 或只有 2 帧，直接转 PNG
            img.seek(0)
            buf = io.BytesIO()
            img.convert("RGBA").save(buf, format="PNG")
            return buf.getvalue(), "image/png"

        # 均匀抽取关键帧（最多 16 帧）
        max_frames = min(16, n_frames)
        indices = [round(i * (n_frames - 1) / (max_frames - 1)) for i in range(max_frames)]
        frames: list[Image.Image] = []
        for idx in indices:
            img.seek(idx)
            frames.append(img.convert("RGBA").copy())

        # 拼网格：4×4
        cols = 4
        rows = (len(frames) + cols - 1) // cols
        fw, fh = frames[0].size
        grid = Image.new("RGBA", (fw * cols, fh * rows), (0, 0, 0, 0))
        for i, frame in enumerate(frames):
            # 统一尺寸（GIF 帧可能大小不一）
            if frame.size != (fw, fh):
                frame = frame.resize((fw, fh), Image.LANCZOS)
            grid.paste(frame, ((i % cols) * fw, (i // cols) * fh))

        buf = io.BytesIO()
        grid.convert("RGB").save(buf, format="PNG")
        return buf.getvalue(), "image/png"

    return await loop.run_in_executor(None, _process)


# ── ε-greedy 决策 ─────────────────────────────────────────


def should_explore(entry: dict[str, Any]) -> bool:
    """决定是否调用 VLM（探索）还是用缓存（利用）。"""
    if entry.get("pending_correction"):
        return True  # 有待消费的用户纠正，强制探索
    if not entry.get("description"):
        return True  # 无描述，必须探索
    hit_count = entry.get("hit_count", 0)
    epsilon = max(
        settings.vision_epsilon_min,
        settings.vision_epsilon_init * (settings.vision_epsilon_decay**hit_count),
    )
    return random.random() < epsilon


# ── VLM 调用 ──────────────────────────────────────────────


async def describe_image(
    provider: LLMProvider,
    image_data: bytes,
    mime_type: str = "image/png",
    *,
    context_messages: list[dict[str, Any]] | None = None,
    prev_description: str = "",
    correction_hint: str = "",
    conversation_id: int | None = None,
    on_first_token: FirstTokenCallback | None = None,
) -> str:
    """调用 VLM 描述图片。返回描述文本。"""
    data_uri = f"data:{mime_type};base64,{base64.b64encode(image_data).decode()}"

    # system 始终固定为静态图片描述指令，复核上下文后置到图片所在 user 消息以保护前缀缓存
    system_text = prompts.get("vision.describe")

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_text},
    ]
    if context_messages:
        for msg in context_messages:
            messages.append({"role": msg.get("role", "user"), "content": msg.get("content", "")})

    checkpoints = (len(messages) - 1,) if context_messages else ()
    user_parts: list[dict[str, Any]] = [
        {"type": "image_url", "image_url": {"url": data_uri}},
    ]
    if prev_description:
        refine_text = prompts.render("vision.refine", {"prev_description": prev_description}).text
        if correction_hint:
            refine_text += f"\n用户指出：{correction_hint}"
        user_parts.append({"type": "text", "text": refine_text})

    messages.append({"role": "user", "content": user_parts})
    cache_key = f"vision:{conversation_id}" if conversation_id is not None else "vision:global"
    request_options = ProviderRequestOptions(
        cache=CachePlan(key=cache_key, message_checkpoints=checkpoints),
    )

    try:
        response = await asyncio.wait_for(
            observability.chat(
                provider,
                messages,
                slot="vision",
                tools=None,
                temperature=0.3,
                max_tokens=runtime_config.get("vision_max_tokens"),
                on_first_token=on_first_token,
                request_options=request_options,
            ),
            timeout=runtime_config.get("vision_generation_timeout"),
        )
    except TimeoutError as exc:
        raise VisionGenerationTimeoutError(
            f"VLM generation timed out after {runtime_config.get("vision_generation_timeout"):.1f}s",
        ) from exc

    content = response["message"].get("content", "") or ""
    if not content.strip():
        raise RuntimeError("VLM returned an empty description")
    return content


# ── 缓存操作 ──────────────────────────────────────────────


async def get_or_create_cache_entry(pool: asyncpg.Pool, hash_str: str) -> dict[str, Any]:
    """获取或创建缓存条目。"""
    row = await pool.fetchrow("SELECT * FROM image_cache WHERE hash = $1", hash_str)
    if row:
        return dict(row)
    await pool.execute(
        "INSERT INTO image_cache (hash) VALUES ($1) ON CONFLICT DO NOTHING",
        hash_str,
    )
    row = await pool.fetchrow("SELECT * FROM image_cache WHERE hash = $1", hash_str)
    return dict(row)  # type: ignore[arg-type]


async def update_cache_after_explore(
    pool: asyncpg.Pool,
    hash_str: str,
    description: str,
) -> None:
    """探索后更新缓存：写入描述，清除纠正标志，递增 hit_count。"""
    await pool.execute(
        """
        UPDATE image_cache
        SET description = $2, hit_count = hit_count + 1,
            pending_correction = false, correction_hint = NULL,
            last_seen = now()
        WHERE hash = $1
        """,
        hash_str,
        description,
    )


async def bump_hit_count(pool: asyncpg.Pool, hash_str: str) -> None:
    """利用路径：仅递增 hit_count。"""
    await pool.execute(
        "UPDATE image_cache SET hit_count = hit_count + 1, last_seen = now() WHERE hash = $1",
        hash_str,
    )


# ── 单张图片完整流水线 ────────────────────────────────────


async def describe_loaded_image(
    image_data: bytes,
    mime_type: str,
    phash: str,
    *,
    file_id: int | None = None,
    pool: asyncpg.Pool,
    vision_provider: LLMProvider | None,
    context_messages: list[dict[str, Any]] | None = None,
    conversation_id: int | None = None,
    on_first_token: FirstTokenCallback | None = None,
    attempts: int = 1,
) -> dict[str, Any]:
    """对已下载并算好 phash 的图片执行缓存查询 → 探索/利用。"""
    entry = await get_or_create_cache_entry(pool, phash)

    if vision_provider is not None and should_explore(entry):
        vlm_data, vlm_mime = await maybe_gif_to_grid(image_data, mime_type)
        description = ""
        error: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                description = await describe_image(
                    vision_provider,
                    vlm_data,
                    vlm_mime,
                    context_messages=context_messages,
                    prev_description=entry.get("description", ""),
                    correction_hint=entry.get("correction_hint", "") or "",
                    conversation_id=conversation_id,
                    on_first_token=on_first_token,
                )
                break
            except Exception as exc:
                error = exc
                logger.warning("VLM call failed for hash=%s (attempt %d/%d): %s", phash, attempt, attempts, exc)
        if description:
            await update_cache_after_explore(pool, phash, description)
            logger.info("VLM explored image hash=%s: %s", phash, description[:200])
        else:
            exc = error or RuntimeError("VLM returned an empty description")
            description = entry.get("description", "")
            await bump_hit_count(pool, phash)
            if not description:
                result: dict[str, Any] = {
                    "hash": phash,
                    "status": "failed",
                    "error": str(exc) or type(exc).__name__,
                }
                if file_id is not None:
                    result["file_id"] = file_id
                return result
    else:
        description = entry.get("description", "")
        await bump_hit_count(pool, phash)
        if description:
            logger.debug("Cache hit for hash=%s (hit_count=%d)", phash, entry.get("hit_count", 0) + 1)

    if not description:
        result = {
            "hash": phash,
            "status": "failed",
            "error": "视觉模型未配置或没有可用的缓存描述",
        }
        if file_id is not None:
            result["file_id"] = file_id
        return result
    result = {"hash": phash, "description": description, "status": "completed"}
    if file_id is not None:
        result["file_id"] = file_id
    return result


async def process_image_segment(
    url: str,
    *,
    pool: asyncpg.Pool,
    session: aiohttp.ClientSession,
    vision_provider: LLMProvider | None,
    context_messages: list[dict[str, Any]] | None = None,
    conversation_id: int | None = None,
    on_first_token: FirstTokenCallback | None = None,
    attempts: int = 1,
) -> dict[str, Any] | None:
    """处理单张图片：下载 → 哈希 → 缓存查询 → 探索/利用。

    返回 {"hash": "...", "description": "..."} 或失败结构。
    """
    result = await fetch_image(url, session)
    if result is None:
        return {"status": "failed", "error": "图片下载失败"}
    image_data, mime_type = result

    hash_str = await compute_hash(image_data)
    if hash_str is None:
        return {"status": "failed", "error": "图片哈希计算失败"}

    return await describe_loaded_image(
        image_data,
        mime_type,
        hash_str,
        pool=pool,
        vision_provider=vision_provider,
        context_messages=context_messages,
        conversation_id=conversation_id,
        on_first_token=on_first_token,
        attempts=attempts,
    )


# ── 批量处理消息中的所有图片 ──────────────────────────────


async def process_message_images(
    segments: list[dict[str, Any]],
    *,
    pool: asyncpg.Pool,
    session: aiohttp.ClientSession,
    vision_provider: LLMProvider | None,
    context_messages: list[dict[str, Any]] | None = None,
    conversation_id: int | None = None,
    on_first_token: FirstTokenCallback | None = None,
    attempts: int = 1,
    file_store: FileStore | None = None,
    message_id: int | None = None,
    store: MessageStore | None = None,
    sticker_store: StickerStore | None = None,
    sender_identity_id: int | None = None,
    embedding_provider: EmbeddingProvider | None = None,
) -> list[dict[str, Any]]:
    """处理消息中所有图片段，返回 [{file_id?, hash, description, status}, ...]。"""
    image_entries = [
        (idx, seg["data"])
        for idx, seg in enumerate(segments)
        if seg.get("type") == "image" and seg.get("data", {}).get("url")
    ]
    if not image_entries:
        return []

    async def _handle_one(seg_index: int, seg_data: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
        url = str(seg_data["url"])
        if file_store is None:
            info = await process_image_segment(
                url,
                pool=pool,
                session=session,
                vision_provider=vision_provider,
                context_messages=context_messages,
                conversation_id=conversation_id,
                on_first_token=on_first_token,
                attempts=attempts,
            )
            return info or {"status": "failed", "error": "图片处理失败"}, None

        try:
            stored, image_data = await file_store.download_with_bytes(
                url,
                kind="image",
                md5_hint=seg_data.get("content_md5"),
                persist=False,
                session=session,
            )
        except Exception as exc:
            logger.warning("Image download/register failed for url=%s: %s", url, exc)
            return {"status": "failed", "error": str(exc) or "图片下载失败"}, None

        attachment_row = {
            "segment_index": seg_index,
            "kind": "image",
            "mime_type": stored.mime_type,
            "source_url": url,
            "file_id": stored.id,
        }
        if not stored.phash:
            return {"file_id": stored.id, "status": "failed", "error": "图片哈希计算失败"}, attachment_row

        info = await describe_loaded_image(
            image_data,
            stored.mime_type,
            stored.phash,
            file_id=stored.id,
            pool=pool,
            vision_provider=vision_provider,
            context_messages=context_messages,
            conversation_id=conversation_id,
            on_first_token=on_first_token,
            attempts=attempts,
        )
        if sticker_store is not None and seg_data.get("is_sticker") and conversation_id is not None:
            try:
                sticker = await sticker_store.observe_inbound(
                    stored=stored,
                    image_bytes=image_data,
                    conversation_id=conversation_id,
                    sender_identity_id=sender_identity_id,
                    message_id=message_id,
                    vision_provider=vision_provider,
                    embedding_provider=embedding_provider,
                    description_hint=str(info.get("description") or ""),
                )
                if sticker is not None and sticker.status == "active":
                    info["sticker_id"] = sticker.id
                    if sticker.usage and not info.get("description"):
                        info["description"] = sticker.usage
            except Exception:
                logger.warning("Sticker observation failed for file_id=%s", stored.id, exc_info=True)
        return info, attachment_row

    results = await asyncio.gather(
        *(_handle_one(idx, data) for idx, data in image_entries),
        return_exceptions=True,
    )

    image_infos: list[dict[str, Any]] = []
    attachments_to_save: list[dict[str, Any]] = []
    for r in results:
        if isinstance(r, tuple):
            info, att = r
            image_infos.append(info)
            if att is not None:
                attachments_to_save.append(att)
        elif isinstance(r, Exception):
            logger.warning("Image processing failed: %s", r)
            image_infos.append({"status": "failed", "error": str(r) or type(r).__name__})

    if message_id is not None and store is not None and attachments_to_save:
        try:
            await store.save_attachments(message_id, attachments_to_save)
        except Exception:
            logger.exception("Failed to persist attachments for message_id=%s", message_id)

    return image_infos
