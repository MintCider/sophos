"""Sophos — Application entry point."""

import asyncio
import json
import logging
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any, override
from zoneinfo import ZoneInfo

import aiohttp
from aiohttp import web

from sophos import observability, permission, prompts, runtime_config, search_providers
from sophos.adapter_router import AdapterRouter
from sophos.api import create_app
from sophos.avatars import AvatarService, run_avatar_refresh_loop
from sophos.cleanup import run_cleanup_loop
from sophos.config import settings
from sophos.db import close_db, init_db
from sophos.file_store import FileStore
from sophos.llm.provider_manager import ProviderManager
from sophos.memory.store import MemoryStore
from sophos.message_store import MessageStore
from sophos.messaging import MessageService
from sophos.onebot_adapter import OneBot11Adapter
from sophos.onebot_api import OneBotAPI
from sophos.pipeline import INGEST_STAGES, RESPONSE_STAGES, Pipeline, PipelineContext, _get_registry
from sophos.platform import PlatformAdapter
from sophos.platform_store import PlatformStore
from sophos.sandbox import ExecutorService, SandboxClient, fail_interrupted_sandbox_tasks
from sophos.stickers import StickerStore
from sophos.tools.image_gen import fail_interrupted_image_generations, init_image_config
from sophos.wakeup import WakeupService

logger = logging.getLogger("sophos")

_ingest = Pipeline(INGEST_STAGES)
_response = Pipeline(RESPONSE_STAGES)


async def handle_event(
    adapter: PlatformAdapter,
    event: dict[str, Any],
    message_service: MessageService,
    store: MessageStore,
    provider_mgr: ProviderManager,
    session: aiohttp.ClientSession,
    memory_store: MemoryStore | None = None,
    file_store: FileStore | None = None,
    avatar_service: AvatarService | None = None,
    sticker_store: StickerStore | None = None,
    executor_service: ExecutorService | None = None,
) -> None:
    """Normalize and process one platform event through the core pipeline."""
    message = await adapter.normalize_event(event)
    if message is None:
        return
    ctx = PipelineContext.from_event(
        message,
        adapter,
        message_service,
        store,
        provider_mgr,
        session,
        file_store=file_store,
        avatar_service=avatar_service,
        sticker_store=sticker_store,
        executor_service=executor_service,
    )
    if memory_store is not None:
        ctx.state["memory_store"] = memory_store
    with observability.scope(conversation_id=ctx.conversation_id):
        await _ingest.run(ctx)
        await _response.run(ctx)


