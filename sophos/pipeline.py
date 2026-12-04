"""Pipeline — 中间件风格的消息处理链。

Stage 通过 next() 回调串联，不调用 next() 即终止后续 stage。
"""

import asyncio
import json
import logging
import random
import re
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

import aiohttp
import asyncpg

from sophos import observability, prompts, runtime_config, search_providers, trigger
from sophos.agent import (
    AgentTool,
    LLMNodeExecutor,
    LLMWorkflowContext,
    WorkflowEngine,
    WorkflowRun,
    transcript_from_messages,
)
from sophos.agent.config import load_active_workflow
from sophos.agent.runs import get_run_tracker
from sophos.agent.workflow import NodeSpec
from sophos.avatars import AvatarService, build_avatar_change_notice
from sophos.commands import (
    CommandContext,
    handle_bot_command,
    handle_config_command,
    handle_help_command,
    handle_llm_command,
    handle_memory_command,
    handle_perm_command,
    handle_prompt_command,
    handle_tools_command,
    handle_trigger_command,
)
from sophos.config import settings
from sophos.db import get_pool
from sophos.enrichment import get_enrichment_registry
from sophos.file_store import FileStore
from sophos.identity_prompt import build_prompt_values, format_turn_runtime_block
from sophos.llm.context import (
    build_messages_from_rows,
    format_image_descriptions,
    format_new_messages,
    format_timestamp,
    get_display_name,
)
from sophos.llm.provider_manager import ProviderManager
from sophos.memory.association import auto_retrieve, format_association_block
from sophos.memory.profile import build_core_profile_block, build_user_profile_block
from sophos.message_store import MessageStore
from sophos.messaging import MessageService
from sophos.platform import ConversationKind, MessageEvent, PlatformAdapter, SendMessageRequest
from sophos.sandbox import ExecutorService
from sophos.stickers import StickerStore, format_top_stickers_block
from sophos.tools.avatars import AVATAR_TOOLS
from sophos.tools.conversation_admin import CONVERSATION_ADMIN_TOOLS
from sophos.tools.image_assets import IMAGE_ASSET_TOOLS
from sophos.tools.image_gen import IMAGE_GEN_TOOLS
from sophos.tools.memory import MEMORY_TOOLS
from sophos.tools.messaging import ALL_MESSAGING_TOOLS
from sophos.tools.registry import ToolRegistry
from sophos.tools.sandbox import SANDBOX_TOOL_NAMES, SANDBOX_TOOLS
from sophos.tools.stickers import STICKER_TOOLS
from sophos.tools.vision import VISION_TOOLS
from sophos.tools.web import WEB_TOOLS
from sophos.vision import process_message_images
from sophos.wakeup import MAX_WAKEUP_DEPTH

logger = logging.getLogger("sophos")

NextFn = Callable[[], Awaitable[None]]


@dataclass
class PipelineContext:
    """Pipeline 执行上下文，在 stage 之间传递。"""

    # ── 事件数据 ──
    message: MessageEvent
    self_user_id: int
    user_id: int
    conversation_id: int
    segments: list[dict[str, Any]]
    text: str

    # ── 依赖注入 ──
    adapter: PlatformAdapter
    message_service: MessageService
    store: MessageStore
    provider_mgr: ProviderManager
    session: aiohttp.ClientSession
    file_store: FileStore | None = None
    avatar_service: AvatarService | None = None
    sticker_store: StickerStore | None = None
    executor_service: ExecutorService | None = None

    # ── 可变状态（stage 间共享）──
    state: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_event(
        cls,
        message: MessageEvent,
        adapter: PlatformAdapter,
        message_service: MessageService,
        store: MessageStore,
        provider_mgr: ProviderManager,
        session: aiohttp.ClientSession,
        file_store: FileStore | None = None,
        avatar_service: AvatarService | None = None,
        sticker_store: StickerStore | None = None,
        executor_service: ExecutorService | None = None,
    ) -> "PipelineContext":
        """从适配器规范化消息构建内部上下文。"""
        segments = message.segments
        text = "".join(seg["data"]["text"] for seg in segments if seg.get("type") == "text").strip()
        return cls(
            message=message,
            self_user_id=message.self_identity.user_id,
            user_id=message.sender.user_id,
            conversation_id=message.conversation.conversation_id,
            segments=segments,
            text=text,
            adapter=adapter,
            message_service=message_service,
            store=store,
            provider_mgr=provider_mgr,
            session=session,
            file_store=file_store,
            avatar_service=avatar_service,
            sticker_store=sticker_store,
            executor_service=executor_service,
        )


# ── Stage ABC ────────────────────────────────────────────────


