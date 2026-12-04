"""Content-addressed local file store with on-demand materialization and GC."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import mimetypes
import os
import re
import shutil
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

import aiohttp
import asyncpg

from sophos import observability
from sophos.config import settings

logger = logging.getLogger(__name__)

_MD5_HEX_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_LOW_WATERMARK_NUMERATOR = 9
_LOW_WATERMARK_DENOMINATOR = 10

# Tables referencing files(id) ON DELETE RESTRICT.
# Cache-tier tables allow blob eviction (setting files.stored = false).
# Pinned-tier tables protect files from cache quota eviction.
CACHE_REF_TABLES: tuple[tuple[str, str], ...] = (("attachments", "file_id"),)
PINNED_REF_TABLES: tuple[tuple[str, str], ...] = (
    ("image_assets", "file_id"),
    ("avatars", "file_id"),
    ("stickers", "file_id"),
)

_PILLOW_MIME: dict[str, str] = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "BMP": "image/bmp",
    "TIFF": "image/tiff",
    "ICO": "image/x-icon",
    "AVIF": "image/avif",
}


class FileStoreError(RuntimeError):
    """Base error for FileStore operations."""


class FileMissingError(FileStoreError):
    """Database row or blob on disk is missing."""


class FileExpiredError(FileStoreError):
    """Unstored file could not be materialized from its remote source."""


class StorageQuotaExceededError(FileStoreError):
    """Host filesystem free space fell below the safety floor."""


class FileTooLargeError(FileStoreError):
    """Payload exceeds configured byte limit."""


class InvalidImageError(ValueError):
    """Bytes could not be decoded as a supported raster image."""


@dataclass(frozen=True, slots=True)
class StoredFile:
    id: int
    sha256: bytes
    md5: bytes
    size_bytes: int
    kind: str
    mime_type: str
    width: int | None
    height: int | None
    frame_count: int | None
    has_alpha: bool | None
    phash: str | None
    stored: bool
    created_at: datetime | None = None
    last_used_at: datetime | None = None

    @property
    def sha256_hex(self) -> str:
        return self.sha256.hex()

    @property
    def md5_hex(self) -> str:
        return self.md5.hex()

    @classmethod
    def from_row(cls, row: Any) -> StoredFile:
        return cls(
            id=int(row["id"]),
            sha256=bytes(row["sha256"]),
            md5=bytes(row["md5"]),
            size_bytes=int(row["size_bytes"]),
            kind=str(row["kind"]),
            mime_type=str(row["mime_type"]),
            width=int(row["width"]) if row["width"] is not None else None,
            height=int(row["height"]) if row["height"] is not None else None,
            frame_count=int(row["frame_count"]) if row["frame_count"] is not None else None,
            has_alpha=bool(row["has_alpha"]) if row["has_alpha"] is not None else None,
            phash=str(row["phash"]) if row["phash"] is not None else None,
            stored=bool(row["stored"]),
            created_at=row.get("created_at"),
            last_used_at=row.get("last_used_at"),
        )


def normalize_md5_hex(value: str | None) -> str | None:
    if not value:
        return None
    stem = value.strip().split(".", 1)[0]
    if _MD5_HEX_RE.fullmatch(stem):
        return stem.lower()
    return None


def _inspect_bytes_sync(
    data: bytes,
    kind: str,
    *,
    filename: str | None = None,
    hash_size: int = 15,
) -> dict[str, Any]:
    sha256 = hashlib.sha256(data).digest()
    md5 = hashlib.md5(data).digest()  # noqa: S324
    info: dict[str, Any] = {
        "sha256": sha256,
        "md5": md5,
        "size_bytes": len(data),
        "kind": kind,
        "mime_type": "application/octet-stream",
        "width": None,
        "height": None,
        "frame_count": None,
        "has_alpha": None,
        "phash": None,
    }
    if kind == "image":
        import imagehash
        from PIL import Image

        try:
            with Image.open(io.BytesIO(data)) as img:
                img.load()
                fmt = (img.format or "").upper()
                mime = _PILLOW_MIME.get(fmt) or Image.MIME.get(fmt)
                if not mime:
                    raise InvalidImageError(f"unsupported image format: {fmt or 'unknown'}")
                width, height = img.size
                frame_count = int(getattr(img, "n_frames", 1) or 1)
                has_alpha = (
                    "A" in img.getbands()
                    or "transparency" in img.info
                    or img.mode in {"RGBA", "LA", "PA"}
                )
                phash = str(imagehash.average_hash(img, hash_size=hash_size))
        except InvalidImageError:
            raise
        except Exception as exc:
            raise InvalidImageError(f"invalid image bytes: {exc}") from exc

        info.update(
            mime_type=mime,
            width=width,
            height=height,
            frame_count=frame_count,
            has_alpha=has_alpha,
            phash=phash,
        )
    else:
        guessed = mimetypes.guess_type(filename or "")[0] if filename else None
        if guessed:
            info["mime_type"] = guessed
    return info


def _write_tmp_file_sync(tmp_dir: Path, data: bytes) -> Path:
    tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = tmp_dir / f"{uuid.uuid4().hex}.tmp"
    with open(tmp_path, "wb") as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    return tmp_path


class FileStore:
    """Single-process content-addressed blob store backed by PostgreSQL metadata."""

    def __init__(
        self,
        pool: asyncpg.Pool,
        *,
        data_dir: str | Path | None = None,
        min_free_bytes: int | None = None,
        max_image_bytes: int | None = None,
        max_file_bytes: int | None = None,
    ) -> None:
        self._pool = pool
        self._data_dir = Path(data_dir if data_dir is not None else settings.data_dir)
        self._files_dir = self._data_dir / "files"
        self._blobs_dir = self._files_dir / "blobs"
        self._tmp_dir = self._files_dir / "tmp"
        self._min_free_bytes = (
            settings.storage_min_free_bytes if min_free_bytes is None else min_free_bytes
        )
        self._max_image_bytes = (
            settings.file_max_image_bytes if max_image_bytes is None else max_image_bytes
        )
        self._max_file_bytes = (
            settings.file_max_bytes if max_file_bytes is None else max_file_bytes
        )
        self._lock = asyncio.Lock()
        self._inflight: dict[str, asyncio.Task[bytes]] = {}
        self._blobs_dir.mkdir(parents=True, exist_ok=True)
        self._tmp_dir.mkdir(parents=True, exist_ok=True)

    @property
    def pool(self) -> asyncpg.Pool:
        return self._pool

    @property
    def data_dir(self) -> Path:
        return self._data_dir

    @property
    def blobs_dir(self) -> Path:
        return self._blobs_dir

    @property
    def tmp_dir(self) -> Path:
        return self._tmp_dir

    def blob_path_for_hex(self, sha256_hex: str) -> Path:
        return self._blobs_dir / sha256_hex[:2] / sha256_hex[2:4] / sha256_hex

    def path(self, file: StoredFile) -> Path:
        return self.blob_path_for_hex(file.sha256_hex)

    def _max_bytes_for(self, kind: str, override: int | None = None) -> int:
        if override is not None:
            return override
        return self._max_image_bytes if kind == "image" else self._max_file_bytes

    def _check_disk_space(self, incoming_bytes: int = 0) -> None:
        if self._min_free_bytes <= 0:
            return
        usage = shutil.disk_usage(self._files_dir)
        if usage.free - incoming_bytes < self._min_free_bytes:
            raise StorageQuotaExceededError(
                f"insufficient disk space: free={usage.free}B, min_free={self._min_free_bytes}B"
            )

    async def register_bytes(
        self,
        data: bytes,
        *,
        kind: str = "image",
        persist: bool = False,
        filename: str | None = None,
    ) -> StoredFile:
        if kind not in {"image", "file"}:
            raise ValueError(f"unsupported file kind: {kind}")
        max_bytes = self._max_bytes_for(kind)
        if len(data) > max_bytes:
            raise FileTooLargeError(f"{kind} size {len(data)} exceeds limit {max_bytes}")

        loop = asyncio.get_running_loop()
        meta = await loop.run_in_executor(
            None,
            lambda: _inspect_bytes_sync(
                data,
                kind,
                filename=filename,
                hash_size=settings.vision_hash_size,
            ),
        )

        tmp_path: Path | None = None
        if persist:
            try:
                self._check_disk_space(len(data))
            except StorageQuotaExceededError as exc:
                await observability.record_error("file_store:disk_space", exc)
                raise
            tmp_path = await loop.run_in_executor(None, _write_tmp_file_sync, self._tmp_dir, data)

        try:
            async with self._lock:
                row = await self._pool.fetchrow(
                    """
                    INSERT INTO files (
                        sha256, md5, size_bytes, kind, mime_type,
                        width, height, frame_count, has_alpha, phash, stored
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                    ON CONFLICT (sha256) DO UPDATE SET
                        last_used_at = now(),
                        stored = files.stored OR EXCLUDED.stored
                    RETURNING *
                    """,
                    meta["sha256"],
                    meta["md5"],
                    meta["size_bytes"],
                    meta["kind"],
                    meta["mime_type"],
                    meta["width"],
                    meta["height"],
                    meta["frame_count"],
                    meta["has_alpha"],
                    meta["phash"],
                    persist,
                )
                stored_file = StoredFile.from_row(row)
                if persist and tmp_path is not None:
                    target = self.path(stored_file)
                    if not target.exists():
                        target.parent.mkdir(parents=True, exist_ok=True)
                        os.replace(tmp_path, target)
                        tmp_path = None
                    else:
                        tmp_path.unlink(missing_ok=True)
                        tmp_path = None
                return stored_file
        finally:
            if tmp_path is not None:
                tmp_path.unlink(missing_ok=True)

    async def put_bytes(
        self,
        data: bytes,
        *,
        kind: str = "image",
        filename: str | None = None,
    ) -> StoredFile:
        return await self.register_bytes(data, kind=kind, persist=True, filename=filename)

    async def find_by_md5(
        self,
        md5_hint: str | None,
        *,
        stored_only: bool = True,
    ) -> StoredFile | None:
        normalized = normalize_md5_hex(md5_hint)
        if not normalized:
            return None
        md5_bytes = bytes.fromhex(normalized)
        clause = "AND stored = true" if stored_only else ""
        row = await self._pool.fetchrow(
            f"""
            UPDATE files
            SET last_used_at = now()
            WHERE id = (
                SELECT id FROM files
                WHERE md5 = $1 {clause}
                ORDER BY stored DESC, last_used_at DESC, id DESC
                LIMIT 1
            )
            RETURNING *
            """,
            md5_bytes,
        )
        return StoredFile.from_row(row) if row else None

    async def fetch_bytes(
        self,
        url: str,
        *,
        max_bytes: int,
        session: aiohttp.ClientSession | None = None,
        timeout: float = 30.0,
    ) -> bytes:
        existing = self._inflight.get(url)
        if existing is not None:
            data = await asyncio.shield(existing)
            if len(data) > max_bytes:
                raise FileTooLargeError(f"download size {len(data)} exceeds limit {max_bytes}")
            return data

        async def _download_once() -> bytes:
            owns_session = session is None
            client = session or aiohttp.ClientSession()
            try:
                async with client.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
                    if resp.status != 200:
                        raise FileExpiredError(f"HTTP {resp.status} while downloading {url}")
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.content.iter_chunked(65536):
                        total += len(chunk)
                        if total > max_bytes:
                            raise FileTooLargeError(f"download exceeded limit {max_bytes} bytes")
                        chunks.append(chunk)
                    return b"".join(chunks)
            finally:
                if owns_session:
                    await client.close()

        task = asyncio.create_task(_download_once())
        self._inflight[url] = task
        try:
            return await asyncio.shield(task)
        finally:
            if self._inflight.get(url) is task:
                self._inflight.pop(url, None)

    async def download_with_bytes(
        self,
        url: str,
        *,
        kind: str = "image",
        md5_hint: str | None = None,
        persist: bool = True,
        max_bytes: int | None = None,
        filename: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> tuple[StoredFile, bytes]:
        if md5_hint:
            hit = await self.find_by_md5(md5_hint, stored_only=True)
            if hit is not None:
                blob = self.path(hit)
                if blob.exists():
                    return hit, await asyncio.get_running_loop().run_in_executor(None, blob.read_bytes)

        limit = self._max_bytes_for(kind, max_bytes)
        data = await self.fetch_bytes(url, max_bytes=limit, session=session)
        stored = await self.register_bytes(data, kind=kind, persist=persist, filename=filename)
        return stored, data

    async def download(
        self,
        url: str,
        *,
        kind: str = "image",
        md5_hint: str | None = None,
        persist: bool = True,
        max_bytes: int | None = None,
        filename: str | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> StoredFile:
        stored, _ = await self.download_with_bytes(
            url,
            kind=kind,
            md5_hint=md5_hint,
            persist=persist,
            max_bytes=max_bytes,
            filename=filename,
            session=session,
        )
        return stored

    async def get(self, file_id: int) -> StoredFile | None:
        row = await self._pool.fetchrow("SELECT * FROM files WHERE id = $1", file_id)
        return StoredFile.from_row(row) if row else None

    async def _touch(self, file_id: int) -> None:
        await self._pool.execute("UPDATE files SET last_used_at = now() WHERE id = $1", file_id)

    async def materialize(
        self,
        file_id: int,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> tuple[StoredFile, bytes]:
        record = await self.get(file_id)
        if record is None:
            raise FileMissingError(f"file_id {file_id} not found")

        blob = self.path(record)
        loop = asyncio.get_running_loop()
        if record.stored and blob.exists():
            data = await loop.run_in_executor(None, blob.read_bytes)
            await self._touch(file_id)
            return record, data

        # Attempt lazy materialization (or recovery) from attachment source URLs.
        url_rows = await self._pool.fetch(
            """
            SELECT DISTINCT ON (source_url) source_url, id
            FROM attachments
            WHERE file_id = $1 AND source_url IS NOT NULL AND source_url <> ''
            ORDER BY source_url, id DESC
            """,
            file_id,
        )
        urls = [row["source_url"] for row in sorted(url_rows, key=lambda r: int(r["id"]), reverse=True)]
        if not urls:
            if record.stored:
                raise FileMissingError(f"blob missing on disk for file_id={file_id}")
            raise FileExpiredError(f"file_id {file_id} has no downloadable source URL")

        limit = self._max_bytes_for(record.kind)
        last_error: Exception | None = None
        for url in urls:
            try:
                data = await self.fetch_bytes(url, max_bytes=limit, session=session)
            except Exception as exc:
                last_error = exc
                continue
            if hashlib.sha256(data).digest() != record.sha256:
                last_error = FileExpiredError(f"remote content mismatch for file_id={file_id}")
                continue
            stored = await self.put_bytes(data, kind=record.kind)
            return stored, data

        if record.stored:
            raise FileMissingError(f"blob missing on disk for file_id={file_id}: {last_error}")
        raise FileExpiredError(f"原图已过期或无法下载 (file_id={file_id}): {last_error}")

    async def read(self, file_id: int, *, session: aiohttp.ClientSession | None = None) -> bytes:
        _, data = await self.materialize(file_id, session=session)
        return data

    # ── Cleanup & storage stats ───────────────────────────────

    @staticmethod
    def _not_referenced_sql(tables: tuple[tuple[str, str], ...], alias: str = "f") -> str:
        if not tables:
            return "TRUE"
        clauses = [
            f"NOT EXISTS (SELECT 1 FROM {table} ref WHERE ref.{col} = {alias}.id)"
            for table, col in tables
        ]
        return " AND ".join(clauses)

    async def evict_cache(self, max_bytes: int) -> dict[str, int]:
        """Evict oldest unpinned stored blobs down to 90% of max_bytes."""
        if max_bytes <= 0:
            raise ValueError("cleanup_files_cache_max_bytes must be positive")
        unpinned = self._not_referenced_sql(PINNED_REF_TABLES, "f")
        total = int(
            await self._pool.fetchval(
                f"SELECT COALESCE(SUM(size_bytes), 0) FROM files f WHERE f.stored AND {unpinned}"
            )
            or 0
        )
        if total <= max_bytes:
            return {"evicted_count": 0, "freed_bytes": 0, "remaining_bytes": total}

        target = max_bytes * _LOW_WATERMARK_NUMERATOR // _LOW_WATERMARK_DENOMINATOR
        evicted_count = 0
        freed_bytes = 0

        while total > target:
            candidates = await self._pool.fetch(
                f"""
                SELECT f.id, f.sha256, f.size_bytes, f.last_used_at
                FROM files f
                WHERE f.stored AND {unpinned}
                ORDER BY f.last_used_at ASC, f.id ASC
                LIMIT 50
                """
            )
            if not candidates:
                break
            progressed = False
            for row in candidates:
                if total <= target:
                    break
                async with self._lock:
                    updated = await self._pool.fetchrow(
                        f"""
                        UPDATE files f
                        SET stored = false
                        WHERE f.id = $1
                          AND f.stored = true
                          AND f.last_used_at = $2
                          AND {unpinned}
                        RETURNING f.id, f.sha256, f.size_bytes
                        """,
                        row["id"],
                        row["last_used_at"],
                    )
                    if updated:
                        self.blob_path_for_hex(bytes(updated["sha256"]).hex()).unlink(missing_ok=True)
                        size = int(updated["size_bytes"])
                        total -= size
                        freed_bytes += size
                        evicted_count += 1
                        progressed = True
            if not progressed:
                break

        if evicted_count:
            logger.info(
                "file cache eviction complete: evicted=%d freed=%dB remaining=%dB",
                evicted_count,
                freed_bytes,
                max(total, 0),
            )
        return {
            "evicted_count": evicted_count,
            "freed_bytes": freed_bytes,
            "remaining_bytes": max(total, 0),
        }

    async def collect_orphans(self, *, grace_hours: int = 24) -> dict[str, int]:
        """Delete unreferenced files rows older than grace_hours and unlink their blobs."""
        all_refs = CACHE_REF_TABLES + PINNED_REF_TABLES
        unreferenced = self._not_referenced_sql(all_refs, "f")
        deleted_rows = 0
        freed_bytes = 0

        while True:
            candidates = await self._pool.fetch(
                f"""
                SELECT f.id
                FROM files f
                WHERE f.last_used_at < now() - make_interval(hours => $1)
                  AND {unreferenced}
                ORDER BY f.last_used_at ASC, f.id ASC
                LIMIT 100
                """,
                grace_hours,
            )
            if not candidates:
                break
            progressed = False
            for row in candidates:
                async with self._lock:
                    try:
                        deleted = await self._pool.fetchrow(
                            f"""
                            DELETE FROM files f
                            WHERE f.id = $1
                              AND f.last_used_at < now() - make_interval(hours => $2)
                              AND {unreferenced}
                            RETURNING f.sha256, f.stored, f.size_bytes
                            """,
                            row["id"],
                            grace_hours,
                        )
                    except asyncpg.ForeignKeyViolationError:
                        continue
                    if deleted:
                        deleted_rows += 1
                        progressed = True
                        if deleted["stored"]:
                            self.blob_path_for_hex(bytes(deleted["sha256"]).hex()).unlink(missing_ok=True)
                            freed_bytes += int(deleted["size_bytes"])
            if not progressed:
                break

        if deleted_rows:
            logger.info("file orphan GC complete: deleted_rows=%d freed=%dB", deleted_rows, freed_bytes)
        return {"deleted_rows": deleted_rows, "freed_bytes": freed_bytes}

    async def sweep_disk(
        self,
        *,
        tmp_max_age_seconds: int = 3600,
        blob_grace_seconds: int = 86400,
    ) -> dict[str, int]:
        """Remove stale tmp files and unindexed blobs on disk."""
        now = time.time()
        loop = asyncio.get_running_loop()

        def _scan_tmp() -> tuple[int, int]:
            removed = 0
            freed = 0
            if not self._tmp_dir.exists():
                return 0, 0
            for item in self._tmp_dir.iterdir():
                try:
                    stat = item.stat()
                except FileNotFoundError:
                    continue
                if item.is_file() and now - stat.st_mtime > tmp_max_age_seconds:
                    item.unlink(missing_ok=True)
                    removed += 1
                    freed += stat.st_size
            return removed, freed

        def _list_old_blobs() -> list[tuple[Path, str, int]]:
            found: list[tuple[Path, str, int]] = []
            if not self._blobs_dir.exists():
                return found
            for root, _dirs, filenames in os.walk(self._blobs_dir):
                for name in filenames:
                    p = Path(root) / name
                    try:
                        stat = p.stat()
                    except FileNotFoundError:
                        continue
                    if now - stat.st_mtime > blob_grace_seconds:
                        found.append((p, name, stat.st_size))
            return found

        tmp_removed, tmp_freed = await loop.run_in_executor(None, _scan_tmp)
        old_blobs = await loop.run_in_executor(None, _list_old_blobs)

        blobs_removed = 0
        blobs_freed = 0
        if old_blobs:
            stored_rows = await self._pool.fetch("SELECT sha256 FROM files WHERE stored = true")
            live_hashes = {bytes(row["sha256"]).hex() for row in stored_rows}
            for blob_path, name, size in old_blobs:
                if name in live_hashes:
                    continue
                async with self._lock:
                    still_live = False
                    if len(name) == 64:
                        try:
                            sha = bytes.fromhex(name)
                            still_live = bool(
                                await self._pool.fetchval(
                                    "SELECT 1 FROM files WHERE sha256 = $1 AND stored = true",
                                    sha,
                                )
                            )
                        except ValueError:
                            still_live = False
                    if not still_live:
                        blob_path.unlink(missing_ok=True)
                        blobs_removed += 1
                        blobs_freed += size

        if tmp_removed or blobs_removed:
            logger.info(
                "file disk sweep complete: tmp_removed=%d blobs_removed=%d freed=%dB",
                tmp_removed,
                blobs_removed,
                tmp_freed + blobs_freed,
            )
        return {
            "tmp_removed": tmp_removed,
            "blobs_removed": blobs_removed,
            "scanned_blobs": len(old_blobs),
            "freed_bytes": tmp_freed + blobs_freed,
        }

    async def storage_stats(self) -> dict[str, Any]:
        unpinned = self._not_referenced_sql(PINNED_REF_TABLES, "f")
        summary = await self._pool.fetchrow(
            f"""
            SELECT
                COUNT(*) AS total_rows,
                COUNT(*) FILTER (WHERE stored) AS stored_count,
                COALESCE(SUM(size_bytes) FILTER (WHERE stored), 0) AS stored_bytes,
                COUNT(*) FILTER (WHERE NOT stored) AS metadata_only_count,
                COUNT(*) FILTER (WHERE stored AND {unpinned}) AS cache_count,
                COALESCE(SUM(size_bytes) FILTER (WHERE stored AND {unpinned}), 0) AS cache_bytes
            FROM files f
            """
        )
        pinned_breakdown: dict[str, dict[str, int]] = {}
        for table, col in PINNED_REF_TABLES:
            row = await self._pool.fetchrow(
                f"""
                SELECT COUNT(*) AS count, COALESCE(SUM(distinct_files.size_bytes), 0) AS bytes
                FROM (
                    SELECT DISTINCT f.id, f.size_bytes
                    FROM files f
                    JOIN {table} ref ON ref.{col} = f.id
                    WHERE f.stored
                ) distinct_files
                """
            )
            pinned_breakdown[table] = {
                "count": int(row["count"]) if row else 0,
                "bytes": int(row["bytes"]) if row else 0,
            }

        disk = shutil.disk_usage(self._files_dir)
        return {
            "total_rows": int(summary["total_rows"]) if summary else 0,
            "stored_count": int(summary["stored_count"]) if summary else 0,
            "stored_bytes": int(summary["stored_bytes"]) if summary else 0,
            "metadata_only_count": int(summary["metadata_only_count"]) if summary else 0,
            "cache": {
                "count": int(summary["cache_count"]) if summary else 0,
                "bytes": int(summary["cache_bytes"]) if summary else 0,
            },
            "pinned": pinned_breakdown,
            "disk": {
                "path": str(self._files_dir),
                "total_bytes": disk.total,
                "used_bytes": disk.used,
                "free_bytes": disk.free,
                "min_free_bytes": self._min_free_bytes,
            },
        }