async def ws_loop(
    store: MessageStore,
    platform_store: PlatformStore,
    router: AdapterRouter,
    message_service: MessageService,
    provider_mgr: ProviderManager,
    memory_store: MemoryStore | None = None,
    file_store: FileStore | None = None,
    avatar_service: AvatarService | None = None,
    sticker_store: StickerStore | None = None,
    executor_service: ExecutorService | None = None,
) -> None:
    """连接 OneBot 11 WebSocket（NapCat、SnowLuma 等）并持续监听消息。"""
    ws_url = settings.onebot_ws_url
    ws_token = settings.onebot_ws_token
    headers = {"Authorization": f"Bearer {ws_token}"} if ws_token else {}

    async def setup_adapter(api: OneBotAPI, ws: aiohttp.ClientWebSocketResponse) -> OneBot11Adapter:
        try:
            login = await api.call("get_login_info")
            version = await api.call("get_version_info")
            adapter = await OneBot11Adapter.create(
                api=api,
                platform_store=platform_store,
                self_external_id=str(login["user_id"]),
                implementation=str(version.get("app_name") or "unknown"),
                display_name=settings.bot_nickname or str(login.get("nickname") or ""),
                file_store=file_store,
            )
        except Exception:
            logger.exception("OneBot adapter setup failed; reconnecting")
            await ws.close()
            raise
        router.register(adapter)
        logger.info(
            "OneBot adapter ready: account=%s implementation=%s %s (binding %s)",
            login["user_id"],
            version.get("app_name"),
            version.get("app_version", ""),
            adapter.binding_id,
        )
        return adapter

    async def dispatch_event(adapter_task: asyncio.Task[OneBot11Adapter], event: dict[str, Any]) -> None:
        try:
            adapter = await adapter_task
        except Exception:
            return  # setup failure is logged once and triggers a reconnect
        await handle_event(
            adapter,
            event,
            message_service,
            store,
            provider_mgr,
            session,
            memory_store=memory_store,
            file_store=file_store,
            avatar_service=avatar_service,
            sticker_store=sticker_store,
            executor_service=executor_service,
        )

    async with aiohttp.ClientSession() as session:
        while True:
            api: OneBotAPI | None = None
            adapter_task: asyncio.Task[OneBot11Adapter] | None = None
            try:
                logger.info("Connecting to %s ...", ws_url)
                async with session.ws_connect(ws_url, headers=headers) as ws:
                    logger.info("Connected!")
                    api = OneBotAPI(ws)
                    # Setup needs API responses, which only arrive through the read loop below.
                    adapter_task = asyncio.create_task(setup_adapter(api, ws))

                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.TEXT:
                            data: dict[str, Any] = json.loads(msg.data)
                            logger.log(5, "WS ← %s", msg.data)

                            # 分流：API 响应 → 填充 Future；事件 → 返回给我们处理
                            event = api.dispatch(data)
                            if event is not None:
                                # 事件处理放到独立 Task，不阻塞 WS 读取循环
                                asyncio.create_task(dispatch_event(adapter_task, event))

                        elif msg.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                            logger.warning("WebSocket closed or error: %s", msg.data)
                            break
            except (aiohttp.ClientError, ConnectionError, OSError) as e:
                logger.warning("Connection failed: %s. Retrying in 5s...", e)
            finally:
                if adapter_task is not None:
                    if adapter_task.done() and not adapter_task.cancelled() and adapter_task.exception() is None:
                        router.unregister(adapter_task.result())
                    else:
                        adapter_task.cancel()
                if api is not None:
                    api.cancel_all("connection closed")

            await asyncio.sleep(5)  # 断线重连间隔