class Stage(ABC):
    """Pipeline stage 抽象基类。

    不调用 next() 即终止后续 stage（短路）。
    """

    @property
    @abstractmethod
    def name(self) -> str:
        """唯一标识。"""
        ...

    @property
    @abstractmethod
    def description(self) -> str:
        """一句话描述（给 WebUI 展示）。"""
        ...

    @property
    def enabled(self) -> bool:
        """是否启用。默认 True，WebUI 可覆盖。"""
        return True

    @abstractmethod
    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        """执行 stage 逻辑。调用 await next_stage() 继续链。"""
        ...


# ── Pipeline Runner ──────────────────────────────────────────


class Pipeline:
    """Stage 链式执行器。"""

    def __init__(self, stages: list[Stage] | None = None) -> None:
        self._stages: list[Stage] = list(stages) if stages else []

    def add(self, stage: Stage) -> "Pipeline":
        """添加 stage 到末尾。返回 self 支持链式调用。"""
        self._stages.append(stage)
        return self

    @property
    def stages(self) -> list[Stage]:
        return list(self._stages)

    async def run(self, ctx: PipelineContext) -> None:
        """执行 pipeline。跳过 disabled stage，异常终止链。"""
        active = [s for s in self._stages if s.enabled]

        async def _run_at(index: int) -> None:
            if index >= len(active):
                return
            stage = active[index]
            logger.debug("Pipeline: entering stage '%s'", stage.name)
            try:
                await stage.execute(ctx, lambda: _run_at(index + 1))
            except Exception as exc:
                await observability.record_error(f"pipeline:{stage.name}", exc)
                logger.exception("Stage '%s' failed", stage.name)

        await _run_at(0)


# ── 辅助函数（从 main.py 迁移）─────────────────────────────


async def _process_event_images(
    ctx: PipelineContext,
) -> None:
    """处理消息中的图片段：下载 → 哈希 → VLM 识别 → 写入 extra。"""
    if not any(seg.get("type") == "image" for seg in ctx.segments):
        return

    vision_provider = ctx.provider_mgr.get_vision_provider()
    pool = ctx.store.pool

    context_messages: list[dict[str, Any]] | None = None
    vision_limit = runtime_config.get("vision_context_messages")
    if vision_limit > 0:
        rows = await ctx.store.get_context(
            conversation_id=ctx.conversation_id,
            limit=vision_limit,
            anchor_scope="vision",
            high_limit=max(vision_limit, vision_limit * 2),
        )
        if rows:
            context_messages = [
                {"role": "user", "content": r.get("plain_text", "")} for r in rows if r.get("plain_text")
            ]

    message_id = ctx.state.get("message_row_id")

    async def _mark_streaming() -> None:
        if message_id is not None:
            await ctx.store.set_enrichment_streaming(message_id)

    tracker = get_run_tracker()
    tracker.stage("vision", ctx.conversation_id, {"status": "started", "message_id": message_id})
    sender_obj = getattr(getattr(ctx, "message", None), "sender", None)
    sender_identity_id = sender_obj.identity_id if sender_obj is not None else None
    get_embed = getattr(ctx.provider_mgr, "get_embedding_provider", None)
    embedding_provider = get_embed() if callable(get_embed) else None
    recognition = asyncio.create_task(
        process_message_images(
            ctx.segments,
            pool=pool,
            session=ctx.session,
            vision_provider=vision_provider,
            context_messages=context_messages,
            conversation_id=ctx.conversation_id,
            on_first_token=_mark_streaming,
            attempts=runtime_config.get("vision_attempts"),
            file_store=getattr(ctx, "file_store", None),
            message_id=message_id,
            store=ctx.store,
            sticker_store=getattr(ctx, "sticker_store", None),
            sender_identity_id=sender_identity_id,
            embedding_provider=embedding_provider,
        )
    )
    done, _ = await asyncio.wait({recognition}, timeout=runtime_config.get("vision_defer_seconds"))
    if not done and message_id is not None:
        await ctx.store.defer_image_enrichment(message_id)
        get_enrichment_registry().mark_ready(message_id)
        logger.info("Image recognition for message_id=%s deferred to background", message_id)

    try:
        image_infos = await recognition
    except Exception as exc:
        logger.exception(
            "Image processing failed for message_id=%s",
            message_id,
        )
        image_infos = [{"status": "failed", "error": str(exc) or type(exc).__name__}]

    if not image_infos:
        image_infos = [{"status": "failed", "error": "图片消息中没有可处理的图片地址"}]
    failed = any(info.get("status") == "failed" for info in image_infos)
    tracker.stage(
        "vision", ctx.conversation_id, {"status": "failed" if failed else "completed", "message_id": message_id}
    )
    if message_id is not None:
        await ctx.store.finish_image_enrichment(message_id, image_infos)
        logger.debug(
            "Stored %d image result(s) for message_id=%s status=%s",
            len(image_infos), message_id,
            "failed" if any(info.get("status") == "failed" for info in image_infos) else "completed",
        )


# ── LLM 触发（临时，后续由触发器 stage 替代）────────────────

_tool_registry: ToolRegistry | None = None


# ── 最近动态 ──────────────────────────────────────────────


