"""工具管理 API。"""

import json

import asyncpg
from aiohttp import web

from sophos import search_providers
from sophos.tools.image_gen import (
    _DEFAULT_DESCRIPTION,
    _DEFAULT_REQUEST_TIMEOUT,
    _IMAGE_API_TYPES,
    load_image_config,
    parse_request_timeout,
    persist_image_config,
    validate_image_slots,
)
from sophos.tools.registry import UNSAFE_DISABLE_TOOLS, ToolRegistry

routes = web.RouteTableDef()

_GROUP_LABELS: dict[str, str] = {
    "messaging": "消息交互",
    "admin": "成员管理",
    "moderation": "成员管理",
    "memory": "记忆系统",
    "vision": "视觉",
    "stickers": "表情包",
    "sandbox": "沙箱任务",
    "web": "联网",
    "image_generation": "图像生成",
    "other": "其他",
}

_GROUP_ORDER: list[str] = [
    "messaging",
    "admin",
    "memory",
    "vision",
    "stickers",
    "sandbox",
    "web",
    "image_generation",
    "other",
]


def _coerce_request_timeout(value: object) -> int:
    try:
        return parse_request_timeout(value if value is not None else _DEFAULT_REQUEST_TIMEOUT)
    except ValueError as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc


@routes.get("/api/tools")
async def list_tools(request: web.Request) -> web.Response:
    """列出所有工具，按类别分组，含启用状态和描述覆盖信息。

    enabled 以 custom_tools 表为真相来源（无记录即默认启用）。
    """
    registry: ToolRegistry = request.app.get("tool_registry")  # type: ignore[assignment]
    if registry is None:
        return web.json_response({"error": "tool registry not available"}, status=500)

    pool: asyncpg.Pool = request.app["pool"]

    override_rows = await pool.fetch(
        "SELECT tool_name, description FROM tool_description_overrides",
    )
    description_overrides = {r["tool_name"]: r["description"] for r in override_rows}

    custom_rows = await pool.fetch(
        """
        SELECT name, display_name, provider_alias, model_name, api_type, send_as, config, enabled
        FROM custom_tools
        """
    )
    custom_configs = {r["name"]: dict(r) for r in custom_rows}

    tools_info = registry.get_tools_info(description_overrides=description_overrides)

    for info in tools_info:
        custom = custom_configs.get(info["name"])
        if custom is not None:
            info["enabled"] = custom["enabled"]
            raw_cfg = custom.get("config")
            if isinstance(raw_cfg, str):
                try:
                    raw_cfg = json.loads(raw_cfg)
                except json.JSONDecodeError:
                    raw_cfg = {}
            cfg_dict = raw_cfg if isinstance(raw_cfg, dict) else {}
            info["custom_config"] = {
                "display_name": custom["display_name"],
                "provider_alias": custom["provider_alias"],
                "model_name": custom["model_name"],
                "api_type": custom["api_type"],
                "send_as": custom["send_as"],
                "default_slot": cfg_dict.get("default_slot"),
                "slots": cfg_dict.get("slots") or [],
            }
        else:
            info["enabled"] = info["is_builtin"]
        if info["name"] in search_providers.TOOL_CAPABILITY:
            effective = search_providers.resolve(info["name"])
            info["search_provider"] = {
                "selected": search_providers.selection(info["name"]),
                "effective": effective.alias if effective else None,
                "options": [
                    {"alias": p["alias"], "kind": p["kind"], "keys": len(p["keys"])}
                    for p in await search_providers.list_providers()
                    if search_providers.TOOL_CAPABILITY[info["name"]]
                    in search_providers.KINDS[p["kind"]].capabilities
                ],
            }

    groups: dict[str, list[dict]] = {}
    for info in tools_info:
        groups.setdefault(info["group"], []).append(info)

    ordered_groups = []
    for group_key in _GROUP_ORDER:
        if group_key in groups:
            ordered_groups.append(
                {
                    "key": group_key,
                    "label": _GROUP_LABELS.get(group_key, group_key),
                    "tools": groups[group_key],
                }
            )
    for group_key, tools_list in groups.items():
        if group_key not in _GROUP_ORDER:
            ordered_groups.append(
                {
                    "key": group_key,
                    "label": _GROUP_LABELS.get(group_key, group_key),
                    "tools": tools_list,
                }
            )

    return web.json_response({"groups": ordered_groups})