async def start() -> None:
    """Boot the application."""
    logger.info("Sophos is starting...")

    # 初始化数据库（建表 + 连接池）
    pool = await init_db()
    await observability.init(pool)
    file_store = FileStore(pool, data_dir=settings.data_dir)
    store = MessageStore(pool)
    platform_store = PlatformStore(pool)
    router = AdapterRouter()
    avatar_service = AvatarService(pool, file_store, adapter_router=router)
    sticker_store = StickerStore(pool, file_store)
    message_service = MessageService(store, platform_store, router, file_store=file_store)
    interrupted = await store.fail_interrupted_enrichments()
    if interrupted:
        logger.warning("Marked %d interrupted enrichment message(s) as failed", interrupted)
    interrupted_imgs = await fail_interrupted_image_generations(pool)
    if interrupted_imgs:
        logger.warning("Marked %d interrupted image generation task(s) as failed", interrupted_imgs)
    interrupted_sb = await fail_interrupted_sandbox_tasks(pool)
    if interrupted_sb:
        logger.warning("Marked %d interrupted sandbox task(s) as interrupted", interrupted_sb)

    # 初始化运行时配置
    await runtime_config.init(pool)
    await prompts.init(pool)
    await permission.init(pool)
    await search_providers.init(pool)
    await init_image_config(pool)

    # 初始化 LLM provider 管理器
    provider_mgr = ProviderManager(pool)
    await provider_mgr.init()

    # 初始化记忆存储
    memory_store = MemoryStore(pool, provider_mgr.get_embedding_provider())

    # 初始化通用异步唤醒与沙箱执行器
    wakeup_service = WakeupService(
        pool=pool,
        store=store,
        platform_store=platform_store,
        router=router,
        message_service=message_service,
        provider_mgr=provider_mgr,
        memory_store=memory_store,
        file_store=file_store,
        avatar_service=avatar_service,
        sticker_store=sticker_store,
    )
    sandbox_client = SandboxClient()
    executor_service = ExecutorService(
        pool=pool,
        file_store=file_store,
        provider_mgr=provider_mgr,
        sandbox_client=sandbox_client,
        wakeup_service=wakeup_service,
    )
    wakeup_service.set_executor_service(executor_service)
    recovered_wakeups = await wakeup_service.recover_pending()
    if recovered_wakeups:
        logger.info("Scheduled recovery for %d conversation(s) with pending wakeups", recovered_wakeups)

    # 启动 HTTP API server（非阻塞）
    app = await create_app(
        pool=pool,
        provider_mgr=provider_mgr,
        memory_store=memory_store,
        tool_registry=_get_registry(),
        adapter_router=router,
        file_store=file_store,
        avatar_service=avatar_service,
        sticker_store=sticker_store,
        executor_service=executor_service,
        wakeup_service=wakeup_service,
    )
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, settings.api_host, settings.api_port)
    await site.start()
    logger.info("API server listening on %s:%d", settings.api_host, settings.api_port)

    # 启动后台数据清理与头像增量刷新任务
    cleanup_task = asyncio.create_task(run_cleanup_loop(pool, file_store=file_store))
    avatar_task = asyncio.create_task(run_avatar_refresh_loop(avatar_service))

    try:
        await ws_loop(
            store,
            platform_store,
            router,
            message_service,
            provider_mgr,
            memory_store=memory_store,
            file_store=file_store,
            avatar_service=avatar_service,
            sticker_store=sticker_store,
            executor_service=executor_service,
        )
    finally:
        avatar_task.cancel()
        cleanup_task.cancel()
        await executor_service.close()
        await wakeup_service.close()
        await runner.cleanup()
        await provider_mgr.close()
        await close_db()


def main() -> None:
    """CLI entry point."""
    # ── 日志配置 ──────────────────────────────────────────
    # 自定义 TRACE 级别（比 DEBUG 更低，记录完整 prompt/response）
    trace_level = 5
    logging.addLevelName(trace_level, "TRACE")

    # 控制台：INFO 级别，人类可读
    # 文件：  TRACE 级别，包含完整 LLM 请求/响应
    log_fmt = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"

    class _TzFormatter(logging.Formatter):
        """用配置时区替代本地时间的 Formatter。"""

        _tz = ZoneInfo(settings.timezone)

        @override
        def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
            dt = datetime.fromtimestamp(record.created, tz=self._tz)
            if datefmt:
                return dt.strftime(datefmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S") + f",{int(record.msecs):03d}"

    root_logger = logging.getLogger()
    root_logger.setLevel(trace_level)

    # 控制台 handler
    console_handler = logging.StreamHandler()
    console_handler.setLevel(logging.INFO)
    console_handler.setFormatter(_TzFormatter(log_fmt))
    root_logger.addHandler(console_handler)

    # 文件 handler
    log_dir = Path("logs")
    log_dir.mkdir(exist_ok=True)
    file_handler = RotatingFileHandler(
        log_dir / "sophos.log",
        maxBytes=settings.log_max_bytes,
        backupCount=settings.log_backup_count,
        encoding="utf-8",
    )
    file_handler.setLevel(trace_level)
    file_handler.setFormatter(_TzFormatter(log_fmt))
    root_logger.addHandler(file_handler)

    # 压制 aiohttp access log（每个 HTTP 请求都输出 INFO，WebUI 连上就刷屏）
    logging.getLogger("aiohttp.access").setLevel(logging.WARNING)

    try:
        asyncio.run(start())
    except KeyboardInterrupt:
        logger.info("Shutting down.")


if __name__ == "__main__":
    main()
