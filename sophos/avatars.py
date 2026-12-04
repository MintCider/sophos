"""Avatar fetching, incremental refresh, VLM description, and change notices."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import aiohttp
import asyncpg

from sophos import observability, prompts, runtime_config
from sophos.config import settings
from sophos.file_store import FileStore, FileStoreError, InvalidImageError
from sophos.onebot_adapter import OneBot11Adapter
from sophos.platform import Capability
from sophos.vision import VisionGenerationTimeoutError, maybe_gif_to_grid

if TYPE_CHECKING:
    from sophos.adapter_router import AdapterRouter
    from sophos.llm.provider import LLMProvider

logger = logging.getLogger(__name__)

_NEGATIVE_CACHE_TTL_SECONDS = 300.0
_REFRESH_CONCURRENCY = 2
_REFRESH_LOOP_SLEEP_SECONDS = 6 * 3600
_REFRESH_STARTUP_DELAY_SECONDS = 60
_REFRESH_STALE_HOURS = 24
_ACTIVE_WINDOW_DAYS = 30
_MAX_NOTICE_WINDOW_DAYS = 7
_DEFAULT_NOTICE_WINDOW_HOURS = 24
_AVATAR_HTTP_TIMEOUT_SECONDS = 15


@dataclass(frozen=True, slots=True)
class AvatarRecord:
    id: int
    subject_type: str
    subject_id: int
    sha256: bytes
    file_id: int | None
    description: str | None
    etag: str | None
    last_modified: str | None
    first_seen_at: datetime
    last_checked_at: datetime
    is_current: bool

    @property
    def sha256_hex(self) -> str:
        return self.sha256.hex()

    @classmethod
    def from_row(cls, row: Any) -> AvatarRecord:
        return cls(
            id=int(row["id"]),
            subject_type=str(row["subject_type"]),
            subject_id=int(row["subject_id"]),
            sha256=bytes(row["sha256"]),
            file_id=int(row["file_id"]) if row["file_id"] is not None else None,
            description=row["description"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            first_seen_at=row["first_seen_at"],
            last_checked_at=row["last_checked_at"],
            is_current=bool(row["is_current"]),
        )


class AvatarService:
    """Manages user identity and group conversation avatars backed by FileStore."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        file_store: FileStore,
        *,
        adapter_router: AdapterRouter | None = None,
    ) -> None:
        self._pool = pool
        self._file_store = file_store
        self._adapter_router = adapter_router
        self._inflight: dict[tuple[str, int], asyncio.Task[AvatarRecord | None]] = {}
        self._failed_until: dict[tuple[str, int], float] = {}

    async def resolve_canonical_subject(
        self,
        subject_type: str,
        subject_id: int,
    ) -> tuple[str, int] | None:
        """Map 'user' or direct 'conversation' subjects to canonical ('identity'|'conversation', id)."""
        if subject_type == "user":
            identity_id = await self._pool.fetchval(
                """
                SELECT id
                FROM user_identities
                WHERE user_id = $1
                ORDER BY verified_at DESC NULLS LAST, updated_at DESC, id ASC
                LIMIT 1
                """,
                subject_id,
            )
            return ("identity", int(identity_id)) if identity_id is not None else None

        if subject_type == "identity":
            exists = await self._pool.fetchval("SELECT 1 FROM user_identities WHERE id = $1", subject_id)
            return ("identity", subject_id) if exists else None

        if subject_type == "conversation":
            row = await self._pool.fetchrow(
                """
                SELECT c.id, c.kind, c.external_conversation_id, a.platform, a.identity_namespace
                FROM conversations c
                JOIN platform_accounts a ON a.id = c.account_id
                WHERE c.id = $1
                """,
                subject_id,
            )
            if row is None:
                return None
            if row["kind"] == "direct":
                peer_id = await self._pool.fetchval(
                    """
                    SELECT id
                    FROM user_identities
                    WHERE platform = $1 AND identity_namespace = $2 AND external_user_id = $3
                    LIMIT 1
                    """,
                    row["platform"],
                    row["identity_namespace"],
                    row["external_conversation_id"],
                )
                if peer_id is not None:
                    return ("identity", int(peer_id))
            return ("conversation", int(row["id"]))

        return None

    async def get_current(self, subject_type: str, subject_id: int) -> AvatarRecord | None:
        canonical = await self.resolve_canonical_subject(subject_type, subject_id)
        if canonical is None:
            return None
        row = await self._pool.fetchrow(
            """
            SELECT *
            FROM avatars
            WHERE subject_type = $1 AND subject_id = $2 AND is_current = true
            """,
            canonical[0],
            canonical[1],
        )
        return AvatarRecord.from_row(row) if row else None

    async def ensure_avatar(
        self,
        subject_type: str,
        subject_id: int,
        *,
        force_refresh: bool = False,
        session: aiohttp.ClientSession | None = None,
    ) -> AvatarRecord | None:
        canonical = await self.resolve_canonical_subject(subject_type, subject_id)
        if canonical is None:
            return None

        if not force_refresh:
            row = await self._pool.fetchrow(
                """
                SELECT *
                FROM avatars
                WHERE subject_type = $1 AND subject_id = $2 AND is_current = true
                """,
                canonical[0],
                canonical[1],
            )
            if row is not None and row["file_id"] is not None:
                return AvatarRecord.from_row(row)
            until = self._failed_until.get(canonical, 0.0)
            if time.monotonic() < until:
                return None

        existing_task = self._inflight.get(canonical)
        if existing_task is not None and not existing_task.done():
            return await existing_task

        task = asyncio.create_task(
            self._fetch_and_store(
                canonical[0],
                canonical[1],
                force_refresh=force_refresh,
                session=session,
            )
        )
        self._inflight[canonical] = task
        try:
            return await task
        finally:
            if self._inflight.get(canonical) is task:
                self._inflight.pop(canonical, None)

    async def _resolve_avatar_url(self, subject_type: str, subject_id: int) -> str | None:
        if subject_type == "identity":
            row = await self._pool.fetchrow(
                "SELECT platform, external_user_id FROM user_identities WHERE id = $1",
                subject_id,
            )
            if row is None:
                return None
            if row["platform"] == "qq":
                return OneBot11Adapter.resolve_avatar_url("identity", row["external_user_id"])
            return None

        if subject_type == "conversation":
            row = await self._pool.fetchrow(
                """
                SELECT c.kind, c.external_conversation_id, c.account_id, a.platform
                FROM conversations c
                JOIN platform_accounts a ON a.id = c.account_id
                WHERE c.id = $1
                """,
                subject_id,
            )
            if row is None:
                return None
            if self._adapter_router is not None:
                try:
                    adapter = self._adapter_router.for_account(int(row["account_id"]), Capability.AVATAR)
                    resolver = getattr(adapter, "resolve_avatar_url", None)
                    if callable(resolver):
                        return resolver(
                            "conversation",
                            row["external_conversation_id"],
                            conversation_kind=row["kind"],
                        )
                except Exception:
                    pass
            if row["platform"] == "qq":
                return OneBot11Adapter.resolve_avatar_url(
                    "conversation",
                    row["external_conversation_id"],
                    conversation_kind=row["kind"],
                )
        return None

    async def _fetch_and_store(
        self,
        subject_type: str,
        subject_id: int,
        *,
        force_refresh: bool = False,
        session: aiohttp.ClientSession | None = None,
    ) -> AvatarRecord | None:
        key = (subject_type, subject_id)
        current_row = await self._pool.fetchrow(
            """
            SELECT *
            FROM avatars
            WHERE subject_type = $1 AND subject_id = $2 AND is_current = true
            """,
            subject_type,
            subject_id,
        )
        current = AvatarRecord.from_row(current_row) if current_row else None

        url = await self._resolve_avatar_url(subject_type, subject_id)
        if not url:
            self._failed_until[key] = time.monotonic() + _NEGATIVE_CACHE_TTL_SECONDS
            return current

        headers: dict[str, str] = {"User-Agent": "Sophos/1.0"}
        if current is not None and current.file_id is not None:
            if current.etag:
                headers["If-None-Match"] = current.etag
            if current.last_modified:
                headers["If-Modified-Since"] = current.last_modified

        own_session = session is None
        client = session or aiohttp.ClientSession()
        try:
            async with client.get(
                url,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=_AVATAR_HTTP_TIMEOUT_SECONDS),
            ) as resp:
                if resp.status == 304 and current is not None:
                    updated = await self._pool.fetchrow(
                        "UPDATE avatars SET last_checked_at = now() WHERE id = $1 RETURNING *",
                        current.id,
                    )
                    self._failed_until.pop(key, None)
                    return AvatarRecord.from_row(updated) if updated else current

                if resp.status != 200:
                    logger.debug(
                        "Avatar fetch failed for %s:%d (%s) -> HTTP %d",
                        subject_type,
                        subject_id,
                        url,
                        resp.status,
                    )
                    self._failed_until[key] = time.monotonic() + _NEGATIVE_CACHE_TTL_SECONDS
                    return current

                max_bytes = settings.file_max_image_bytes
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.content.iter_chunked(65536):
                    total += len(chunk)
                    if total > max_bytes:
                        logger.warning("Avatar exceeded max size for %s:%d", subject_type, subject_id)
                        self._failed_until[key] = time.monotonic() + _NEGATIVE_CACHE_TTL_SECONDS
                        return current
                    chunks.append(chunk)
                data = b"".join(chunks)
                etag = resp.headers.get("ETag")
                last_modified = resp.headers.get("Last-Modified")
        except Exception as exc:
            logger.debug("Avatar fetch error for %s:%d: %s", subject_type, subject_id, exc)
            self._failed_until[key] = time.monotonic() + _NEGATIVE_CACHE_TTL_SECONDS
            return current
        finally:
            if own_session:
                await client.close()

        if not data:
            self._failed_until[key] = time.monotonic() + _NEGATIVE_CACHE_TTL_SECONDS
            return current

        sha256 = hashlib.sha256(data).digest()
        if current is not None and current.sha256 == sha256:
            file_id = current.file_id
            if file_id is None:
                try:
                    stored = await self._file_store.put_bytes(data, kind="image")
                    file_id = stored.id
                except (FileStoreError, InvalidImageError) as exc:
                    logger.debug("Avatar re-persist failed for %s:%d: %s", subject_type, subject_id, exc)
                    self._failed_until[key] = time.monotonic() + _NEGATIVE_CACHE_TTL_SECONDS
                    return current
            updated = await self._pool.fetchrow(
                """
                UPDATE avatars
                SET file_id = $2,
                    etag = COALESCE($3, etag),
                    last_modified = COALESCE($4, last_modified),
                    last_checked_at = now()
                WHERE id = $1
                RETURNING *
                """,
                current.id,
                file_id,
                etag,
                last_modified,
            )
            self._failed_until.pop(key, None)
            return AvatarRecord.from_row(updated) if updated else current

        try:
            stored = await self._file_store.put_bytes(data, kind="image")
        except (FileStoreError, InvalidImageError) as exc:
            logger.debug("Invalid avatar image for %s:%d: %s", subject_type, subject_id, exc)
            self._failed_until[key] = time.monotonic() + _NEGATIVE_CACHE_TTL_SECONDS
            return current

        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                UPDATE avatars
                SET is_current = false, file_id = NULL
                WHERE subject_type = $1 AND subject_id = $2 AND is_current = true
                """,
                subject_type,
                subject_id,
            )
            inserted = await conn.fetchrow(
                """
                INSERT INTO avatars (
                    subject_type, subject_id, sha256, file_id, etag, last_modified,
                    first_seen_at, last_checked_at, is_current
                )
                VALUES ($1, $2, $3, $4, $5, $6, now(), now(), true)
                RETURNING *
                """,
                subject_type,
                subject_id,
                sha256,
                stored.id,
                etag,
                last_modified,
            )

        self._failed_until.pop(key, None)
        if current is not None:
            logger.info(
                "Avatar changed for %s:%d (old_id=%d -> new_id=%d, file_id=%d)",
                subject_type,
                subject_id,
                current.id,
                inserted["id"],
                stored.id,
            )
        return AvatarRecord.from_row(inserted)

    async def describe_avatar(
        self,
        record: AvatarRecord,
        *,
        vision_provider: LLMProvider,
        conversation_id: int | None = None,
        force: bool = False,
    ) -> str:
        """Describe an avatar via VLM on demand and cache it on the avatar row."""
        if record.description and not force:
            return record.description
        if record.file_id is None:
            raise ValueError("该头像没有本地文件，无法识别")

        stored, raw_bytes = await self._file_store.materialize(record.file_id)
        img_bytes, mime_type = await maybe_gif_to_grid(raw_bytes, stored.mime_type)
        data_uri = f"data:{mime_type};base64,{base64.b64encode(img_bytes).decode()}"

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": prompts.get("vision.avatar")},
            {"role": "user", "content": [{"type": "image_url", "image_url": {"url": data_uri}}]},
        ]
        try:
            response = await asyncio.wait_for(
                observability.chat(
                    vision_provider,
                    messages,
                    slot="vision",
                    tools=None,
                    temperature=0.3,
                    max_tokens=runtime_config.get("vision_max_tokens"),
                ),
                timeout=runtime_config.get("vision_generation_timeout"),
            )
        except TimeoutError as exc:
            raise VisionGenerationTimeoutError(
                f"VLM avatar description timed out after {runtime_config.get('vision_generation_timeout'):.1f}s"
            ) from exc

        description = (response["message"].get("content", "") or "").strip()
        if not description:
            raise RuntimeError("VLM returned an empty avatar description")

        await self._pool.execute(
            "UPDATE avatars SET description = $2 WHERE id = $1",
            record.id,
            description,
        )
        return description

    async def get_history(
        self,
        subject_type: str,
        subject_id: int,
        *,
        days: int = 30,
        limit: int = 10,
    ) -> list[AvatarRecord]:
        canonical = await self.resolve_canonical_subject(subject_type, subject_id)
        if canonical is None:
            return []
        rows = await self._pool.fetch(
            """
            SELECT *
            FROM avatars
            WHERE subject_type = $1
              AND subject_id = $2
              AND first_seen_at >= now() - make_interval(days => $3)
            ORDER BY first_seen_at DESC, id DESC
            LIMIT $4
            """,
            canonical[0],
            canonical[1],
            days,
            limit,
        )
        return [AvatarRecord.from_row(row) for row in rows]

    async def refresh_active_avatars(
        self,
        *,
        force: bool = False,
        stale_hours: int = _REFRESH_STALE_HOURS,
        active_days: int = _ACTIVE_WINDOW_DAYS,
    ) -> dict[str, int]:
        """Incrementally refresh avatars for active identities, group conversations, and bot accounts."""
        identity_rows = await self._pool.fetch(
            """
            WITH active_identities AS (
                SELECT id FROM user_identities WHERE metadata->>'is_bot_account' = 'true'
                UNION
                SELECT DISTINCT sender_identity_id AS id
                FROM messages
                WHERE sender_identity_id IS NOT NULL
                  AND occurred_at >= now() - make_interval(days => $1)
            )
            SELECT ai.id
            FROM active_identities ai
            LEFT JOIN avatars a
              ON a.subject_type = 'identity' AND a.subject_id = ai.id AND a.is_current = true
            WHERE $2::boolean
               OR a.id IS NULL
               OR a.last_checked_at < now() - make_interval(hours => $3)
            ORDER BY a.last_checked_at ASC NULLS FIRST, ai.id ASC
            """,
            active_days,
            force,
            stale_hours,
        )
        conversation_rows = await self._pool.fetch(
            """
            WITH active_groups AS (
                SELECT c.id
                FROM conversations c
                WHERE c.kind = 'group'
                  AND (
                      c.updated_at >= now() - make_interval(days => $1)
                      OR EXISTS (
                          SELECT 1 FROM messages m
                          WHERE m.conversation_id = c.id
                            AND m.occurred_at >= now() - make_interval(days => $1)
                      )
                  )
            )
            SELECT ag.id
            FROM active_groups ag
            LEFT JOIN avatars a
              ON a.subject_type = 'conversation' AND a.subject_id = ag.id AND a.is_current = true
            WHERE $2::boolean
               OR a.id IS NULL
               OR a.last_checked_at < now() - make_interval(hours => $3)
            ORDER BY a.last_checked_at ASC NULLS FIRST, ag.id ASC
            """,
            active_days,
            force,
            stale_hours,
        )

        targets: list[tuple[str, int]] = [
            *[("identity", int(r["id"])) for r in identity_rows],
            *[("conversation", int(r["id"])) for r in conversation_rows],
        ]
        if not targets:
            return {"checked": 0, "updated": 0, "failed": 0}

        sem = asyncio.Semaphore(_REFRESH_CONCURRENCY)
        checked = 0
        updated = 0
        failed = 0

        async with aiohttp.ClientSession() as session:

            async def _one(st: str, sid: int) -> None:
                nonlocal checked, updated, failed
                async with sem:
                    before = await self.get_current(st, sid)
                    try:
                        after = await self.ensure_avatar(st, sid, force_refresh=True, session=session)
                    except Exception:
                        failed += 1
                        return
                    checked += 1
                    if after is None:
                        failed += 1
                    elif before is None or before.id != after.id:
                        updated += 1

            await asyncio.gather(*(_one(st, sid) for st, sid in targets))

        logger.info(
            "Avatar refresh complete: checked=%d updated=%d failed=%d",
            checked,
            updated,
            failed,
        )
        return {"checked": checked, "updated": updated, "failed": failed}


async def build_avatar_change_notice(
    pool: asyncpg.Pool,
    *,
    conversation_id: int,
    recent_rows: list[dict[str, Any]],
    self_user_id: int | None = None,
) -> str | None:
    """Build a short passive notice when the group or recent speakers changed avatars since last reply."""
    now = datetime.now(UTC)
    since: datetime | None = None
    for row in reversed(recent_rows):
        if row.get("source") == "sophos" and row.get("timestamp") is not None:
            since = row["timestamp"]
            break
    if since is None:
        since = await pool.fetchval(
            """
            SELECT MAX(occurred_at)
            FROM messages
            WHERE conversation_id = $1 AND source = 'sophos'
            """,
            conversation_id,
        )
    if since is None:
        since = now - timedelta(hours=_DEFAULT_NOTICE_WINDOW_HOURS)
    else:
        floor = now - timedelta(days=_MAX_NOTICE_WINDOW_DAYS)
        if since < floor:
            since = floor

    speaker_names: dict[int, str] = {}
    for row in recent_rows:
        uid = row.get("user_id")
        if uid is None:
            continue
        uid_int = int(uid)
        if self_user_id is not None and uid_int == self_user_id:
            continue
        name = row.get("card") or row.get("nickname") or ""
        if name or uid_int not in speaker_names:
            speaker_names[uid_int] = str(name)

    lines: list[str] = []

    conv_change = await pool.fetchrow(
        """
        SELECT a.file_id, a.description
        FROM avatars a
        WHERE a.subject_type = 'conversation'
          AND a.subject_id = $1
          AND a.is_current = true
          AND a.first_seen_at > $2
          AND EXISTS (
              SELECT 1 FROM avatars prev
              WHERE prev.subject_type = 'conversation'
                AND prev.subject_id = a.subject_id
                AND NOT prev.is_current
          )
        """,
        conversation_id,
        since,
    )
    if conv_change is not None:
        tag = f"（当前 #f{conv_change['file_id']}）" if conv_change["file_id"] else ""
        lines.append(f"- 本群更换了群头像{tag}，如需了解可用 view_avatar 查看")

    if speaker_names:
        user_changes = await pool.fetch(
            """
            SELECT ui.user_id, ui.display_name, a.file_id
            FROM avatars a
            JOIN user_identities ui ON ui.id = a.subject_id
            WHERE a.subject_type = 'identity'
              AND ui.user_id = ANY($1::bigint[])
              AND a.is_current = true
              AND a.first_seen_at > $2
              AND EXISTS (
                  SELECT 1 FROM avatars prev
                  WHERE prev.subject_type = 'identity'
                    AND prev.subject_id = a.subject_id
                    AND NOT prev.is_current
              )
            ORDER BY a.first_seen_at DESC
            LIMIT 5
            """,
            list(speaker_names.keys()),
            since,
        )
        seen_uids: set[int] = set()
        for row in user_changes:
            uid_int = int(row["user_id"])
            if uid_int in seen_uids:
                continue
            seen_uids.add(uid_int)
            name = speaker_names.get(uid_int) or row["display_name"] or f"用户{uid_int}"
            tag = f"（当前 #f{row['file_id']}）" if row["file_id"] else ""
            lines.append(f"- {name}(u{uid_int}) 更换了头像{tag}，如需了解可用 view_avatar 查看")

    if not lines:
        return None
    return "[头像变动]\n" + "\n".join(lines)


async def run_avatar_refresh_loop(avatar_service: AvatarService) -> None:
    """Periodically check and refresh active avatars in the background."""
    await asyncio.sleep(_REFRESH_STARTUP_DELAY_SECONDS)
    while True:
        try:
            await avatar_service.refresh_active_avatars()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Avatar refresh loop failed")
        await asyncio.sleep(_REFRESH_LOOP_SLEEP_SECONDS)