@routes.put("/api/tools/{name}/description")
async def update_tool_description(request: web.Request) -> web.Response:
    """更新工具描述（覆盖默认值）。"""
    pool: asyncpg.Pool = request.app["pool"]
    tool_name = request.match_info["name"]
    payload = await request.json()
    description = str(payload.get("description", "")).strip()

    if not description:
        raise web.HTTPBadRequest(reason="description 不能为空")

    await pool.execute(
        """
        INSERT INTO tool_description_overrides (tool_name, description, updated_at)
        VALUES ($1, $2, now())
        ON CONFLICT (tool_name) DO UPDATE SET description = $2, updated_at = now()
        """,
        tool_name,
        description,
    )
    return web.json_response({"message": f"工具 '{tool_name}' 描述已更新"})


@routes.delete("/api/tools/{name}/description")
async def reset_tool_description(request: web.Request) -> web.Response:
    """恢复工具默认描述。"""
    pool: asyncpg.Pool = request.app["pool"]
    tool_name = request.match_info["name"]

    result = await pool.execute(
        "DELETE FROM tool_description_overrides WHERE tool_name = $1",
        tool_name,
    )
    if result == "DELETE 0":
        return web.json_response(
            {"message": f"工具 '{tool_name}' 无自定义描述"},
            status=404,
        )
    return web.json_response({"message": f"工具 '{tool_name}' 描述已恢复默认"})


@routes.put("/api/tools/{name}/enabled")
async def set_tool_enabled(request: web.Request) -> web.Response:
    """设置工具启用/禁用状态。"""
    pool: asyncpg.Pool = request.app["pool"]
    registry: ToolRegistry = request.app.get("tool_registry")  # type: ignore[assignment]
    tool_name = request.match_info["name"]
    payload = await request.json()
    enabled = bool(payload.get("enabled", True))

    if not enabled and tool_name in UNSAFE_DISABLE_TOOLS:
        raise web.HTTPBadRequest(reason=f"工具 '{tool_name}' 不可禁用")

    if registry is None:
        raise web.HTTPInternalServerError(reason="tool registry not available")
    tool = registry.get(tool_name)
    if tool is None:
        raise web.HTTPBadRequest(reason=f"工具 '{tool_name}' 不存在")

    registry.set_disabled(tool_name, not enabled)

    custom_row = await pool.fetchrow(
        "SELECT name FROM custom_tools WHERE name = $1",
        tool_name,
    )
    if custom_row:
        await pool.execute(
            "UPDATE custom_tools SET enabled = $2, updated_at = now() WHERE name = $1",
            tool_name,
            enabled,
        )
    else:
        # 内置工具首次设置 → 写一条记录跟踪启用状态
        await pool.execute(
            """
            INSERT INTO custom_tools (
                name, display_name, description, category, conversation_kinds, tool_type, enabled
            )
            VALUES ($1, $2, $3, $4, $5::jsonb, 'builtin_override', $6)
            ON CONFLICT (name) DO UPDATE SET enabled = $6, updated_at = now()
            """,
            tool_name,
            tool.name,
            tool.description,
            tool.category,
            json.dumps(sorted(tool.conversation_kinds) if tool.conversation_kinds is not None else []),
            enabled,
        )

    from sophos.pipeline import _invalidate_tool_disabled_cache

    _invalidate_tool_disabled_cache()

    return web.json_response(
        {
            "message": f"工具 '{tool_name}' 已{'启用' if enabled else '禁用'}",
        }
    )


