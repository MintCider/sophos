"""WebUI API 应用工厂。"""

import aiohttp_cors
import asyncpg
from aiohttp import web

from sophos.adapter_router import AdapterRouter
from sophos.api.frontend import setup_frontend_routes
from sophos.api.middleware import auth_middleware, error_middleware
from sophos.api.routes import setup_routes
from sophos.avatars import AvatarService
from sophos.file_store import FileStore
from sophos.llm.provider_manager import ProviderManager
from sophos.memory.store import MemoryStore
from sophos.sandbox import ExecutorService
from sophos.stickers import StickerStore
from sophos.tools.registry import ToolRegistry
from sophos.wakeup import WakeupService


async def create_app(
    *,
    pool: asyncpg.Pool,
    provider_mgr: ProviderManager,
    memory_store: MemoryStore | None,
    tool_registry: ToolRegistry | None = None,
    adapter_router: AdapterRouter | None = None,
    file_store: FileStore | None = None,
    avatar_service: AvatarService | None = None,
    sticker_store: StickerStore | None = None,
    executor_service: ExecutorService | None = None,
    wakeup_service: WakeupService | None = None,
) -> web.Application:
    """创建并配置 aiohttp 应用。"""
    app = web.Application(middlewares=[error_middleware, auth_middleware])

    # 依赖注入到 app context，handler 通过 request.app["xxx"] 访问
    app["pool"] = pool
    app["provider_mgr"] = provider_mgr
    app["memory_store"] = memory_store
    app["tool_registry"] = tool_registry
    app["adapter_router"] = adapter_router
    app["file_store"] = file_store
    app["avatar_service"] = avatar_service
    app["sticker_store"] = sticker_store
    app["executor_service"] = executor_service
    app["wakeup_service"] = wakeup_service

    # CORS — 开发阶段 Vite(5173) → API(8080) 跨域
    cors = aiohttp_cors.setup(
        app,
        defaults={
            "*": aiohttp_cors.ResourceOptions(
                allow_credentials=True,
                expose_headers="*",
                allow_headers="*",
                allow_methods="*",
            )
        },
    )

    setup_routes(app, cors)
    setup_frontend_routes(app)
    return app