def _format_recent_global_block(
    rows: list[dict[str, Any]],
    nickname: str,
) -> str:
    """将跨上下文最近消息格式化为 [最近动态] 块。

    按内部 conversation_id 分组，每组内时间正序。
    """
    from collections import defaultdict

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in rows:
        key = f"{r.get('conversation_kind', 'conversation')}:{r.get('conversation_id', 0)}"
        groups[key].append(r)

    sections: list[str] = []
    for key, msgs in groups.items():
        kind, id_str = key.split(":", 1)
        header = f"## {kind} conversation_id={id_str}"

        lines: list[str] = [header]
        for m in msgs:
            ts = format_timestamp(m)
            name = nickname if m.get("source") == "sophos" else get_display_name(m)
            uid = m.get("user_id", "")
            text = m.get("plain_text", "")
            if m.get("source") == "sophos":
                lines.append(f"[{ts}] {name}：{text}")
            else:
                lines.append(f"[{ts}] {name}({uid})：{text}")
        sections.append("\n".join(lines))

    return "[最近动态]\n" + "\n\n".join(sections)


def _get_registry() -> ToolRegistry:
    """获取或创建 ToolRegistry 单例。"""
    global _tool_registry
    if _tool_registry is None:
        _tool_registry = ToolRegistry()
        for tool in (
            ALL_MESSAGING_TOOLS
            + CONVERSATION_ADMIN_TOOLS
            + MEMORY_TOOLS
            + VISION_TOOLS
            + AVATAR_TOOLS
            + STICKER_TOOLS
            + SANDBOX_TOOLS
            + WEB_TOOLS
            + IMAGE_GEN_TOOLS
            + IMAGE_ASSET_TOOLS
        ):
            _tool_registry.register(tool)
    return _tool_registry


_tool_disabled_loaded: bool = False


async def _load_tool_disabled_state(registry: ToolRegistry) -> None:
    """从 DB 加载工具禁用状态（仅首次调用时加载）。"""
    global _tool_disabled_loaded
    if _tool_disabled_loaded:
        return
    pool = get_pool()
    rows = await pool.fetch("SELECT name, enabled FROM custom_tools")
    for row in rows:
        if not row["enabled"]:
            registry.set_disabled(row["name"], True)
    _tool_disabled_loaded = True


def _invalidate_tool_disabled_cache() -> None:
    """清除工具禁用状态缓存，下次触发时重新加载。"""
    global _tool_disabled_loaded
    _tool_disabled_loaded = False
    # 同时清除 registry 中的禁用状态，以便重新从 DB 加载
    if _tool_registry is not None:
        _tool_registry._disabled_tools.clear()


async def _load_description_overrides() -> dict[str, str]:
    """从 DB 加载工具描述覆盖。"""
    pool = get_pool()
    rows = await pool.fetch("SELECT tool_name, description FROM tool_description_overrides")
    return {r["tool_name"]: r["description"] for r in rows}


def _is_recognizing(row: dict[str, Any]) -> bool:
    extra = row.get("extra") or {}
    if isinstance(extra, str):
        extra = json.loads(extra)
    return bool(extra.get("images_recognizing"))


