"""General-purpose async proactive wakeup service for Sophos.

Used by background Executor task completions today, and designed to be reused
directly by scheduled jobs, reminders, and life-state simulation.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, Literal

import aiohttp
import asyncpg

from sophos import observability
from sophos.platform import Capability, MessageEvent
from sophos.trigger_engine import get_trigger_engine

if TYPE_CHECKING:
    from sophos.adapter_router import AdapterRouter
    from sophos.avatars import AvatarService
    from sophos.file_store import FileStore
    from sophos.llm.provider_manager import ProviderManager
    from sophos.memory.store import MemoryStore
    from sophos.message_store import MessageStore
    from sophos.messaging import MessageService
    from sophos.platform_store import PlatformStore
    from sophos.stickers import StickerStore

logger = logging.getLogger(__name__)

MAX_WAKEUP_DEPTH = 2
_DEFAULT_COALESCE_SECONDS = 1.2


@dataclass(frozen=True, slots=True)
class WakeupEvent:
    source: str
    conversation_id: int
    payload: dict[str, Any]
    trigger_user_id: int | None = None
    priority: Literal["high", "low"] = "high"
    entry_node: str = "actor"
    coalesce_key: str | None = None
    wakeup_depth: int = 0
    expires_at: datetime | None = None


def format_wakeup_block(events: list[dict[str, Any]]) -> str:
    """Format one or more coalesced wakeup events into a concise turn_blocks section."""
    sections: list[str] = []
    for ev in events:
        source = str(ev.get("source") or "system")
        payload = ev.get("payload") or {}
        if isinstance(payload, str):
            try:
                payload = json.loads(payload)
            except json.JSONDecodeError:
                payload = {"summary": payload}

        if source == "task_done":
            task_id = payload.get("task_id", "")
            status = payload.get("status", "completed")
            goal = payload.get("goal", "")
            brief = payload.get("brief") or payload.get("summary") or ""
            error = payload.get("error") or ""
            duration_s = payload.get("duration_seconds")
            reply_mid = payload.get("reply_to_message_id")
            artifacts = payload.get("artifacts") or []
            changes = payload.get("workspace_changes") or []

            header = f"[主动唤醒 · 后台任务 {task_id}]"
            lines = [header]
            if goal:
                lines.append(f"目标：{goal}")
            dur_str = f"（耗时 {duration_s:.1f}s）" if isinstance(duration_s, (int, float)) else ""
            lines.append(f"状态：{status}{dur_str}")
            if brief:
                lines.append(f"结果摘要：{brief}")
            if error:
                lines.append(f"错误：{error}")
            if artifacts:
                art_parts = []
                for art in artifacts:
                    fid = art.get("file_id")
                    name = art.get("filename") or art.get("path") or ""
                    kind = art.get("kind") or "file"
                    summary = art.get("summary") or ""
                    tag = f"#f{fid}" if fid is not None else ""
                    desc = f"{tag} ({name}, {kind})"
                    if summary:
                        desc += f" - {summary}"
                    art_parts.append(desc)
                lines.append("产出文件：" + "；".join(art_parts))
            if changes:
                lines.append("工作区变更：" + ", ".join(str(p) for p in changes[:10]))
            if reply_mid:
                lines.append(f"原请求消息：#{reply_mid}")
            sections.append("\n".join(lines))
        else:
            title = payload.get("title") or source
            summary = payload.get("summary") or payload.get("message") or json.dumps(payload, ensure_ascii=False)
            sections.append(f"[主动唤醒 · {title}]\n{summary}")

    sections.append(
        "（你因上述事件被主动唤醒。请结合最新聊天上下文自然回应；"
        "若群聊已切话题可引用原消息说明；若无需打扰可调用 finish_without_reply。）"
    )
    return "\n\n".join(sections)


class WakeupService:
    """Coalesces and dispatches asynchronous proactive wakeups safely behind conversation locks."""

    def __init__(
        self,
        *,
        pool: asyncpg.Pool,
        store: MessageStore,
        platform_store: PlatformStore,
        router: AdapterRouter,
        message_service: MessageService,
        provider_mgr: ProviderManager,
        memory_store: MemoryStore | None = None,
        file_store: FileStore | None = None,
        avatar_service: AvatarService | None = None,
        sticker_store: StickerStore | None = None,
        coalesce_seconds: float = _DEFAULT_COALESCE_SECONDS,
    ) -> None:
        self._pool = pool
        self._store = store
        self._platform_store = platform_store
        self._router = router
        self._message_service = message_service
        self._provider_mgr = provider_mgr
        self._memory_store = memory_store
        self._file_store = file_store
        self._avatar_service = avatar_service
        self._sticker_store = sticker_store
        self._coalesce_seconds = coalesce_seconds
        self._executor_service: Any = None
        self._workers: dict[int, asyncio.Task[None]] = {}
        self._session: aiohttp.ClientSession | None = None

    def set_executor_service(self, executor_service: Any) -> None:
        self._executor_service = executor_service

    async def close(self) -> None:
        for task in list(self._workers.values()):
            task.cancel()
        self._workers.clear()
        if self._session is not None and not self._session.closed:
            await self._session.close()
            self._session = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        return self._session

    async def enqueue(self, event: WakeupEvent) -> int:
        """Persist a wakeup event and ensure a per-conversation worker is scheduled."""
        event_id = int(
            await self._pool.fetchval(
                """
                INSERT INTO wakeup_events (
                    source, conversation_id, trigger_user_id, priority, entry_node,
                    coalesce_key, wakeup_depth, status, payload, expires_at
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, 'pending', $8::jsonb, $9)
                RETURNING id
                """,
                event.source,
                event.conversation_id,
                event.trigger_user_id,
                event.priority,
                event.entry_node,
                event.coalesce_key,
                event.wakeup_depth,
                json.dumps(event.payload, ensure_ascii=False),
                event.expires_at,
            )
        )
        self._ensure_worker(event.conversation_id)
        logger.info(
            "Enqueued wakeup id=%d source=%s conv=%d priority=%s depth=%d",
            event_id,
            event.source,
            event.conversation_id,
            event.priority,
            event.wakeup_depth,
        )
        return event_id

    async def recover_pending(self) -> int:
        """Resume any unconsumed non-expired high-priority wakeups left from before restart."""
        await self._pool.execute(
            """
            UPDATE wakeup_events
            SET status = 'expired', processed_at = now()
            WHERE status IN ('pending', 'processing')
              AND (expires_at IS NOT NULL AND expires_at < now())
            """
        )
        await self._pool.execute(
            """
            UPDATE wakeup_events
            SET status = 'pending'
            WHERE status = 'processing' AND priority = 'high'
            """
        )
        rows = await self._pool.fetch(
            """
            SELECT DISTINCT conversation_id
            FROM wakeup_events
            WHERE status = 'pending' AND priority = 'high'
            """
        )
        for row in rows:
            self._ensure_worker(int(row["conversation_id"]))
        return len(rows)

    def _ensure_worker(self, conversation_id: int) -> None:
        existing = self._workers.get(conversation_id)
        if existing is not None and not existing.done():
            return
        task = asyncio.create_task(self._conversation_worker(conversation_id))
        self._workers[conversation_id] = task
        task.add_done_callback(lambda _t, cid=conversation_id: self._workers.pop(cid, None))

    async def _claim_pending(self, conversation_id: int) -> list[dict[str, Any]]:
        await self._pool.execute(
            """
            UPDATE wakeup_events
            SET status = 'expired', processed_at = now()
            WHERE conversation_id = $1
              AND status = 'pending'
              AND expires_at IS NOT NULL
              AND expires_at < now()
            """,
            conversation_id,
        )
        rows = await self._pool.fetch(
            """
            UPDATE wakeup_events
            SET status = 'processing'
            WHERE id IN (
                SELECT id FROM wakeup_events
                WHERE conversation_id = $1 AND status = 'pending'
                ORDER BY created_at ASC, id ASC
                LIMIT 10
            )
            RETURNING *
            """,
            conversation_id,
        )
        return [dict(r) for r in rows]

    async def _mark_events(self, ids: list[int], status: str) -> None:
        if not ids:
            return
        await self._pool.execute(
            """
            UPDATE wakeup_events
            SET status = $2, processed_at = CASE WHEN $2 = 'pending' THEN NULL ELSE now() END
            WHERE id = ANY($1::bigint[])
            """,
            ids,
            status,
        )

    async def _conversation_worker(self, conversation_id: int) -> None:
        engine = get_trigger_engine()
        lock = engine.get_conversation_lock(conversation_id)

        while True:
            if self._coalesce_seconds > 0:
                await asyncio.sleep(self._coalesce_seconds)

            async with lock:
                events = await self._claim_pending(conversation_id)
                if not events:
                    return

                event_ids = [int(e["id"]) for e in events]
                has_high = any(e["priority"] == "high" for e in events)
                if not has_high and not engine.try_consume_conversation_bucket(conversation_id):
                    logger.debug("Low-priority wakeup rate-limited for conv=%d", conversation_id)
                    await self._mark_events(event_ids, "expired")
                    continue

                conversation = await self._platform_store.get_conversation(conversation_id)
                if conversation is None:
                    await self._mark_events(event_ids, "failed")
                    continue

                try:
                    adapter = self._router.for_account(conversation.account_id, Capability.MESSAGE_SEND)
                except Exception as exc:
                    logger.warning("Adapter unavailable for wakeup conv=%d: %s", conversation_id, exc)
                    await self._mark_events(event_ids, "pending")
                    await asyncio.sleep(5.0)
                    continue

                trigger_user_id: int | None = None
                for ev in reversed(events):
                    if ev.get("trigger_user_id") is not None:
                        trigger_user_id = int(ev["trigger_user_id"])
                        break
                effective_user_id = trigger_user_id if trigger_user_id is not None else adapter.self_identity.user_id
                entry_node = "collector" if any(e.get("entry_node") == "collector" for e in events) else "actor"
                wakeup_depth = max(int(e.get("wakeup_depth") or 0) for e in events) + 1
                wakeup_block = format_wakeup_block(events)

                synthetic = MessageEvent(
                    adapter_binding_id=adapter.binding_id,
                    account_id=conversation.account_id,
                    conversation=conversation,
                    sender=adapter.self_identity,
                    self_identity=adapter.self_identity,
                    external_message_id="",
                    segments=[],
                    plain_text="",
                    occurred_at=datetime.now(UTC),
                    source="system",
                    raw_payload={},
                )

                from sophos.pipeline import PipelineContext, _handle_llm_trigger

                ctx = PipelineContext(
                    message=synthetic,
                    self_user_id=adapter.self_identity.user_id,
                    user_id=effective_user_id,
                    conversation_id=conversation_id,
                    segments=[],
                    text="",
                    adapter=adapter,  # type: ignore[arg-type]
                    message_service=self._message_service,
                    store=self._store,
                    provider_mgr=self._provider_mgr,
                    session=self._get_session(),
                    file_store=self._file_store,
                    avatar_service=self._avatar_service,
                    sticker_store=self._sticker_store,
                    executor_service=self._executor_service,
                )
                if self._memory_store is not None:
                    ctx.state["memory_store"] = self._memory_store
                ctx.state["extra_turn_blocks"] = [wakeup_block]
                ctx.state["entry_node_override"] = entry_node
                ctx.state["wakeup_depth"] = wakeup_depth
                ctx.state["wakeup_trigger_user_id"] = trigger_user_id

                trace = observability.ResponseTrace()
                obs_event_id = await observability.trigger_event(conversation_id, "wakeup", None)
                try:
                    with observability.scope(
                        conversation_id=conversation_id,
                        trigger_event_id=obs_event_id,
                        response=trace,
                    ):
                        await observability.update_trigger(obs_event_id, status="responding")
                        await _handle_llm_trigger(ctx)
                    await self._mark_events(event_ids, "done")
                    status = "replied" if trace.sent_count else "no_reply"
                    await observability.update_trigger(
                        obs_event_id,
                        status=status,
                        sent_count=trace.sent_count,
                        run_id=trace.run_id,
                    )
                except Exception as exc:
                    trace.failed = True
                    await observability.record_error("wakeup", exc)
                    await observability.update_trigger(obs_event_id, status="failed", run_id=trace.run_id)
                    await self._mark_events(event_ids, "failed")
                    logger.exception("Wakeup execution failed for conv=%d", conversation_id)