@routes.get("/api/tools/image-generation")
async def get_image_generation_config(request: web.Request) -> web.Response:
    """获取图像生成工具配置。"""
    pool: asyncpg.Pool = request.app["pool"]
    config = await load_image_config(pool)

    provider_rows = await pool.fetch("SELECT alias, models FROM llm_providers ORDER BY created_at")
    available_providers: list[str] = []
    provider_models: dict[str, list[str]] = {}
    for row in provider_rows:
        available_providers.append(row["alias"])
        models = row["models"]
        if isinstance(models, str):
            models = json.loads(models)
        provider_models[row["alias"]] = models or []
    config["available_providers"] = available_providers
    config["provider_models"] = provider_models

    return web.json_response({"config": config})


@routes.put("/api/tools/image-generation")
async def update_image_generation_config(request: web.Request) -> web.Response:
    """更新图像生成工具配置（支持多槽位与单槽位兼容载荷）。"""
    pool: asyncpg.Pool = request.app["pool"]
    payload = await request.json()

    send_as = payload.get("send_as", "image_url")
    description = payload.get("description") or _DEFAULT_DESCRIPTION
    enabled = bool(payload.get("enabled", False))

    if "slots" in payload:
        try:
            slots = validate_image_slots(payload.get("slots"))
        except ValueError as exc:
            raise web.HTTPBadRequest(reason=str(exc)) from exc

        for slot in slots:
            exists = await pool.fetchval(
                "SELECT 1 FROM llm_providers WHERE alias = $1",
                slot["provider_alias"],
            )
            if not exists:
                raise web.HTTPBadRequest(reason=f"供应商 '{slot['provider_alias']}' 不存在")

        await persist_image_config(
            pool,
            {
                "slots": slots,
                "default_slot": payload.get("default_slot"),
                "send_as": send_as,
                "description": description,
                "enabled": enabled,
            },
        )
        return web.json_response({"message": "图像生成工具配置已更新"})

    provider_alias = payload.get("provider_alias") or None
    model_name = payload.get("model_name") or None
    api_type = payload.get("api_type", "openai")
    request_timeout = _coerce_request_timeout(payload.get("request_timeout"))

    if api_type not in _IMAGE_API_TYPES:
        raise web.HTTPBadRequest(reason="api_type 必须是 openai 或 gemini")

    if provider_alias:
        exists = await pool.fetchval(
            "SELECT 1 FROM llm_providers WHERE alias = $1",
            provider_alias,
        )
        if not exists:
            raise web.HTTPBadRequest(reason=f"供应商 '{provider_alias}' 不存在")

    await persist_image_config(
        pool,
        {
            "provider_alias": provider_alias,
            "model_name": model_name,
            "api_type": api_type,
            "send_as": send_as,
            "description": description,
            "request_timeout": request_timeout,
            "enabled": enabled,
        },
    )

    return web.json_response({"message": "图像生成工具配置已更新"})


@routes.put("/api/tools/{name}/search-provider")
async def set_tool_search_provider(request: web.Request) -> web.Response:
    """选择联网工具使用的搜索服务商；provider_alias 为空表示自动选择。"""
    pool: asyncpg.Pool = request.app["pool"]
    registry: ToolRegistry = request.app.get("tool_registry")  # type: ignore[assignment]
    tool_name = request.match_info["name"]
    payload = await request.json()
    alias = payload.get("provider_alias") or None
    try:
        search_providers.validate_selection(tool_name, alias)
    except (LookupError, ValueError) as exc:
        raise web.HTTPBadRequest(reason=str(exc)) from exc
    tool = registry.get(tool_name) if registry is not None else None
    if tool is None:
        raise web.HTTPBadRequest(reason=f"工具 '{tool_name}' 不存在")

    await pool.execute(
        """
        INSERT INTO custom_tools (
            name, display_name, description, category, conversation_kinds, tool_type, provider_alias, enabled
        )
        VALUES ($1, $1, $2, $3, '[]'::jsonb, 'builtin_override', $4, true)
        ON CONFLICT (name) DO UPDATE SET provider_alias = $4, updated_at = now()
        """,
        tool_name,
        tool.description,
        tool.category,
        alias,
    )
    await search_providers.reload()
    return web.json_response({"message": f"工具 '{tool_name}' 的搜索服务商已更新"})
