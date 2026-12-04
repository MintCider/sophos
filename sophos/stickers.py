"""Sticker library: variant dedup, zero-waste auto-collection, annotation, and recall."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import asyncpg

from sophos import observability, prompts, runtime_config
from sophos.file_store import FileExpiredError, FileMissingError, FileStore, StoredFile
from sophos.vision import maybe_gif_to_grid

if TYPE_CHECKING:
    from sophos.llm.embedding import EmbeddingProvider
    from sophos.llm.provider import LLMProvider

logger = logging.getLogger(__name__)

PHASH_MERGE_THRESHOLD = 12
ASPECT_RATIO_TOLERANCE = 0.05
CANDIDATE_MAX_COUNT = 3000
DELETED_RETENTION_DAYS = 7
SIGHTING_RETENTION_DAYS = 90
TOP_STICKERS_LIMIT = 16
RECENT_SENT_PENALTY_MINUTES = 15

_JSON_BLOCK_RE = re.compile(r"\{[\s\S]*\}")
_WS_RE = re.compile(r"\s+")


def phash_distance(a: str | None, b: str | None) -> int:
    """Return Hamming distance between two hex perceptual hashes."""
    if not a or not b or len(a) != len(b):
        return 999
    try:
        return (int(a, 16) ^ int(b, 16)).bit_count()
    except ValueError:
        return 999


def _aspect_compatible(
    w1: int | None,
    h1: int | None,
    w2: int | None,
    h2: int | None,
) -> bool:
    if not (w1 and h1 and w2 and h2 and w1 > 0 and h1 > 0 and w2 > 0 and h2 > 0):
        return True
    r1 = w1 / h1
    r2 = w2 / h2
    return abs(r1 - r2) / max(r1, r2) < ASPECT_RATIO_TOLERANCE


def _norm_text(text: str | None) -> str:
    return _WS_RE.sub("", (text or "").strip().lower())


def sticker_embedding_text(
    usage: str = "",
    image_text: str = "",
    description: str = "",
    aliases: list[str] | tuple[str, ...] = (),
) -> str:
    """Build canonical text representation for sticker semantic embedding."""
    parts: list[str] = []
    if usage.strip():
        parts.append(f"用途：{usage.strip()}")
    if image_text.strip():
        parts.append(f"文字：{image_text.strip()}")
    clean_aliases = [a.strip() for a in aliases if a and a.strip()]
    if clean_aliases:
        parts.append(f"别名：{' / '.join(clean_aliases)}")
    if description.strip():
        parts.append(f"画面：{description.strip()}")
    return "\n".join(parts)


def parse_annotation_payload(raw: str) -> dict[str, Any]:
    """Extract structured sticker annotation JSON from VLM text output."""
    text = (raw or "").strip()
    match = _JSON_BLOCK_RE.search(text)
    if not match:
        return {}
    try:
        parsed = json.loads(match.group(0))
        return parsed if isinstance(parsed, dict) else {}
    except json.JSONDecodeError:
        return {}


@dataclass(frozen=True, slots=True)
class StickerRecord:
    id: int
    file_id: int | None
    phash: str
    animated: bool
    width: int | None
    height: int | None
    status: str
    source: str
    scope_type: str
    scope_id: int
    usage: str
    image_text: str
    description: str
    aliases: tuple[str, ...]
    send_count: int
    last_sent_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None
    deleted_at: datetime | None

    @classmethod
    def from_row(cls, row: Any) -> StickerRecord:
        return cls(
            id=int(row["id"]),
            file_id=int(row["file_id"]) if row["file_id"] is not None else None,
            phash=str(row["phash"]),
            animated=bool(row["animated"]),
            width=row["width"],
            height=row["height"],
            status=str(row["status"]),
            source=str(row["source"]),
            scope_type=str(row["scope_type"]),
            scope_id=int(row["scope_id"]),
            usage=str(row["usage"] or ""),
            image_text=str(row["image_text"] or ""),
            description=str(row["description"] or ""),
            aliases=tuple(row["aliases"] or ()),
            send_count=int(row["send_count"] or 0),
            last_sent_at=row["last_sent_at"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            deleted_at=row["deleted_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "sticker_id": self.id,
            "file_id": self.file_id,
            "phash": self.phash,
            "animated": self.animated,
            "width": self.width,
            "height": self.height,
            "status": self.status,
            "source": self.source,
            "scope_type": self.scope_type,
            "scope_id": self.scope_id,
            "usage": self.usage,
            "image_text": self.image_text,
            "description": self.description,
            "aliases": list(self.aliases),
            "send_count": self.send_count,
            "last_sent_at": self.last_sent_at.isoformat() if self.last_sent_at else None,
            "created_at": self.created_at.isoformat() if self.created_at else None,
            "updated_at": self.updated_at.isoformat() if self.updated_at else None,
            "deleted_at": self.deleted_at.isoformat() if self.deleted_at else None,
        }


class StickerStore:
    """Manages stickers, variants, sightings, promotion, VLM annotation, and recall."""

    def __init__(self, pool: asyncpg.Pool, file_store: FileStore) -> None:
        self._pool = pool
        self._file_store = file_store
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _spawn(self, coro: Any) -> None:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)

    async def get(self, sticker_id: int) -> StickerRecord | None:
        row = await self._pool.fetchrow("SELECT * FROM stickers WHERE id = $1", sticker_id)
        return StickerRecord.from_row(row) if row else None

    async def _is_embedding_migrating(self) -> bool:
        try:
            status = await self._pool.fetchval("SELECT migration_status FROM embedding_config WHERE id = 1")
            return status == "running"
        except Exception:
            return False

    async def _compute_embedding(
        self,
        embedding_provider: EmbeddingProvider | None,
        *,
        usage: str,
        image_text: str,
        description: str,
        aliases: list[str] | tuple[str, ...],
    ) -> str | None:
        if embedding_provider is None:
            return None
        text = sticker_embedding_text(usage, image_text, description, aliases)
        if not text:
            return None
        if await self._is_embedding_migrating():
            return None
        try:
            vectors = await embedding_provider.embed([text])
            if vectors:
                return str(vectors[0])
        except Exception:
            logger.warning("Failed to embed sticker text", exc_info=True)
        return None

    async def _record_variant(
        self,
        conn: asyncpg.Connection,
        *,
        sticker_id: int,
        stored: StoredFile,
    ) -> None:
        await conn.execute(
            """
            INSERT INTO sticker_variants (sha256, md5, sticker_id, phash, width, height)
            VALUES ($1, $2, $3, $4, $5, $6)
            ON CONFLICT (sha256) DO NOTHING
            """,
            stored.sha256,
            stored.md5,
            sticker_id,
            stored.phash or "",
            stored.width,
            stored.height,
        )

    async def find_matching_sticker(
        self,
        *,
        sha256: bytes,
        md5: bytes,
        phash: str | None,
        animated: bool,
        width: int | None,
        height: int | None,
        image_text: str = "",
    ) -> StickerRecord | None:
        """Match an image against existing stickers via variant hash then perceptual hash."""
        row = await self._pool.fetchrow(
            """
            SELECT s.*
            FROM sticker_variants v
            JOIN stickers s ON s.id = v.sticker_id
            WHERE v.sha256 = $1 OR v.md5 = $2
            ORDER BY (v.sha256 = $1) DESC, s.id ASC
            LIMIT 1
            """,
            sha256,
            md5,
        )
        if row is not None:
            return StickerRecord.from_row(row)

        if not phash:
            return None

        candidates = await self._pool.fetch(
            "SELECT * FROM stickers WHERE animated = $1",
            animated,
        )
        norm_in = _norm_text(image_text)
        best_row: Any = None
        best_dist = PHASH_MERGE_THRESHOLD + 1
        for cand in candidates:
            dist = phash_distance(cand["phash"], phash)
            if dist > PHASH_MERGE_THRESHOLD or dist >= best_dist:
                continue
            if not _aspect_compatible(cand["width"], cand["height"], width, height):
                continue
            cand_text = _norm_text(cand["image_text"])
            if norm_in and cand_text and norm_in != cand_text:
                continue
            best_dist = dist
            best_row = cand

        return StickerRecord.from_row(best_row) if best_row is not None else None

    async def observe_inbound(
        self,
        *,
        stored: StoredFile,
        image_bytes: bytes,
        conversation_id: int,
        sender_identity_id: int | None,
        message_id: int | None,
        vision_provider: LLMProvider | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        description_hint: str = "",
    ) -> StickerRecord | None:
        """Track an inbound sticker image (zero-waste candidate -> auto-promote when threshold met)."""
        if stored.kind != "image" or not stored.phash:
            return None

        animated = bool((stored.frame_count or 1) > 1)
        matched = await self.find_matching_sticker(
            sha256=stored.sha256,
            md5=stored.md5,
            phash=stored.phash,
            animated=animated,
            width=stored.width,
            height=stored.height,
        )

        async with self._pool.acquire() as conn, conn.transaction():
            if matched is not None:
                await self._record_variant(conn, sticker_id=matched.id, stored=stored)
                if matched.status in {"blocked", "deleted"}:
                    return matched
                sticker = matched
            else:
                row = await conn.fetchrow(
                    """
                    INSERT INTO stickers (
                        file_id, phash, animated, width, height,
                        status, source, scope_type, scope_id, description
                    )
                    VALUES ($1, $2, $3, $4, $5, 'candidate', 'auto', 'conversation', $6, $7)
                    RETURNING *
                    """,
                    stored.id,
                    stored.phash,
                    animated,
                    stored.width,
                    stored.height,
                    conversation_id,
                    description_hint,
                )
                sticker = StickerRecord.from_row(row)
                await self._record_variant(conn, sticker_id=sticker.id, stored=stored)

            await conn.execute(
                """
                INSERT INTO sticker_sightings (sticker_id, conversation_id, sender_identity_id, message_id)
                VALUES ($1, $2, $3, $4)
                """,
                sticker.id,
                conversation_id,
                sender_identity_id,
                message_id,
            )

        # Already active: auto-upgrade conversation scope -> global if sighted in another conversation,
        # and replace file_id if this variant has higher resolution.
        if sticker.status == "active":
            new_scope = sticker.scope_type == "conversation" and sticker.scope_id != conversation_id
            old_area = (sticker.width or 0) * (sticker.height or 0)
            new_area = (stored.width or 0) * (stored.height or 0)
            upgrade_res = new_area > old_area > 0
            new_file_id = sticker.file_id
            if upgrade_res:
                try:
                    persisted = await self._file_store.put_bytes(image_bytes, kind="image")
                    new_file_id = persisted.id
                except Exception:
                    upgrade_res = False
            if new_scope or upgrade_res:
                updated = await self._pool.fetchrow(
                    """
                    UPDATE stickers
                    SET scope_type = CASE WHEN $2 THEN 'global' ELSE scope_type END,
                        scope_id = CASE WHEN $2 THEN 0 ELSE scope_id END,
                        file_id = COALESCE($3, file_id),
                        width = CASE WHEN $4 THEN $5 ELSE width END,
                        height = CASE WHEN $4 THEN $6 ELSE height END,
                        updated_at = now()
                    WHERE id = $1
                    RETURNING *
                    """,
                    sticker.id,
                    new_scope,
                    new_file_id,
                    upgrade_res,
                    stored.width,
                    stored.height,
                )
                if updated:
                    sticker = StickerRecord.from_row(updated)
            return sticker

        # Candidate promotion check: >= 2 distinct conversations -> global; >= 2 distinct senders -> conversation
        counts = await self._pool.fetchrow(
            """
            SELECT COUNT(DISTINCT conversation_id) AS conv_cnt,
                   COUNT(DISTINCT sender_identity_id) FILTER (WHERE sender_identity_id IS NOT NULL) AS sender_cnt
            FROM sticker_sightings
            WHERE sticker_id = $1
            """,
            sticker.id,
        )
        conv_cnt = int(counts["conv_cnt"]) if counts else 0
        sender_cnt = int(counts["sender_cnt"]) if counts else 0
        if conv_cnt < 2 and sender_cnt < 2:
            return sticker

        target_scope_type = "global" if conv_cnt >= 2 else "conversation"
        target_scope_id = 0 if conv_cnt >= 2 else conversation_id

        try:
            persisted = await self._file_store.put_bytes(image_bytes, kind="image")
        except Exception:
            logger.warning("Failed to persist bytes during sticker promotion id=%d", sticker.id, exc_info=True)
            return sticker

        promoted_row = await self._pool.fetchrow(
            """
            UPDATE stickers
            SET file_id = $2,
                status = 'active',
                scope_type = $3,
                scope_id = $4,
                updated_at = now()
            WHERE id = $1 AND status = 'candidate'
            RETURNING *
            """,
            sticker.id,
            persisted.id,
            target_scope_type,
            target_scope_id,
        )
        if promoted_row is None:
            return await self.get(sticker.id) or sticker

        promoted = StickerRecord.from_row(promoted_row)
        logger.info(
            "Sticker promoted: id=%d file_id=%d scope=%s:%d (convs=%d senders=%d)",
            promoted.id,
            persisted.id,
            target_scope_type,
            target_scope_id,
            conv_cnt,
            sender_cnt,
        )
        if vision_provider is not None or embedding_provider is not None:
            self._spawn(
                self.annotate_and_embed(
                    promoted.id,
                    vision_provider=vision_provider,
                    embedding_provider=embedding_provider,
                )
            )
        return promoted

    async def annotate_and_embed(
        self,
        sticker_id: int,
        *,
        vision_provider: LLMProvider | None = None,
        embedding_provider: EmbeddingProvider | None = None,
        force_vlm: bool = False,
    ) -> StickerRecord | None:
        """Annotate a sticker using VLM (usage/image_text/aliases/safe) and compute its embedding."""
        record = await self.get(sticker_id)
        if record is None or record.file_id is None:
            return record

        usage = record.usage
        image_text = record.image_text
        description = record.description
        aliases = list(record.aliases)

        if vision_provider is not None and (force_vlm or not usage):
            try:
                stored, raw_bytes = await self._file_store.materialize(record.file_id)
                vlm_bytes, vlm_mime = await maybe_gif_to_grid(raw_bytes, stored.mime_type)
                data_uri = f"data:{vlm_mime};base64,{base64.b64encode(vlm_bytes).decode()}"
                messages: list[dict[str, Any]] = [
                    {"role": "system", "content": prompts.get("vision.sticker_annotate")},
                    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": data_uri}}]},
                ]
                response = await asyncio.wait_for(
                    observability.chat(
                        vision_provider,
                        messages,
                        slot="vision",
                        tools=None,
                        temperature=0.2,
                        max_tokens=runtime_config.get("vision_max_tokens"),
                    ),
                    timeout=runtime_config.get("vision_generation_timeout"),
                )
                parsed = parse_annotation_payload(response["message"].get("content", "") or "")
                if parsed:
                    if parsed.get("safe") is False and record.source == "auto":
                        blocked_row = await self._pool.fetchrow(
                            """
                            UPDATE stickers
                            SET status = 'blocked',
                                file_id = NULL,
                                deleted_at = now(),
                                updated_at = now()
                            WHERE id = $1
                            RETURNING *
                            """,
                            record.id,
                        )
                        logger.info("Auto-collected sticker id=%d marked blocked by safety check", record.id)
                        return StickerRecord.from_row(blocked_row) if blocked_row else record
                    if parsed.get("usage"):
                        usage = str(parsed["usage"]).strip()[:120]
                    if parsed.get("image_text") is not None:
                        image_text = str(parsed["image_text"]).strip()[:200]
                    if parsed.get("description"):
                        description = str(parsed["description"]).strip()[:400]
                    if isinstance(parsed.get("aliases"), list):
                        aliases = [str(a).strip()[:40] for a in parsed["aliases"] if str(a).strip()][:10]
            except Exception:
                logger.warning("Sticker VLM annotation failed for id=%d", record.id, exc_info=True)

        if not description and record.phash:
            cached = await self._pool.fetchval("SELECT description FROM image_cache WHERE hash = $1", record.phash)
            if cached:
                description = str(cached)[:400]
        if not usage:
            usage = (image_text or description or "表情包")[:60]

        vec = await self._compute_embedding(
            embedding_provider,
            usage=usage,
            image_text=image_text,
            description=description,
            aliases=aliases,
        )
        updated = await self._pool.fetchrow(
            """
            UPDATE stickers
            SET usage = $2,
                image_text = $3,
                description = $4,
                aliases = $5,
                embedding = COALESCE($6::vector, embedding),
                updated_at = now()
            WHERE id = $1
            RETURNING *
            """,
            record.id,
            usage,
            image_text,
            description,
            aliases,
            vec,
        )
        return StickerRecord.from_row(updated) if updated else record

    async def save_sticker(
        self,
        *,
        file_id: int,
        usage: str,
        image_text: str = "",
        description: str = "",
        aliases: list[str] | None = None,
        scope_type: str = "global",
        scope_id: int = 0,
        source: str = "model",
        embedding_provider: EmbeddingProvider | None = None,
    ) -> StickerRecord:
        """Persist a file_id into the active sticker library (with dedup and embedding)."""
        if scope_type not in {"global", "conversation"}:
            raise ValueError("scope_type 必须是 global 或 conversation")
        if scope_type == "global":
            scope_id = 0

        stored, raw_bytes = await self._file_store.materialize(file_id)
        if stored.kind != "image":
            raise ValueError("只有图片文件可以保存为表情包")
        if not stored.stored:
            stored = await self._file_store.put_bytes(raw_bytes, kind="image")
        if not stored.phash:
            raise ValueError("无法计算该图片的感知哈希")

        clean_usage = usage.strip()[:120]
        clean_text = image_text.strip()[:200]
        clean_desc = description.strip()[:400]
        if not clean_desc:
            cached = await self._pool.fetchval("SELECT description FROM image_cache WHERE hash = $1", stored.phash)
            if cached:
                clean_desc = str(cached)[:400]
        clean_aliases = [a.strip()[:40] for a in (aliases or []) if a and a.strip()][:10]
        animated = bool((stored.frame_count or 1) > 1)

        matched = await self.find_matching_sticker(
            sha256=stored.sha256,
            md5=stored.md5,
            phash=stored.phash,
            animated=animated,
            width=stored.width,
            height=stored.height,
            image_text=clean_text,
        )
        if matched is not None and matched.status == "blocked" and source != "webui":
            raise ValueError(f"该图片已被屏蔽（#s{matched.id}），无法再次收录")

        vec = await self._compute_embedding(
            embedding_provider,
            usage=clean_usage,
            image_text=clean_text,
            description=clean_desc,
            aliases=clean_aliases,
        )

        async with self._pool.acquire() as conn, conn.transaction():
            if matched is not None:
                row = await conn.fetchrow(
                    """
                    UPDATE stickers
                    SET file_id = $2,
                        width = COALESCE($3, width),
                        height = COALESCE($4, height),
                        status = 'active',
                        scope_type = $5,
                        scope_id = $6,
                        usage = CASE WHEN $7 <> '' THEN $7 ELSE usage END,
                        image_text = CASE WHEN $8 <> '' THEN $8 ELSE image_text END,
                        description = CASE WHEN $9 <> '' THEN $9 ELSE description END,
                        aliases = CASE WHEN cardinality($10::text[]) > 0 THEN $10::text[] ELSE aliases END,
                        embedding = COALESCE($11::vector, embedding),
                        deleted_at = NULL,
                        updated_at = now()
                    WHERE id = $1
                    RETURNING *
                    """,
                    matched.id,
                    stored.id,
                    stored.width,
                    stored.height,
                    scope_type,
                    scope_id,
                    clean_usage,
                    clean_text,
                    clean_desc,
                    clean_aliases,
                    vec,
                )
            else:
                row = await conn.fetchrow(
                    """
                    INSERT INTO stickers (
                        file_id, phash, animated, width, height,
                        status, source, scope_type, scope_id,
                        usage, image_text, description, aliases, embedding
                    )
                    VALUES ($1, $2, $3, $4, $5, 'active', $6, $7, $8, $9, $10, $11, $12, $13::vector)
                    RETURNING *
                    """,
                    stored.id,
                    stored.phash,
                    animated,
                    stored.width,
                    stored.height,
                    source,
                    scope_type,
                    scope_id,
                    clean_usage,
                    clean_text,
                    clean_desc,
                    clean_aliases,
                    vec,
                )
            record = StickerRecord.from_row(row)
            await self._record_variant(conn, sticker_id=record.id, stored=stored)
        return record

    async def promote_candidate(
        self,
        sticker_id: int,
        *,
        scope_type: str = "global",
        scope_id: int = 0,
        usage: str | None = None,
        vision_provider: LLMProvider | None = None,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> StickerRecord:
        """Manually promote a candidate sticker to active, materializing its blob."""
        record = await self.get(sticker_id)
        if record is None:
            raise ValueError(f"表情包 #{sticker_id} 不存在")
        if record.file_id is None:
            raise ValueError(f"表情包 #{sticker_id} 没有可用文件")

        try:
            stored, raw_bytes = await self._file_store.materialize(record.file_id)
        except (FileMissingError, FileExpiredError) as exc:
            raise ValueError(f"无法获取原图文件：{exc}") from exc
        if not stored.stored:
            stored = await self._file_store.put_bytes(raw_bytes, kind="image")

        if scope_type == "global":
            scope_id = 0
        row = await self._pool.fetchrow(
            """
            UPDATE stickers
            SET file_id = $2,
                status = 'active',
                scope_type = $3,
                scope_id = $4,
                usage = COALESCE($5, usage),
                deleted_at = NULL,
                updated_at = now()
            WHERE id = $1
            RETURNING *
            """,
            sticker_id,
            stored.id,
            scope_type,
            scope_id,
            usage.strip()[:120] if usage is not None else None,
        )
        promoted = StickerRecord.from_row(row)
        if vision_provider is not None or embedding_provider is not None:
            annotated = await self.annotate_and_embed(
                promoted.id,
                vision_provider=vision_provider,
                embedding_provider=embedding_provider,
            )
            if annotated is not None:
                return annotated
        return promoted

    async def update_sticker(
        self,
        sticker_id: int,
        *,
        usage: str | None = None,
        image_text: str | None = None,
        description: str | None = None,
        aliases: list[str] | None = None,
        scope_type: str | None = None,
        scope_id: int | None = None,
        status: str | None = None,
        embedding_provider: EmbeddingProvider | None = None,
    ) -> StickerRecord | None:
        current = await self.get(sticker_id)
        if current is None:
            return None

        next_usage = usage.strip()[:120] if usage is not None else current.usage
        next_text = image_text.strip()[:200] if image_text is not None else current.image_text
        next_desc = description.strip()[:400] if description is not None else current.description
        next_aliases = (
            [a.strip()[:40] for a in aliases if a and a.strip()][:10]
            if aliases is not None
            else list(current.aliases)
        )
        next_scope_type = scope_type if scope_type is not None else current.scope_type
        if next_scope_type not in {"global", "conversation"}:
            raise ValueError("scope_type 必须是 global 或 conversation")
        next_scope_id = 0 if next_scope_type == "global" else (
            int(scope_id) if scope_id is not None else current.scope_id
        )

        next_status = status if status is not None else current.status
        if next_status not in {"candidate", "active", "deleted", "blocked"}:
            raise ValueError("无效的 status")
        if next_status == "active" and current.file_id is None:
            raise ValueError("该表情原图已清理，无法恢复")

        deleted_at = current.deleted_at
        if next_status == "active":
            deleted_at = None
        elif next_status in {"deleted", "blocked"} and deleted_at is None:
            deleted_at = datetime.now(UTC)

        text_changed = (
            next_usage != current.usage
            or next_text != current.image_text
            or next_desc != current.description
            or tuple(next_aliases) != current.aliases
        )
        vec = None
        if text_changed:
            vec = await self._compute_embedding(
                embedding_provider,
                usage=next_usage,
                image_text=next_text,
                description=next_desc,
                aliases=next_aliases,
            )

        row = await self._pool.fetchrow(
            """
            UPDATE stickers
            SET usage = $2,
                image_text = $3,
                description = $4,
                aliases = $5,
                scope_type = $6,
                scope_id = $7,
                status = $8,
                deleted_at = $9,
                embedding = COALESCE($10::vector, embedding),
                updated_at = now()
            WHERE id = $1
            RETURNING *
            """,
            sticker_id,
            next_usage,
            next_text,
            next_desc,
            next_aliases,
            next_scope_type,
            next_scope_id,
            next_status,
            deleted_at,
            vec,
        )
        return StickerRecord.from_row(row) if row else None

    async def delete_sticker(self, sticker_id: int, *, block: bool = False) -> StickerRecord | None:
        """Soft-delete or block a sticker (blob stays pinned 7 days for WebUI undo)."""
        target_status = "blocked" if block else "deleted"
        row = await self._pool.fetchrow(
            """
            UPDATE stickers
            SET status = $2,
                deleted_at = COALESCE(deleted_at, now()),
                updated_at = now()
            WHERE id = $1
            RETURNING *
            """,
            sticker_id,
            target_status,
        )
        return StickerRecord.from_row(row) if row else None

    async def record_sent(self, sticker_id: int) -> None:
        await self._pool.execute(
            """
            UPDATE stickers
            SET send_count = send_count + 1,
                last_sent_at = now(),
                updated_at = now()
            WHERE id = $1
            """,
            sticker_id,
        )

    async def get_top_stickers(
        self,
        *,
        conversation_id: int,
        limit: int = TOP_STICKERS_LIMIT,
    ) -> list[dict[str, Any]]:
        """Return top frequent active stickers visible to a conversation."""
        rows = await self._pool.fetch(
            """
            SELECT s.id, s.file_id, s.usage, s.image_text, s.animated,
                   s.send_count, s.last_sent_at,
                   COALESCE(sg.recent_sightings, 0) AS recent_sightings
            FROM stickers s
            LEFT JOIN (
                SELECT sticker_id, COUNT(*)::int AS recent_sightings
                FROM sticker_sightings
                WHERE conversation_id = $1
                  AND seen_at >= now() - interval '30 days'
                GROUP BY sticker_id
            ) sg ON sg.sticker_id = s.id
            WHERE s.status = 'active'
              AND s.file_id IS NOT NULL
              AND (s.scope_type = 'global' OR (s.scope_type = 'conversation' AND s.scope_id = $1))
            ORDER BY (
                COALESCE(sg.recent_sightings, 0) * 2.0
                + LEAST(s.send_count, 20) * 0.5
                - CASE
                    WHEN s.last_sent_at IS NOT NULL
                     AND s.last_sent_at > now() - make_interval(mins => $3)
                    THEN 2.0
                    ELSE 0.0
                  END
            ) DESC, s.updated_at DESC, s.id DESC
            LIMIT $2
            """,
            conversation_id,
            limit,
            RECENT_SENT_PENALTY_MINUTES,
        )
        return [dict(r) for r in rows]

    async def search_stickers(
        self,
        *,
        query: str = "",
        conversation_id: int | None = None,
        limit: int = 8,
        embedding_provider: EmbeddingProvider | None = None,
        include_candidates: bool = False,
    ) -> list[dict[str, Any]]:
        """Search stickers by semantic vector similarity + keyword matching."""
        limit = max(1, min(limit, 30))
        q = query.strip()
        status_cond = "s.status IN ('active', 'candidate')" if include_candidates else "s.status = 'active'"
        scope_cond = (
            "(s.scope_type = 'global' OR (s.scope_type = 'conversation' AND s.scope_id = $1))"
            if conversation_id is not None
            else "TRUE"
        )

        if not q:
            args: list[Any] = [limit] if conversation_id is None else [conversation_id, limit]
            lim_ph = "$1" if conversation_id is None else "$2"
            rows = await self._pool.fetch(
                f"""
                SELECT s.*
                FROM stickers s
                WHERE {status_cond}
                  AND s.file_id IS NOT NULL
                  AND {scope_cond}
                ORDER BY s.send_count DESC, s.updated_at DESC, s.id DESC
                LIMIT {lim_ph}
                """,
                *args,
            )
            return [StickerRecord.from_row(r).to_dict() for r in rows]

        scored: dict[int, tuple[float, dict[str, Any]]] = {}
        recent_cutoff = datetime.now(UTC) - timedelta(minutes=RECENT_SENT_PENALTY_MINUTES)

        # 1. Semantic vector search
        if embedding_provider is not None and not await self._is_embedding_migrating():
            try:
                vecs = await embedding_provider.embed([q])
                if vecs:
                    vec_str = str(vecs[0])
                    if conversation_id is not None:
                        v_rows = await self._pool.fetch(
                            f"""
                            SELECT s.*, (1 - (s.embedding <=> $2::vector)) AS sim
                            FROM stickers s
                            WHERE {status_cond}
                              AND s.file_id IS NOT NULL
                              AND s.embedding IS NOT NULL
                              AND {scope_cond}
                            ORDER BY s.embedding <=> $2::vector
                            LIMIT 30
                            """,
                            conversation_id,
                            vec_str,
                        )
                    else:
                        v_rows = await self._pool.fetch(
                            f"""
                            SELECT s.*, (1 - (s.embedding <=> $1::vector)) AS sim
                            FROM stickers s
                            WHERE {status_cond}
                              AND s.file_id IS NOT NULL
                              AND s.embedding IS NOT NULL
                            ORDER BY s.embedding <=> $1::vector
                            LIMIT 30
                            """,
                            vec_str,
                        )
                    for row in v_rows:
                        rec = StickerRecord.from_row(row)
                        sim = float(row["sim"] or 0.0)
                        penalty = 0.12 if (rec.last_sent_at and rec.last_sent_at > recent_cutoff) else 0.0
                        scored[rec.id] = (sim * 0.75 - penalty, {**rec.to_dict(), "score": round(sim, 3)})
            except Exception:
                logger.warning("Sticker vector search failed", exc_info=True)

        # 2. Keyword search (usage, image_text, description, aliases)
        like = f"%{q}%"
        if conversation_id is not None:
            kw_rows = await self._pool.fetch(
                f"""
                SELECT s.*
                FROM stickers s
                WHERE {status_cond}
                  AND s.file_id IS NOT NULL
                  AND {scope_cond}
                  AND (
                      s.usage ILIKE $2
                      OR s.image_text ILIKE $2
                      OR s.description ILIKE $2
                      OR array_to_string(s.aliases, ' ') ILIKE $2
                  )
                ORDER BY s.send_count DESC, s.updated_at DESC
                LIMIT 20
                """,
                conversation_id,
                like,
            )
        else:
            kw_rows = await self._pool.fetch(
                f"""
                SELECT s.*
                FROM stickers s
                WHERE {status_cond}
                  AND s.file_id IS NOT NULL
                  AND (
                      s.usage ILIKE $1
                      OR s.image_text ILIKE $1
                      OR s.description ILIKE $1
                      OR array_to_string(s.aliases, ' ') ILIKE $1
                  )
                ORDER BY s.send_count DESC, s.updated_at DESC
                LIMIT 20
                """,
                like,
            )

        for row in kw_rows:
            rec = StickerRecord.from_row(row)
            penalty = 0.12 if (rec.last_sent_at and rec.last_sent_at > recent_cutoff) else 0.0
            if rec.id in scored:
                prev_score, payload = scored[rec.id]
                scored[rec.id] = (prev_score + 0.35, payload)
            else:
                scored[rec.id] = (0.55 - penalty, {**rec.to_dict(), "score": 0.55})

        ranked = sorted(scored.values(), key=lambda item: item[0], reverse=True)
        return [item[1] for item in ranked[:limit]]


def format_top_stickers_block(stickers: list[dict[str, Any]]) -> str | None:
    """Format Top-N frequent stickers for turn_blocks injection."""
    if not stickers:
        return None
    lines = ["[常用表情包]（直接 send_sticker(sticker_id=...) 发送；更多可用 search_stickers 查找）"]
    for item in stickers:
        sid = item["id"]
        usage = (item.get("usage") or "表情包").strip()
        image_text = (item.get("image_text") or "").strip()
        suffix = f"「{image_text[:24]}」" if image_text and image_text not in usage else ""
        lines.append(f"- #s{sid} {usage}{suffix}")
    return "\n".join(lines)


async def cleanup_stickers(pool: asyncpg.Pool) -> dict[str, int]:
    """Release expired deleted/blocked sticker files, cap candidates, and prune old sightings."""
    released_rows = await pool.fetch(
        """
        UPDATE stickers
        SET file_id = NULL
        WHERE status IN ('deleted', 'blocked')
          AND file_id IS NOT NULL
          AND deleted_at < now() - make_interval(days => $1)
        RETURNING id
        """,
        DELETED_RETENTION_DAYS,
    )

    pruned_candidates = await pool.fetch(
        """
        DELETE FROM stickers
        WHERE id IN (
            SELECT id
            FROM stickers
            WHERE status = 'candidate'
            ORDER BY updated_at DESC, id DESC
            OFFSET $1
        )
        RETURNING id
        """,
        CANDIDATE_MAX_COUNT,
    )

    pruned_sightings_tag = await pool.execute(
        "DELETE FROM sticker_sightings WHERE seen_at < now() - make_interval(days => $1)",
        SIGHTING_RETENTION_DAYS,
    )
    sightings_deleted = 0
    if isinstance(pruned_sightings_tag, str) and pruned_sightings_tag.startswith("DELETE "):
        try:
            sightings_deleted = int(pruned_sightings_tag.split(" ", 1)[1])
        except ValueError:
            sightings_deleted = 0

    if released_rows or pruned_candidates or sightings_deleted:
        logger.info(
            "sticker cleanup complete: released_files=%d pruned_candidates=%d pruned_sightings=%d",
            len(released_rows),
            len(pruned_candidates),
            sightings_deleted,
        )
    return {
        "released_files": len(released_rows),
        "pruned_candidates": len(pruned_candidates),
        "pruned_sightings": sightings_deleted,
    }