async def _handle_llm_trigger(ctx: PipelineContext) -> None:
    """Build context and execute the configured provider-neutral agent graph."""
    registry = _get_registry()
    await _load_tool_disabled_state(registry)

    nickname = settings.bot_nickname or "Sophos"
    prompt_values = await build_prompt_values(
        get_pool(),
        current_user_id=ctx.user_id,
        self_user_id=ctx.self_user_id,
        conversation_id=ctx.conversation_id,
        conversation_kind=ctx.message.conversation.kind.value,
    )

    # 等待图片处理完成（如有），确保上下文加载一次性拿到最终图片描述
    msg_id = ctx.state.get("message_row_id")
    if msg_id is not None:
        try:
            await get_enrichment_registry().wait_for([msg_id])
        except Exception:
            logger.warning("Image processing failed, continuing without descriptions")

    recent_rows = await ctx.store.get_context(
        conversation_id=ctx.conversation_id,
        include_co_account=runtime_config.get("include_co_account_in_context"),
    )
    messages, _cursor_id, history_ids = build_messages_from_rows(recent_rows, "")

    static_system_blocks: list[str] = []
    turn_blocks: list[str] = []

    # ── 记忆注入（静态核心档案留 system，动态群友档案与联想记忆移至尾部）──
    memory_store = ctx.state.get("memory_store")
    if memory_store:
        memory_store.update_embedding_provider(ctx.provider_mgr.get_embedding_provider())

        scope_type = "conversation"
        scope_id = ctx.conversation_id
        context_user_ids = [int(r["user_id"]) for r in recent_rows if r.get("user_id")]
        context_text = "\n".join(r.get("plain_text", "") for r in recent_rows if r.get("plain_text"))

        try:
            core_profile = await build_core_profile_block(
                memory_store,
                scope_type=scope_type,
                scope_id=scope_id,
            )
            if core_profile:
                static_system_blocks.append(core_profile)
        except Exception:
            logger.warning("Failed to build core profile block", exc_info=True)

        try:
            user_profiles = await build_user_profile_block(
                memory_store,
                context_user_ids=context_user_ids,
                context_text=context_text,
            )
            if user_profiles:
                turn_blocks.append(user_profiles)
        except Exception:
            logger.warning("Failed to build user profile block", exc_info=True)

        embed_provider = ctx.provider_mgr.get_embedding_provider()
        if embed_provider:
            pool = get_pool()
            cfg = await pool.fetchrow("SELECT migration_status FROM embedding_config WHERE id = 1")
            is_migrating = cfg and cfg["migration_status"] == "running"
            if not is_migrating:
                try:
                    assoc_memories = await auto_retrieve(memory_store, embed_provider, recent_rows)
                    if assoc_memories:
                        turn_blocks.append(format_association_block(assoc_memories))
                except Exception:
                    logger.warning("Failed to retrieve associations", exc_info=True)

    # ── 最近动态注入（其他会话消息每轮可变，置于尾部）──
    try:
        recent_global = await ctx.store.get_recent_global(
            exclude_conversation_id=ctx.conversation_id,
            limit=runtime_config.get("recent_global_limit"),
            min_self_messages=runtime_config.get("recent_global_min_self"),
        )
        if recent_global:
            turn_blocks.append(_format_recent_global_block(recent_global, nickname))
    except Exception:
        logger.warning("Failed to build recent global block", exc_info=True)

    # ── 头像变动被动提醒（仅在下次正常回复时置于尾部）──
    try:
        avatar_notice = await build_avatar_change_notice(
            get_pool(),
            conversation_id=ctx.conversation_id,
            recent_rows=recent_rows,
            self_user_id=ctx.self_user_id,
        )
        if avatar_notice:
            turn_blocks.append(avatar_notice)
    except Exception:
        logger.warning("Failed to build avatar change notice", exc_info=True)

    # ── 常用表情包栏（每轮按热度动态注入尾部，不破坏前缀缓存）──
    sticker_store = getattr(ctx, "sticker_store", None)
    if sticker_store is not None:
        try:
            top_stickers = await sticker_store.get_top_stickers(conversation_id=ctx.conversation_id)
            sticker_block = format_top_stickers_block(top_stickers)
            if sticker_block:
                turn_blocks.append(sticker_block)
        except Exception:
            logger.warning("Failed to build top stickers block", exc_info=True)

    # ── 主动唤醒事件块（仅由 WakeupService 传入，置于尾部不破坏前缀缓存）──
    extra_turn_blocks = ctx.state.get("extra_turn_blocks") or []
    for block in extra_turn_blocks:
        if block:
            turn_blocks.append(str(block))

    prompt_values["context_blocks"] = "\n---\n".join(static_system_blocks)
    messages.append({"role": "user", "content": format_turn_runtime_block(prompt_values, turn_blocks)})
    prompt_versions: dict[str, int | None] = {}

    def render_node_prompt(node: NodeSpec) -> str | None:
        if not node.system_prompt:
            return None
        rendered = prompts.render_template(node.system_prompt, prompt_values)
        prompt_versions.update(rendered.versions)
        text = rendered.text
        if "{{context_blocks}}" not in node.system_prompt and prompt_values["context_blocks"]:
            text = f"{text}\n---\n{prompt_values['context_blocks']}"
        return text

    ctx.state["prompt_versions"] = prompt_versions

    # ── 上下文刷新闭包（tool loop 间隙注入新消息）──
    # Pre-compute refresh-suppressed user set for filtering
    from sophos import user_policy as _up

    _up_cache = await _up._ensure_cache(get_pool())
    _refresh_scope_type = "conversation"
    _refresh_scope_id = ctx.conversation_id
    _suppressed_uids = _up.get_refresh_suppressed_users(
        _up_cache,
        _refresh_scope_type,
        _refresh_scope_id,
    )

    recognizing_ids = await ctx.store.get_recognizing_ids(conversation_id=ctx.conversation_id, upto_id=_cursor_id)

    async def _recognized_updates() -> str | None:
        """Descriptions of images that were shown as「识别中」and have finished since."""
        if not recognizing_ids:
            return None
        rows = await ctx.store.get_by_ids(sorted(recognizing_ids))
        lines = []
        for row in rows:
            if _is_recognizing(row):
                continue
            recognizing_ids.discard(row["id"])
            lines.append(f"消息 {row['message_id']} 的图片：{format_image_descriptions(row)}")
        return "[图片识别完成]\n" + "\n".join(lines) if lines else None

    async def _refresh_context() -> str | None:
        updates = await _recognized_updates()
        new_messages = await _new_messages()
        blocks = [block for block in (updates, new_messages) if block]
        return "\n\n".join(blocks) if blocks else None

    async def _new_messages() -> str | None:
        nonlocal _cursor_id
        all_new_rows = await ctx.store.get_messages_after(
            conversation_id=ctx.conversation_id,
            after_id=_cursor_id,
        )
        if not all_new_rows:
            return None

        # Wait for pending enrichment (image processing) on new messages,
        # then re-fetch so we get updated extra.images data.
        registry = get_enrichment_registry()
        msg_ids = [r["message_id"] for r in all_new_rows if r.get("message_id")]
        await registry.wait_for(msg_ids)
        new_rows = await ctx.store.get_ready_messages_after(
            conversation_id=ctx.conversation_id,
            after_id=_cursor_id,
            include_co_account=runtime_config.get("include_co_account_in_context"),
        )
        if not new_rows:
            return None

        _cursor_id = max(r["id"] for r in new_rows)
        recognizing_ids.update(r["id"] for r in new_rows if _is_recognizing(r))

        # Filter out messages from refresh-suppressed users
        if _suppressed_uids:
            new_rows = [r for r in new_rows if r.get("user_id") not in _suppressed_uids]
            if not new_rows:
                return None

        return format_new_messages(new_rows, self_user_id=ctx.self_user_id)

    tool_context: dict[str, Any] = {
        "store": ctx.store,
        "message_service": ctx.message_service,
        "platform_store": ctx.message_service.platform_store,
        "conversation_id": ctx.conversation_id,
        "conversation_kind": ctx.message.conversation.kind.value,
        "account_id": ctx.message.account_id,
        "adapter_capabilities": {capability.value for capability in ctx.adapter.capabilities},
        "timezone": settings.timezone,
        "user_id": ctx.user_id,
        "provider_mgr": ctx.provider_mgr,
        "pool": get_pool(),
        "file_store": getattr(ctx, "file_store", None),
        "avatar_service": getattr(ctx, "avatar_service", None),
        "sticker_store": getattr(ctx, "sticker_store", None),
        "executor_service": getattr(ctx, "executor_service", None),
        "wakeup_depth": int(ctx.state.get("wakeup_depth") or 0),
        "sandbox_user_id": ctx.state.get("wakeup_trigger_user_id", ctx.user_id),
    }
    if memory_store:
        tool_context["memory_store"] = memory_store
        tool_context["embedding_provider"] = ctx.provider_mgr.get_embedding_provider()
    vision_provider = ctx.provider_mgr.get_vision_provider()
    if vision_provider:
        tool_context["vision_provider"] = vision_provider
    tool_schemas = registry.get_function_schemas(
        conversation_kind=ctx.message.conversation.kind.value,
        description_overrides=await _load_description_overrides(),
        capabilities=tool_context["adapter_capabilities"],
    )

    # 工具白名单过滤
    from sophos import permission as _perm

    _pool = get_pool()
    _scope_type = "conversation"
    _scope_id = ctx.conversation_id
    whitelist = await _perm.get_tool_whitelist(_pool, _scope_type, _scope_id)
    if whitelist is not None:
        allowed = set(whitelist)
        tool_schemas = [s for s in tool_schemas if s["function"]["name"] in allowed]

    # 条件工具过滤（API key / provider 未配置或无权限时隐藏）
    _disabled: set[str] = set()
    _disabled.update(tool for tool in search_providers.TOOL_CAPABILITY if search_providers.resolve(tool) is None)
    if not vision_provider:
        _disabled.add("view_image")

    executor_service = getattr(ctx, "executor_service", None)
    sandbox_uid = tool_context["sandbox_user_id"]
    can_sandbox = False
    if executor_service is not None and executor_service.is_available() and sandbox_uid is not None:
        can_sandbox = await _perm.has_permission(
            _pool,
            int(sandbox_uid),
            _scope_type,
            _scope_id,
            "sandbox.exec",
        )
    if not can_sandbox:
        _disabled.update(SANDBOX_TOOL_NAMES)
    elif int(tool_context["wakeup_depth"]) >= MAX_WAKEUP_DEPTH:
        _disabled.add("dispatch_task")

    if _disabled:
        tool_schemas = [s for s in tool_schemas if s["function"]["name"] not in _disabled]

    # schema 过滤用于引导模型，执行层再次校验才是权限边界。
    allowed_tool_names = {s["function"]["name"] for s in tool_schemas}
    async def tool_executor(name: str, params: dict[str, Any]) -> Any:
        return await registry.execute(
            name,
            params,
            tool_context,
            allowed_tools=allowed_tool_names,
        )

    agent_tools: list[AgentTool] = []
    for schema in tool_schemas:
        name = str(schema["function"]["name"])
        tool = registry.get(name)
        if tool is not None:
            agent_tools.append(AgentTool(name=name, category=tool.category, schema=schema))

    default_provider = ctx.provider_mgr.get_provider()
    collector_provider = ctx.provider_mgr.get_collector_provider()

    def resolve_provider(slot: str):
        if slot == "default":
            return default_provider
        if slot == "collector":
            return collector_provider
        raise RuntimeError(f"No provider configured for workflow model slot: {slot}")

    workflow = load_active_workflow()
    entry_override = ctx.state.get("entry_node_override")
    if entry_override and any(n.node_id == entry_override for n in workflow.nodes):
        workflow = replace(workflow, entry_node=str(entry_override))
    transcript = transcript_from_messages(messages)
    llm_context = LLMWorkflowContext(
        messages=messages,
        tools=tuple(agent_tools),
        provider_resolver=resolve_provider,
        tool_executor=tool_executor,
        conversation_id=ctx.conversation_id,
        history_message_ids=history_ids,
        context_refresher=_refresh_context,
        max_rounds_per_node=runtime_config.get("llm_max_tool_rounds"),
        system_prompt_renderer=render_node_prompt,
    )
    run = WorkflowRun(workflow=workflow, transcript=transcript, conversation_id=ctx.conversation_id)
    observability.workflow_started(run.run_id)
    tracker = get_run_tracker()
    llm_context.on_step = lambda kind, node_id, data: tracker.event(run.run_id, kind, node_id, data)
    engine = WorkflowEngine({"llm": LLMNodeExecutor(llm_context)}, observer=tracker)

    try:
        await engine.run(run)
    except Exception as exc:
        with observability.scope(run_id=run.run_id):
            await observability.record_error("workflow", exc)
        observability.workflow_failed()
        logger.exception("Agent workflow failed")
        return
    ctx.state["agent_workflow"] = run.to_state_dict()
    ctx.state["agent_transcript"] = transcript.to_list()


# ── Stage 实现 ───────────────────────────────────────────────


class StoreMessageStage(Stage):
    """将消息事件存入数据库。"""

    @property
    def name(self) -> str:
        return "store_message"

    @property
    def description(self) -> str:
        return "将消息事件存入数据库"

    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        ctx.state["message_row_id"] = await ctx.store.save_event_message(ctx.message)
        await next_stage()


class ProcessImagesStage(Stage):
    """异步处理消息中的图片（VLM 识别）。"""

    @property
    def name(self) -> str:
        return "process_images"

    @property
    def description(self) -> str:
        return "异步处理消息中的图片（VLM 识别）"

    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        msg_id = ctx.state.get("message_row_id")
        has_images = any(seg.get("type") == "image" for seg in ctx.segments)
        if has_images:
            task = asyncio.create_task(_process_event_images(ctx))
            ctx.state["image_task"] = task
            if msg_id is not None:
                get_enrichment_registry().register(msg_id, task)
        elif msg_id is not None:
            await ctx.store.complete_enrichment(msg_id)
        await next_stage()


class EnrichMessageStage(Stage):
    """展开消息段（@、回复、转发、卡片等）为富文本。"""

    @property
    def name(self) -> str:
        return "enrich_message"

    @property
    def description(self) -> str:
        return "展开消息段（@、回复、转发、卡片等）为富文本"

    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        if not ctx.message.metadata.get("requires_content_enrichment"):
            await next_stage()
            return
        message_id = ctx.state.get("message_row_id")

        async def _mark_streaming() -> None:
            if message_id is not None:
                await ctx.store.set_enrichment_streaming(message_id)

        try:
            enriched = await ctx.adapter.enrich_message_content(
                ctx.message,
                store=ctx.store,
                http_session=ctx.session,
                vision_provider=ctx.provider_mgr.get_vision_provider(),
                on_first_token=_mark_streaming,
            )
            if enriched.text != ctx.text or enriched.rich_previews:
                if message_id is not None:
                    await ctx.store.update_plain_text(message_id, enriched.text, enriched.rich_previews)
                ctx.text = enriched.text
        except Exception:
            logger.warning("Message enrichment failed", exc_info=True)
        await next_stage()


class FilterSelfStage(Stage):
    """跳过 bot 自身发出的消息。"""

    @property
    def name(self) -> str:
        return "filter_self"

    @property
    def description(self) -> str:
        return "跳过 bot 自身发出的消息"

    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        if ctx.user_id == ctx.self_user_id:
            return
        await next_stage()


def _strip_at_prefix(ctx: PipelineContext) -> str:
    """去除消息开头的 @bot，使 '@sophos .help' 等命令正常工作。"""
    text = ctx.text
    if not ctx.message.metadata.get("leading_self_mention"):
        return text
    m = re.match(r"^@\S+\s*", text)
    return text[m.end() :] if m else text


class CheckScopeStage(Stage):
    """检查会话是否启用。禁用时仅放行 .bot 命令（按权限）。"""

    @property
    def name(self) -> str:
        return "check_scope"

    @property
    def description(self) -> str:
        return "检查会话开关（权限系统）"

    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        from sophos import permission as _perm

        scope_type = "conversation"
        scope_id = ctx.conversation_id
        pool = get_pool()

        # 会话已启用 → 放行
        if await _perm.is_scope_enabled(pool, scope_type, scope_id):
            await next_stage()
            return

        # 会话禁用 — 仅放行 .bot 命令
        cmd_text = _strip_at_prefix(ctx)
        if not cmd_text.startswith(".bot"):
            return  # 静默丢弃

        parts = cmd_text.split()
        sub = parts[1] if len(parts) > 1 else ""

        # .bot（查看状态）和 .bot off — 无条件放行
        if sub in ("", "off"):
            ctx.state["_cmd_text"] = cmd_text
            await next_stage()
            return

        # .bot on — 需要权限
        if sub == "on":
            if _perm.is_master(ctx.user_id):
                ctx.state["_cmd_text"] = cmd_text
                await next_stage()
                return
            # bot 权限（全局开关权限）
            if await _perm.has_permission(pool, ctx.user_id, "global", 0, "bot"):
                ctx.state["_cmd_text"] = cmd_text
                await next_stage()
                return
            # 非私聊会话：bot.shared 权限（兼容群、频道和线程）
            if ctx.message.conversation.kind != ConversationKind.DIRECT and await _perm.has_permission(
                pool,
                ctx.user_id,
                scope_type,
                scope_id,
                "bot.shared",
            ):
                ctx.state["_cmd_text"] = cmd_text
                await next_stage()
                return
            # 私聊：bot.direct 权限
            if ctx.message.conversation.kind == ConversationKind.DIRECT and await _perm.has_permission(
                pool,
                ctx.user_id,
                "global",
                0,
                "bot.direct",
            ):
                ctx.state["_cmd_text"] = cmd_text
                await next_stage()
                return
        # 无权限 → 静默丢弃


class HandleCommandStage(Stage):
    """处理 dot 命令（权限检查 + 分发）。"""

    _COMMAND_PERMS: dict[str, str] = {
        ".tools": "cmd.tools",
        ".llm": "cmd.llm",
        ".trigger": "cmd.trigger",
        ".memory": "cmd.memory",
        ".config": "cmd.config",
        ".prompt": "cmd.prompt",
        ".perm": "delegate",
    }

    @property
    def name(self) -> str:
        return "handle_command"

    @property
    def description(self) -> str:
        return "处理 dot 命令（权限检查 + 分发）"

    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        from sophos import permission as _perm

        text = ctx.state.get("_cmd_text") or _strip_at_prefix(ctx)
        pool = get_pool()
        scope_type = "conversation"
        scope_id = ctx.conversation_id

        # 无需权限
        if text == ".ping":
            await self._handle_ping(ctx)
            return
        if text.startswith(".help"):
            await handle_help_command(
                text,
                context=CommandContext(
                    message_service=ctx.message_service,
                    conversation_id=ctx.conversation_id,
                    conversation_kind=ctx.message.conversation.kind,
                ),
                pool=pool,
                user_id=ctx.user_id,
                scope_type=scope_type,
                scope_id=scope_id,
            )
            return

        # .bot 命令 — 特殊权限逻辑
        if text.startswith(".bot"):
            parts = text.split()
            sub = parts[1] if len(parts) > 1 else ""
            # .bot（状态查看）和 .bot off — 无需权限
            if sub in ("", "off"):
                await self._dispatch(
                    ".bot",
                    text,
                    ctx=ctx,
                    pool=pool,
                    scope_type=scope_type,
                    scope_id=scope_id,
                )
                return
            # .bot on — 需要 bot / bot.shared / bot.direct 权限
            if sub == "on":
                can = (
                    _perm.is_master(ctx.user_id)
                    or await _perm.has_permission(pool, ctx.user_id, "global", 0, "bot")
                    or (
                        ctx.message.conversation.kind != ConversationKind.DIRECT
                        and await _perm.has_permission(pool, ctx.user_id, scope_type, scope_id, "bot.shared")
                    )
                    or (
                        ctx.message.conversation.kind == ConversationKind.DIRECT
                        and await _perm.has_permission(pool, ctx.user_id, "global", 0, "bot.direct")
                    )
                )
                if not can:
                    await self._send_text(ctx, "权限不足")
                    return
            await self._dispatch(
                ".bot",
                text,
                ctx=ctx,
                pool=pool,
                scope_type=scope_type,
                scope_id=scope_id,
            )
            return

        # 权限检查 + 分发
        for prefix, perm in self._COMMAND_PERMS.items():
            if text.startswith(prefix):
                if not await _perm.has_permission(pool, ctx.user_id, scope_type, scope_id, perm):
                    await self._send_text(ctx, "权限不足")
                    return
                await self._dispatch(
                    prefix,
                    text,
                    ctx=ctx,
                    pool=pool,
                    scope_type=scope_type,
                    scope_id=scope_id,
                )
                return

        await next_stage()

    async def _dispatch(
        self,
        prefix: str,
        text: str,
        *,
        ctx: PipelineContext,
        pool: asyncpg.Pool,
        scope_type: str,
        scope_id: int,
    ) -> None:
        command_context = CommandContext(
            message_service=ctx.message_service,
            conversation_id=ctx.conversation_id,
            conversation_kind=ctx.message.conversation.kind,
        )
        if prefix == ".bot":
            await handle_bot_command(
                text,
                context=command_context,
                pool=pool,
                scope_type=scope_type,
                scope_id=scope_id,
            )
        elif prefix == ".tools":
            registry = _get_registry()
            all_names = [s["function"]["name"] for s in registry.get_function_schemas()]
            await handle_tools_command(
                text,
                context=command_context,
                pool=pool,
                scope_type=scope_type,
                scope_id=scope_id,
                all_tool_names=all_names,
            )
        elif prefix == ".llm":
            await handle_llm_command(
                text,
                context=command_context,
                provider_mgr=ctx.provider_mgr,
            )
        elif prefix == ".trigger":
            await handle_trigger_command(
                text,
                context=command_context,
                pool=pool,
                provider_mgr=ctx.provider_mgr,
            )
        elif prefix == ".memory":
            await handle_memory_command(
                text,
                context=command_context,
                provider_mgr=ctx.provider_mgr,
                pool=pool,
            )
        elif prefix == ".config":
            await handle_config_command(
                text,
                context=command_context,
            )
        elif prefix == ".prompt":
            await handle_prompt_command(
                text,
                context=command_context,
            )
        elif prefix == ".perm":
            await handle_perm_command(
                text,
                context=command_context,
                pool=pool,
                user_id=ctx.user_id,
                scope_type=scope_type,
                scope_id=scope_id,
            )

    async def _send_text(self, ctx: PipelineContext, text: str) -> None:
        await ctx.message_service.send_message(
            SendMessageRequest(conversation_id=ctx.conversation_id, text=text)
        )

    async def _handle_ping(self, ctx: PipelineContext) -> None:
        sent = await ctx.message_service.send_message(
            SendMessageRequest(conversation_id=ctx.conversation_id, text="pong")
        )
        logger.debug("Replied pong (message_id=%s) to user %s", sent.message_id, ctx.user_id)


class TriggerLLMStage(Stage):
    """概率触发 LLM 对话（委托给 TriggerEngine）。"""

    @property
    def name(self) -> str:
        return "trigger_llm"

    @property
    def description(self) -> str:
        return "概率触发 LLM 对话"

    def _is_at_bot(self, ctx: PipelineContext) -> bool:
        return bool(ctx.message.metadata.get("mentioned_self"))

    async def execute(self, ctx: PipelineContext, next_stage: NextFn) -> None:
        from sophos import user_policy
        from sophos.trigger_engine import get_trigger_engine

        pool = get_pool()
        cfg = await trigger.load(pool)
        engine = get_trigger_engine()

        scope_type = "conversation"
        scope_id = ctx.conversation_id
        policy = await user_policy.get_policy(pool, ctx.user_id, scope_type, scope_id)

        # 计算简易触发
        simple_triggered = False

        if ctx.message.conversation.kind == ConversationKind.DIRECT:
            simple_triggered = True
            reason = "private"
        elif cfg.at_always and self._is_at_bot(ctx):
            simple_triggered = True
            reason = "@bot"
        else:
            max_boost = 0.0
            matched = ""
            for kw in cfg.keywords:
                if kw.word in ctx.text and kw.boost > max_boost:
                    max_boost = kw.boost
                    matched = kw.word
            rate = min(1.0, cfg.base_rate + max_boost)
            if policy:
                rate *= policy.rate_multiplier
            reason = f"keyword '{matched}'" if matched else "base"

            roll = random.random()
            if roll < rate:
                simple_triggered = True
                logger.debug(
                    "Simple trigger fired: reason=%s rate=%.3f roll=%.3f",
                    reason,
                    rate,
                    roll,
                )
            else:
                logger.debug(
                    "Simple trigger skipped: reason=%s rate=%.3f roll=%.3f",
                    reason,
                    rate,
                    roll,
                )

        if simple_triggered:
            await engine.on_message(ctx, simple_triggered=True)
        elif policy and policy.suppress_llm_trigger:
            logger.debug(
                "User %d LLM trigger suppressed by policy",
                ctx.user_id,
            )
        else:
            await engine.on_message(ctx, simple_triggered=False)


# ── 默认 stage 列表 ──────────────────────────────────────────

INGEST_STAGES: list[Stage] = [
    StoreMessageStage(),
    EnrichMessageStage(),
    ProcessImagesStage(),
]

RESPONSE_STAGES: list[Stage] = [
    FilterSelfStage(),
    CheckScopeStage(),
    HandleCommandStage(),
    TriggerLLMStage(),
]

DEFAULT_STAGES: list[Stage] = INGEST_STAGES + RESPONSE_STAGES
