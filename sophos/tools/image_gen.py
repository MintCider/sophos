"""图像生成工具 — 通过 OpenAI/Gemini 图像生成 API 生成图片并发送到对话。

生成过程是异步的：LLM 调用后立即返回确认，实际 API 调用 + 发图 + VLM 描述
在后台 task 中完成。
"""

import asyncio
import base64
import json
import logging
import re
from typing import Any
from uuid import uuid4

import aiohttp

from sophos import observability
from sophos.file_store import FileStore, FileStoreError, StoredFile
from sophos.llm.provider_manager import resolve_base_url
from sophos.media_prep import (
    PreparedImage,
    ensure_min_image_area,
    prepare_mask_image,
    prepare_reference_images,
)
from sophos.messaging import MessageService
from sophos.platform import Capability, SendMessageRequest
from sophos.tools.base import Tool

logger = logging.getLogger(__name__)

_DEFAULT_DESCRIPTION = (
    "调用图像生成/编辑 API（支持文生图、以图生图、多图参考融合与蒙版局部重绘），异步生成并自动落盘；"
    "多槽位时按各槽位特点选型，保持人物/画风一致优先传参考图 file_id，"
    "做贴纸或抠图用 background='transparent' 配 png，仅做中间素材时设 deliver=false"
)
_DEFAULT_SIZE = "auto"
_DEFAULT_ASPECT_RATIO = "auto"
_DEFAULT_FORMAT = "png"
_DEFAULT_QUALITY = "auto"
_DEFAULT_BACKGROUND = "auto"
_DEFAULT_REQUEST_TIMEOUT = 600
_IMAGE_TOOL_NAME = "generate_image"
_IMAGE_API_TYPES = frozenset({"openai", "gemini"})
_SLOT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")

_CACHED_IMAGE_SLOTS: list[dict[str, Any]] = []
_CACHED_DEFAULT_SLOT: str | None = None

_SIZE_OPTIONS = [
    "auto",
    "1024x1024",
    "1536x1024",
    "1024x1536",
    "2048x2048",
    "2048x1152",
    "3840x2160",
    "2160x3840",
]
_ASPECT_RATIO_OPTIONS = [
    "auto",
    "1:1",
    "3:4",
    "4:3",
    "2:3",
    "3:2",
    "4:5",
    "5:4",
    "9:16",
    "16:9",
    "21:9",
]
_FORMAT_OPTIONS = ["png", "jpeg", "webp"]
_QUALITY_OPTIONS = ["auto", "low", "medium", "high"]
_BACKGROUND_OPTIONS = ["auto", "transparent", "opaque"]

_FORMAT_TO_MIME: dict[str, str] = {
    "png": "image/png",
    "jpeg": "image/jpeg",
    "webp": "image/webp",
}

_BANANA3_THINKING_LEVEL: dict[str, str] = {
    "low": "MINIMAL",
    "medium": "MEDIUM",
    "high": "HIGH",
}

_SIZE_TO_ASPECT_RATIO: dict[str, str] = {
    "1024x1024": "1:1",
    "2048x2048": "1:1",
    "1536x1024": "3:2",
    "1024x1536": "2:3",
    "2048x1152": "16:9",
    "3840x2160": "16:9",
    "2160x3840": "9:16",
    "7680x4320": "16:9",
    "4320x7680": "9:16",
    "8192x8192": "1:1",
}

_DEFAULT_PARAMETERS: dict[str, Any] = {
    "type": "object",
    "properties": {
        "prompt": {
            "type": "string",
            "description": "图像生成、改图或参考融合指令（英文效果更佳）",
        },
        "reference_file_ids": {
            "type": "array",
            "items": {"type": "integer"},
            "description": (
                "参考输入图片的 file_id 列表（来自上下文 #f123、list_image_assets 或 check_image_queue）："
                "不传=文生图；1 张=以图生图或无蒙版局部改图；多张=多图参考融合"
            ),
        },
        "mask_file_id": {
            "type": "integer",
            "description": (
                "局部重绘蒙版的 file_id（需带 Alpha 透明通道，透明区为重绘区域；"
                "必须与 reference_file_ids[0] 配套使用）"
            ),
        },
        "aspect_ratio": {
            "type": "string",
            "enum": _ASPECT_RATIO_OPTIONS,
            "description": "画幅比例，如 1:1、16:9、9:16、3:4、4:3 等，默认 auto",
        },
        "size": {
            "type": "string",
            "description": (
                "图片尺寸或分辨率档位，如 1024x1024、1536x1024、2048x2048、"
                "2K、4K、8K（8K 仅高分槽位支持），默认 auto"
            ),
        },
        "format": {
            "type": "string",
            "enum": _FORMAT_OPTIONS,
            "description": "图片格式",
        },
        "quality": {
            "type": "string",
            "enum": _QUALITY_OPTIONS,
            "description": "图片画质",
        },
        "background": {
            "type": "string",
            "enum": _BACKGROUND_OPTIONS,
            "description": "背景类型：auto / transparent（透明底，配 png 适合表情包贴纸与抠图素材）/ opaque",
        },
        "deliver": {
            "type": "boolean",
            "description": (
                "生成后是否直接发送到当前对话，默认 true；"
                "设为 false 则仅落盘并返回任务记录（可用 check_image_queue 查 file_id）"
            ),
        },
        "callback_text": {
            "type": "string",
            "description": "图片发送成功后，再单独发送到当前对话的文本消息（可选，deliver=true 时生效）",
        },
    },
    "required": ["prompt"],
}


def _is_imagen_model(model_name: str) -> bool:
    return "imagen" in model_name.lower()


def _is_nano_banana_3(model_name: str) -> bool:
    return "nano-banana-3" in model_name.lower()


def _resolve_gemini_image_config(
    size: str,
    aspect_ratio: str,
    *,
    model: str = "",
    fmt: str = _DEFAULT_FORMAT,
    background: str = _DEFAULT_BACKGROUND,
) -> dict[str, Any]:
    is_banana3 = _is_nano_banana_3(model)
    image_config: dict[str, Any] = {}
    if aspect_ratio and aspect_ratio != "auto":
        image_config["aspectRatio"] = aspect_ratio
    elif size in _SIZE_TO_ASPECT_RATIO:
        image_config["aspectRatio"] = _SIZE_TO_ASPECT_RATIO[size]
    if size and size != "auto":
        size_lower = size.lower().strip()
        if is_banana3 and ("8k" in size_lower or "7680" in size_lower or "8192" in size_lower):
            image_config["imageSize"] = "8K"
        elif "3840" in size_lower or "4096" in size_lower or "4k" in size_lower:
            image_config["imageSize"] = "4K"
        elif "2048" in size_lower or "2k" in size_lower:
            image_config["imageSize"] = "2K"
        elif is_banana3 and "1k" in size_lower:
            image_config["imageSize"] = "1K"
    if is_banana3:
        if background == "transparent":
            image_config["background"] = "TRANSPARENT"
            image_config["imageOutputOptions"] = {"mimeType": "image/png"}
        else:
            if background == "opaque":
                image_config["background"] = "OPAQUE"
            mime = _FORMAT_TO_MIME.get(fmt.lower().strip())
            if mime:
                image_config["imageOutputOptions"] = {"mimeType": mime}
    return image_config


def _normalize_config(raw: Any) -> dict[str, Any]:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            return {}
    return raw if isinstance(raw, dict) else {}


def parse_request_timeout(value: Any) -> int:
    try:
        timeout = int(value)
    except (TypeError, ValueError):
        raise ValueError("request_timeout 必须是整数秒") from None
    if not 5 <= timeout <= 3600:
        raise ValueError("request_timeout 范围必须是 5~3600 秒")
    return timeout


def _request_timeout_from_config(raw: Any) -> int:
    config = _normalize_config(raw)
    try:
        return parse_request_timeout(config.get("request_timeout", _DEFAULT_REQUEST_TIMEOUT))
    except ValueError:
        return _DEFAULT_REQUEST_TIMEOUT


def normalize_slot_name(value: str) -> str:
    name = value.strip().lower()
    if not _SLOT_NAME_RE.fullmatch(name):
        raise ValueError("槽位名称必须是 1~32 位小写字母、数字、下划线或连字符，且以字母或数字开头")
    return name


def _normalize_slots(
    raw_slots: Any,
    *,
    fallback_provider: str | None = None,
    fallback_model: str | None = None,
    fallback_api_type: str = "openai",
    fallback_timeout: int = _DEFAULT_REQUEST_TIMEOUT,
) -> list[dict[str, Any]]:
    slots: list[dict[str, Any]] = []
    seen: set[str] = set()
    if isinstance(raw_slots, list):
        for item in raw_slots:
            if not isinstance(item, dict):
                continue
            provider_alias = str(item.get("provider_alias") or "").strip()
            model_name = str(item.get("model_name") or "").strip()
            if not provider_alias or not model_name:
                continue
            raw_name = str(item.get("name") or "").strip().lower()
            if not raw_name or not _SLOT_NAME_RE.fullmatch(raw_name):
                continue
            if raw_name in seen:
                continue
            seen.add(raw_name)
            api_type = str(item.get("api_type") or "openai").strip()
            if api_type not in _IMAGE_API_TYPES:
                api_type = "openai"
            try:
                timeout = parse_request_timeout(item.get("request_timeout", fallback_timeout))
            except ValueError:
                timeout = fallback_timeout
            slots.append(
                {
                    "name": raw_name,
                    "provider_alias": provider_alias,
                    "model_name": model_name,
                    "api_type": api_type,
                    "request_timeout": timeout,
                    "description": str(item.get("description") or "").strip(),
                }
            )
    if not slots and fallback_provider and fallback_model:
        slots.append(
            {
                "name": "default",
                "provider_alias": fallback_provider,
                "model_name": fallback_model,
                "api_type": fallback_api_type if fallback_api_type in _IMAGE_API_TYPES else "openai",
                "request_timeout": fallback_timeout,
                "description": "",
            }
        )
    return slots


def _pick_default_slot(slots: list[dict[str, Any]], requested: str | None) -> str | None:
    if not slots:
        return None
    names = {s["name"] for s in slots}
    if requested and requested in names:
        return requested
    return slots[0]["name"]


def _sync_slot_cache(slots: list[dict[str, Any]], default_slot: str | None) -> None:
    global _CACHED_IMAGE_SLOTS, _CACHED_DEFAULT_SLOT  # noqa: PLW0603
    _CACHED_IMAGE_SLOTS = [dict(s) for s in slots]
    _CACHED_DEFAULT_SLOT = default_slot


def default_image_config() -> dict[str, Any]:
    return {
        "name": _IMAGE_TOOL_NAME,
        "display_name": "图像生成",
        "description": _DEFAULT_DESCRIPTION,
        "provider_alias": None,
        "model_name": None,
        "api_type": "openai",
        "send_as": "image_url",
        "request_timeout": _DEFAULT_REQUEST_TIMEOUT,
        "default_slot": None,
        "slots": [],
        "enabled": False,
    }


def format_image_binding(config: dict[str, Any]) -> str:
    slots = _normalize_slots(
        config.get("slots"),
        fallback_provider=config.get("provider_alias"),
        fallback_model=config.get("model_name"),
        fallback_api_type=config.get("api_type") or "openai",
        fallback_timeout=int(config.get("request_timeout") or _DEFAULT_REQUEST_TIMEOUT),
    )
    if not slots:
        return "图像生成: 未绑定模型"
    default_slot = _pick_default_slot(slots, config.get("default_slot"))
    enabled = "启用" if config.get("enabled") else "禁用"
    if len(slots) == 1 and slots[0]["name"] == "default" and not slots[0]["description"]:
        slot = slots[0]
        type_str = f" ({slot['api_type']})" if slot["api_type"] != "openai" else ""
        return (
            f"图像生成: {slot['provider_alias']} / {slot['model_name']}{type_str}\n"
            f"  状态: {enabled}\n"
            f"  超时: {slot['request_timeout']}s"
        )
    lines = [f"图像生成（状态: {enabled}，共 {len(slots)} 个槽位）:"]
    for slot in slots:
        mark = " [默认]" if slot["name"] == default_slot else ""
        lines.append(
            f"  - {slot['name']}{mark}: {slot['provider_alias']} / {slot['model_name']} "
            f"({slot['api_type']}, {slot['request_timeout']}s)"
        )
        if slot["description"]:
            lines.append(f"    说明: {slot['description']}")
    return "\n".join(lines)


def _config_from_row(row: Any) -> dict[str, Any]:
    data = default_image_config()
    data.update(dict(row))
    raw_cfg = _normalize_config(data.pop("config", None))
    timeout = _request_timeout_from_config(raw_cfg)
    fallback_provider = data.get("provider_alias") or None
    fallback_model = data.get("model_name") or None
    fallback_api_type = data.get("api_type") or "openai"
    slots = _normalize_slots(
        raw_cfg.get("slots"),
        fallback_provider=fallback_provider,
        fallback_model=fallback_model,
        fallback_api_type=fallback_api_type,
        fallback_timeout=timeout,
    )
    default_slot = _pick_default_slot(slots, raw_cfg.get("default_slot"))
    primary = next((s for s in slots if s["name"] == default_slot), None)
    data["slots"] = slots
    data["default_slot"] = default_slot
    data["provider_alias"] = primary["provider_alias"] if primary else fallback_provider
    data["model_name"] = primary["model_name"] if primary else fallback_model
    data["api_type"] = primary["api_type"] if primary else fallback_api_type
    data["request_timeout"] = primary["request_timeout"] if primary else timeout
    data["send_as"] = data.get("send_as") or "image_url"
    data["enabled"] = bool(data.get("enabled"))
    return data


def _after_image_config_change(enabled: bool) -> None:
    from sophos import pipeline

    pipeline._invalidate_tool_disabled_cache()
    if pipeline._tool_registry is not None:
        pipeline._tool_registry.set_disabled(_IMAGE_TOOL_NAME, not enabled)


async def load_image_config(pool: Any) -> dict[str, Any]:
    row = await pool.fetchrow(
        """
        SELECT name, display_name, description, provider_alias, model_name,
               api_type, send_as, config, enabled
        FROM custom_tools
        WHERE name = $1
        """,
        _IMAGE_TOOL_NAME,
    )
    if not row:
        return default_image_config()
    return _config_from_row(row)


async def init_image_config(pool: Any) -> dict[str, Any]:
    cfg = await load_image_config(pool)
    _sync_slot_cache(cfg["slots"], cfg["default_slot"])
    return cfg


def validate_image_slots(raw_slots: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_slots, list):
        raise ValueError("slots 必须是数组")
    slots: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw_slots:
        if not isinstance(item, dict):
            raise ValueError("slot 条目必须是对象")
        name = normalize_slot_name(str(item.get("name") or ""))
        if name in seen:
            raise ValueError(f"槽位名 '{name}' 重复")
        seen.add(name)
        provider_alias = str(item.get("provider_alias") or "").strip()
        model_name = str(item.get("model_name") or "").strip()
        if not provider_alias or not model_name:
            raise ValueError(f"槽位 '{name}' 必须指定供应商和模型名称")
        api_type = str(item.get("api_type") or "openai").strip()
        if api_type not in _IMAGE_API_TYPES:
            raise ValueError(f"槽位 '{name}' 的 api_type 必须是 openai 或 gemini")
        timeout = parse_request_timeout(item.get("request_timeout", _DEFAULT_REQUEST_TIMEOUT))
        slots.append(
            {
                "name": name,
                "provider_alias": provider_alias,
                "model_name": model_name,
                "api_type": api_type,
                "request_timeout": timeout,
                "description": str(item.get("description") or "").strip(),
            }
        )
    return slots


async def persist_image_config(pool: Any, config: dict[str, Any]) -> dict[str, Any]:
    current = await load_image_config(pool)
    merged = {**current, **config}
    description = str(merged.get("description") or _DEFAULT_DESCRIPTION)
    send_as = merged.get("send_as") or "image_url"
    enabled = bool(merged.get("enabled", False))

    if "slots" in config:
        slots = validate_image_slots(config["slots"])
        default_slot = _pick_default_slot(slots, config.get("default_slot", current.get("default_slot")))
    else:
        slots = [dict(s) for s in current.get("slots") or ()]
        default_slot = _pick_default_slot(slots, config.get("default_slot", current.get("default_slot")))
        if "provider_alias" in config or "model_name" in config or "api_type" in config or "request_timeout" in config:
            provider_alias = merged.get("provider_alias") or None
            model_name = merged.get("model_name") or None
            api_type = merged.get("api_type") or "openai"
            timeout = _request_timeout_from_config({"request_timeout": merged.get("request_timeout")})
            if not provider_alias or not model_name:
                slots = []
                default_slot = None
            elif slots and default_slot:
                for slot in slots:
                    if slot["name"] == default_slot:
                        slot["provider_alias"] = provider_alias
                        slot["model_name"] = model_name
                        slot["api_type"] = api_type
                        slot["request_timeout"] = timeout
                        break
            else:
                slots = [
                    {
                        "name": "default",
                        "provider_alias": provider_alias,
                        "model_name": model_name,
                        "api_type": api_type,
                        "request_timeout": timeout,
                        "description": "",
                    }
                ]
                default_slot = "default"

    primary = next((s for s in slots if s["name"] == default_slot), None)
    provider_alias = primary["provider_alias"] if primary else None
    model_name = primary["model_name"] if primary else None
    api_type = primary["api_type"] if primary else "openai"
    request_timeout = (
        primary["request_timeout"]
        if primary
        else _request_timeout_from_config({"request_timeout": merged.get("request_timeout")})
    )
    config_payload = {
        "request_timeout": request_timeout,
        "default_slot": default_slot,
        "slots": slots,
    }

    await pool.execute(
        """
        INSERT INTO custom_tools (
            name, display_name, description, category, conversation_kinds, tool_type,
            provider_alias, model_name, api_type, send_as, config, enabled
        )
        VALUES (
            'generate_image', '图像生成', $1, 'output', '[]'::jsonb, 'image_generation',
            $2, $3, $4, $5, $6::jsonb, $7
        )
        ON CONFLICT (name) DO UPDATE SET
            description = $1, provider_alias = $2, model_name = $3,
            api_type = $4, send_as = $5,
            config = COALESCE(custom_tools.config, '{}'::jsonb) || $6::jsonb,
            enabled = $7, updated_at = now()
        """,
        description,
        provider_alias,
        model_name,
        api_type,
        send_as,
        json.dumps(config_payload, ensure_ascii=False),
        enabled,
    )
    saved = {
        **merged,
        "description": description,
        "provider_alias": provider_alias,
        "model_name": model_name,
        "api_type": api_type,
        "send_as": send_as,
        "request_timeout": request_timeout,
        "default_slot": default_slot,
        "slots": slots,
        "enabled": enabled,
    }
    _sync_slot_cache(slots, default_slot)
    _after_image_config_change(enabled)
    return saved


async def _validate_provider_for_image(pool: Any, alias: str, api_type: str) -> str | None:
    if api_type not in _IMAGE_API_TYPES:
        return "type 必须是 openai / gemini"
    row = await pool.fetchrow(
        "SELECT alias, base_urls FROM llm_providers WHERE alias = $1",
        alias,
    )
    if not row:
        return f"provider '{alias}' 不存在"
    if not resolve_base_url(row["base_urls"], api_type):
        return f"provider '{alias}' 未配置 {api_type} Base URL"
    return None


async def bind_image_model(pool: Any, alias: str, model: str, *, api_type: str = "openai") -> str:
    err = await _validate_provider_for_image(pool, alias, api_type)
    if err:
        return err
    await persist_image_config(
        pool,
        {
            "provider_alias": alias,
            "model_name": model,
            "api_type": api_type,
            "enabled": True,
        },
    )
    suffix = f" (api_type={api_type})" if api_type != "openai" else ""
    return f"已绑定图像生成到 {alias} / {model}{suffix}"


async def add_image_slot(
    pool: Any,
    slot_name: str,
    alias: str,
    model: str,
    *,
    api_type: str = "openai",
    description: str = "",
    request_timeout: int | None = None,
) -> str:
    try:
        name = normalize_slot_name(slot_name)
    except ValueError as exc:
        return str(exc)
    err = await _validate_provider_for_image(pool, alias, api_type)
    if err:
        return err
    current = await load_image_config(pool)
    timeout = parse_request_timeout(
        request_timeout if request_timeout is not None else current.get("request_timeout", _DEFAULT_REQUEST_TIMEOUT)
    )
    slots = [dict(s) for s in current.get("slots") or ()]
    updated = False
    for slot in slots:
        if slot["name"] == name:
            slot.update(
                provider_alias=alias,
                model_name=model,
                api_type=api_type,
                request_timeout=timeout,
                description=description.strip() if description.strip() else slot.get("description", ""),
            )
            updated = True
            break
    if not updated:
        slots.append(
            {
                "name": name,
                "provider_alias": alias,
                "model_name": model,
                "api_type": api_type,
                "request_timeout": timeout,
                "description": description.strip(),
            }
        )
    default_slot = current.get("default_slot") or name
    await persist_image_config(pool, {"slots": slots, "default_slot": default_slot, "enabled": True})
    action = "更新" if updated else "添加"
    return f"已{action}生图槽位 '{name}': {alias} / {model} ({api_type})"


async def remove_image_slot(pool: Any, slot_name: str) -> str:
    name = slot_name.strip().lower()
    current = await load_image_config(pool)
    slots = [dict(s) for s in current.get("slots") or ()]
    remaining = [s for s in slots if s["name"] != name]
    if len(remaining) == len(slots):
        return f"生图槽位 '{name}' 不存在"
    default_slot = current.get("default_slot")
    if default_slot == name:
        default_slot = remaining[0]["name"] if remaining else None
    await persist_image_config(
        pool,
        {"slots": remaining, "default_slot": default_slot, "enabled": bool(remaining) and current.get("enabled", True)},
    )
    return f"已删除生图槽位 '{name}'"


async def set_default_image_slot(pool: Any, slot_name: str) -> str:
    name = slot_name.strip().lower()
    current = await load_image_config(pool)
    slots = [dict(s) for s in current.get("slots") or ()]
    if not any(s["name"] == name for s in slots):
        return f"生图槽位 '{name}' 不存在"
    await persist_image_config(pool, {"slots": slots, "default_slot": name, "enabled": current.get("enabled", True)})
    return f"已将默认生图槽位设为 '{name}'"


async def set_image_slot_description(pool: Any, slot_name: str, description: str) -> str:
    name = slot_name.strip().lower()
    current = await load_image_config(pool)
    slots = [dict(s) for s in current.get("slots") or ()]
    found = False
    for slot in slots:
        if slot["name"] == name:
            slot["description"] = description.strip()
            found = True
            break
    if not found:
        return f"生图槽位 '{name}' 不存在"
    await persist_image_config(pool, {"slots": slots, "default_slot": current.get("default_slot")})
    return f"已更新生图槽位 '{name}' 的能力说明"


async def unbind_image_model(pool: Any) -> str:
    current = await load_image_config(pool)
    if not current.get("slots") and not current.get("provider_alias") and not current.get("model_name"):
        if current.get("enabled"):
            await persist_image_config(pool, {"enabled": False})
        return "图像生成未绑定模型"
    await persist_image_config(
        pool,
        {
            "slots": [],
            "default_slot": None,
            "provider_alias": None,
            "model_name": None,
            "enabled": False,
        },
    )
    return "已解除图像生成的模型绑定"


async def set_image_timeout(pool: Any, seconds: int) -> str:
    timeout = parse_request_timeout(seconds)
    current = await load_image_config(pool)
    slots = [dict(s) for s in current.get("slots") or ()]
    for slot in slots:
        slot["request_timeout"] = timeout
    await persist_image_config(pool, {"slots": slots, "request_timeout": timeout})
    return f"图像生成 timeout 已更新: {timeout}s"


async def fail_interrupted_image_generations(pool: Any) -> int:
    """将进程重启前遗留的 pending 绘图任务标记为失败。"""
    result = await pool.execute(
        """
        UPDATE image_generations
        SET status = 'failed',
            error = COALESCE(error, 'interrupted by restart'),
            completed_at = now()
        WHERE status = 'pending'
        """
    )
    if isinstance(result, str) and result.startswith("UPDATE "):
        try:
            return int(result.split()[1])
        except ValueError:
            return 0
    return 0


def _serialize_generation_row(row: Any) -> dict[str, Any]:
    params = row["params"]
    if isinstance(params, str):
        try:
            params = json.loads(params)
        except json.JSONDecodeError:
            params = {}
    return {
        "task_id": row["task_id"],
        "status": row["status"],
        "conversation_id": row["conversation_id"],
        "file_id": row["file_id"],
        "image_message_id": row["message_id"],
        "callback_message_id": row["callback_message_id"],
        "provider_alias": row["provider_alias"],
        "model_name": row["model_name"],
        "api_type": row["api_type"],
        "prompt": row["prompt"],
        "callback_text": row["callback_text"],
        "params": params or {},
        "reference_file_ids": list(row.get("reference_file_ids") or ()),
        "mask_file_id": row.get("mask_file_id"),
        "error": row["error"],
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
        "completed_at": row["completed_at"].isoformat() if row["completed_at"] else None,
    }


async def _register_generation_task(
    pool: Any,
    *,
    conversation_id: int | None,
    provider_alias: str,
    model_name: str,
    api_type: str,
    prompt: str,
    callback_text: str | None,
    params: dict[str, Any],
    reference_file_ids: list[int] | None = None,
    mask_file_id: int | None = None,
) -> str:
    task_id = f"img_{uuid4().hex[:12]}"
    await pool.execute(
        """
        INSERT INTO image_generations (
            task_id, conversation_id, status, provider_alias, model_name, api_type,
            prompt, callback_text, params, reference_file_ids, mask_file_id
        )
        VALUES ($1, $2, 'pending', $3, $4, $5, $6, $7, $8::jsonb, $9::bigint[], $10)
        """,
        task_id,
        conversation_id,
        provider_alias,
        model_name,
        api_type,
        prompt,
        callback_text,
        json.dumps(params, ensure_ascii=False),
        reference_file_ids or [],
        mask_file_id,
    )
    return task_id


async def _complete_generation_task(
    pool: Any,
    task_id: str,
    *,
    ok: bool,
    file_id: int | None = None,
    image_message_id: int | None = None,
    callback_message_id: int | None = None,
    error: str | None = None,
) -> None:
    status = "completed" if ok else "failed"
    try:
        await pool.execute(
            """
            UPDATE image_generations
            SET status = $2,
                file_id = COALESCE($3, file_id),
                message_id = COALESCE($4, message_id),
                callback_message_id = COALESCE($5, callback_message_id),
                error = $6,
                completed_at = now()
            WHERE task_id = $1
            """,
            task_id,
            status,
            file_id,
            image_message_id,
            callback_message_id,
            error,
        )
    except Exception:
        logger.exception("generate_image: failed to update generation record %s", task_id)


async def _send_callback_text(
    *,
    message_service: MessageService,
    conversation_id: int,
    callback_text: str,
) -> int:
    sent = await message_service.send_message(
        SendMessageRequest(conversation_id=conversation_id, text=callback_text)
    )
    logger.info(
        "generate_image: callback text sent (message_id=%s, conversation_id=%s)",
        sent.message_id,
        conversation_id,
    )
    return sent.message_id


class ImageGenerationTool(Tool):
    """图像生成工具：调用图像生成 API 并将结果以图片消息发送到对话。"""

    @property
    def category(self) -> str:
        return "output"

    @property
    def group(self) -> str:
        return "image_generation"

    @property
    def required_capabilities(self) -> frozenset[str]:
        return frozenset({Capability.MESSAGE_SEND.value, Capability.MESSAGE_IMAGE.value})

    @property
    def is_builtin(self) -> bool:
        return False

    @property
    def name(self) -> str:
        return "generate_image"

    @property
    def description(self) -> str:
        return _DEFAULT_DESCRIPTION

    @property
    def parameters(self) -> dict[str, Any]:
        props = dict(_DEFAULT_PARAMETERS["properties"])
        if len(_CACHED_IMAGE_SLOTS) >= 2:
            lines = [f"选择绘图模型槽位（默认 {_CACHED_DEFAULT_SLOT or _CACHED_IMAGE_SLOTS[0]['name']}）："]
            for s in _CACHED_IMAGE_SLOTS:
                desc = f" — {s['description']}" if s.get("description") else ""
                lines.append(f"- {s['name']} ({s['model_name']}){desc}")
            props["slot"] = {
                "type": "string",
                "enum": [s["name"] for s in _CACHED_IMAGE_SLOTS],
                "description": "\n".join(lines),
            }
        return {
            "type": "object",
            "properties": props,
            "required": list(_DEFAULT_PARAMETERS["required"]),
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> Any:
        pool = context["pool"]
        prompt = params["prompt"]
        size = params.get("size") or _DEFAULT_SIZE
        aspect_ratio = params.get("aspect_ratio") or _DEFAULT_ASPECT_RATIO
        fmt = params.get("format") or _DEFAULT_FORMAT
        quality = params.get("quality") or _DEFAULT_QUALITY
        background = params.get("background") or _DEFAULT_BACKGROUND
        deliver = bool(params.get("deliver", True))
        requested_slot = str(params.get("slot") or "").strip().lower() or None
        raw_refs = params.get("reference_file_ids") or []
        reference_file_ids = [int(fid) for fid in raw_refs]
        raw_mask = params.get("mask_file_id")
        mask_file_id = int(raw_mask) if raw_mask is not None else None
        raw_callback_text = params.get("callback_text")
        callback_text = raw_callback_text.strip() if isinstance(raw_callback_text, str) else None
        if not callback_text:
            callback_text = None

        if mask_file_id is not None and not reference_file_ids:
            return {"error": "使用 mask_file_id 局部改图时，必须至少提供一张底图（reference_file_ids）"}

        img_cfg = await load_image_config(pool)
        slots: list[dict[str, Any]] = img_cfg.get("slots") or []
        if not slots:
            logger.warning("generate_image called but tool is not configured")
            return {"error": "图像生成工具未配置供应商和模型"}

        slot_name = requested_slot or img_cfg.get("default_slot") or slots[0]["name"]
        target_slot = next((s for s in slots if s["name"] == slot_name), None)
        if target_slot is None:
            available = ", ".join(s["name"] for s in slots)
            return {"error": f"未知绘图槽位 '{slot_name}'，可用槽位: {available}"}

        provider_alias = target_slot["provider_alias"]
        model_name = target_slot["model_name"]
        api_type = target_slot["api_type"] or "openai"
        request_timeout = int(target_slot.get("request_timeout") or _DEFAULT_REQUEST_TIMEOUT)

        if api_type == "gemini" and _is_imagen_model(model_name) and (reference_file_ids or mask_file_id is not None):
            return {
                "error": (
                    f"当前绑定的 Imagen 模型 ({model_name}) 仅支持纯文生图，不支持参考图或局部改图；"
                    "请切换到 Gemini 原生多模态生图模型或 OpenAI 图像编辑模型"
                )
            }

        prov_row = await pool.fetchrow(
            "SELECT base_urls, api_key FROM llm_providers WHERE alias = $1",
            provider_alias,
        )
        if not prov_row:
            logger.warning(
                "generate_image: provider '%s' no longer exists",
                provider_alias,
            )
            return {"error": f"供应商 '{provider_alias}' 不存在"}

        base_url = resolve_base_url(prov_row["base_urls"], api_type)
        if not base_url:
            logger.warning(
                "generate_image: provider '%s' has no %s base URL configured",
                provider_alias,
                api_type,
            )
            return {"error": f"供应商 '{provider_alias}' 未配置 {api_type} Base URL"}

        prepared_refs: list[PreparedImage] = []
        prepared_mask: PreparedImage | None = None
        if reference_file_ids or mask_file_id is not None:
            file_store: FileStore | None = context.get("file_store")
            if file_store is None:
                return {"error": "文件存储未初始化，无法读取参考图"}
            try:
                is_banana3 = api_type == "gemini" and _is_nano_banana_3(model_name)
                prepared_refs = await prepare_reference_images(
                    file_store,
                    reference_file_ids,
                    max_count=14 if is_banana3 else 8,
                )
                if mask_file_id is not None:
                    if is_banana3:
                        prepared_refs[0] = await ensure_min_image_area(prepared_refs[0])
                    base_img = prepared_refs[0]
                    prepared_mask = await prepare_mask_image(
                        file_store,
                        mask_file_id,
                        target_size=(base_img.width, base_img.height),
                        binary=is_banana3,
                    )
            except (FileStoreError, ValueError) as exc:
                return {"error": str(exc)}

        api_key = prov_row["api_key"]
        raw_conversation_id = context.get("conversation_id")
        conversation_id = int(raw_conversation_id) if isinstance(raw_conversation_id, int) else None
        task_params = {
            "slot": target_slot["name"],
            "size": size,
            "aspect_ratio": aspect_ratio,
            "format": fmt,
            "quality": quality,
            "background": background,
            "deliver": deliver,
        }
        task_id = await _register_generation_task(
            pool,
            conversation_id=conversation_id,
            provider_alias=provider_alias,
            model_name=model_name,
            api_type=api_type,
            prompt=prompt,
            callback_text=callback_text,
            params=task_params,
            reference_file_ids=reference_file_ids,
            mask_file_id=mask_file_id,
        )

        logger.info(
            "generate_image: dispatching async task %s provider=%s (%s) "
            "model=%s refs=%d mask=%s deliver=%s prompt[:60]=%r",
            task_id,
            provider_alias,
            api_type,
            model_name,
            len(prepared_refs),
            mask_file_id,
            deliver,
            prompt[:60],
        )

        with observability.scope(conversation_id=context.get("conversation_id"), response=None, trigger_event_id=None):
            asyncio.create_task(_generate_and_send(
                task_id=task_id,
                provider_alias=provider_alias,
                base_url=base_url,
                api_key=api_key,
                model_name=model_name,
                api_type=api_type,
                prompt=prompt,
                callback_text=callback_text,
                request_timeout=request_timeout,
                size=size,
                aspect_ratio=aspect_ratio,
                fmt=fmt,
                quality=quality,
                background=background,
                deliver=deliver,
                prepared_refs=prepared_refs,
                prepared_mask=prepared_mask,
                context=context,
            ), name=task_id)

        return {
            "status": "generating",
            "task_id": task_id,
            "slot": target_slot["name"],
            "model": model_name,
            "prompt": prompt,
            "reference_file_ids": reference_file_ids,
            "mask_file_id": mask_file_id,
            "deliver": deliver,
            "callback_text": callback_text,
            "request_timeout": request_timeout,
        }

    async def _call_openai(
        self,
        base_url: str,
        api_key: str,
        model: str,
        prompt: str,
        size: str = _DEFAULT_SIZE,
        fmt: str = _DEFAULT_FORMAT,
        quality: str = _DEFAULT_QUALITY,
        request_timeout: int = _DEFAULT_REQUEST_TIMEOUT,
        *,
        background: str = _DEFAULT_BACKGROUND,
        prepared_refs: list[PreparedImage] | None = None,
        prepared_mask: PreparedImage | None = None,
        provider_alias: str = "",
    ) -> tuple[str | None, str | None]:
        refs = prepared_refs or []
        if refs or prepared_mask is not None:
            return await self._call_openai_edits(
                base_url=base_url,
                api_key=api_key,
                model=model,
                prompt=prompt,
                size=size,
                fmt=fmt,
                quality=quality,
                background=background,
                prepared_refs=refs,
                prepared_mask=prepared_mask,
                request_timeout=request_timeout,
                provider_alias=provider_alias,
            )

        url = f"{base_url.rstrip('/')}/images/generations"
        payload: dict[str, Any] = {
            "model": model,
            "prompt": prompt,
            "n": 1,
            "size": size,
            "format": fmt,
            "quality": quality,
        }
        if background and background != "auto":
            payload["background"] = background
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        }
        logger.debug("generate_image: POST %s (model=%s)", url, model)
        async with (
            observability.model_call(slot="image", provider=provider_alias, model=model, api_type="openai") as call,
            aiohttp.ClientSession() as session,
            session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=request_timeout),
            ) as resp,
        ):
            resp.raise_for_status()
            data = await resp.json()
            call.usage = observability.api_usage(data, "openai")

            item = (data.get("data") or [{}])[0]
            if not item.get("url") and not item.get("b64_json"):
                raise RuntimeError("OpenAI images API returned no image data")
            return item.get("url"), item.get("b64_json")

    async def _call_openai_edits(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        prompt: str,
        size: str,
        fmt: str,
        quality: str,
        background: str,
        prepared_refs: list[PreparedImage],
        prepared_mask: PreparedImage | None,
        request_timeout: int,
        provider_alias: str,
    ) -> tuple[str | None, str | None]:
        url = f"{base_url.rstrip('/')}/images/edits"
        form = aiohttp.FormData()
        form.add_field("model", model)
        form.add_field("prompt", prompt)
        form.add_field("n", "1")
        if size and size != "auto":
            form.add_field("size", size)
        if quality and quality != "auto":
            form.add_field("quality", quality)
        if background and background != "auto":
            form.add_field("background", background)
        if fmt:
            form.add_field("output_format", fmt)

        image_field = "image" if len(prepared_refs) == 1 else "image[]"
        for ref in prepared_refs:
            form.add_field(image_field, ref.data, filename=ref.filename, content_type=ref.mime_type)
        if prepared_mask is not None:
            form.add_field("mask", prepared_mask.data, filename=prepared_mask.filename, content_type="image/png")

        headers = {"Authorization": f"Bearer {api_key}"}
        logger.debug(
            "generate_image: POST %s (model=%s refs=%d mask=%s)",
            url,
            model,
            len(prepared_refs),
            bool(prepared_mask),
        )
        async with (
            observability.model_call(slot="image", provider=provider_alias, model=model, api_type="openai") as call,
            aiohttp.ClientSession() as session,
            session.post(
                url,
                data=form,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=request_timeout),
            ) as resp,
        ):
            if resp.status >= 400:
                body = (await resp.text())[:500]
                raise RuntimeError(f"OpenAI images/edits failed (HTTP {resp.status}): {body}")
            data = await resp.json()
            call.usage = observability.api_usage(data, "openai")

            item = (data.get("data") or [{}])[0]
            if not item.get("url") and not item.get("b64_json"):
                raise RuntimeError("OpenAI images/edits API returned no image data")
            return item.get("url"), item.get("b64_json")

    async def _call_gemini(
        self,
        base_url: str,
        api_key: str,
        model: str,
        prompt: str,
        size: str = _DEFAULT_SIZE,
        fmt: str = _DEFAULT_FORMAT,
        quality: str = _DEFAULT_QUALITY,
        request_timeout: int = _DEFAULT_REQUEST_TIMEOUT,
        *,
        aspect_ratio: str = _DEFAULT_ASPECT_RATIO,
        background: str = _DEFAULT_BACKGROUND,
        prepared_refs: list[PreparedImage] | None = None,
        prepared_mask: PreparedImage | None = None,
        provider_alias: str = "",
    ) -> tuple[str | None, str | None]:
        if _is_imagen_model(model):
            return await self._call_gemini_imagen(
                base_url=base_url,
                api_key=api_key,
                model=model,
                prompt=prompt,
                size=size,
                fmt=fmt,
                quality=quality,
                request_timeout=request_timeout,
                provider_alias=provider_alias,
            )
        return await self._call_gemini_content(
            base_url=base_url,
            api_key=api_key,
            model=model,
            prompt=prompt,
            size=size,
            aspect_ratio=aspect_ratio,
            fmt=fmt,
            quality=quality,
            background=background,
            prepared_refs=prepared_refs or [],
            prepared_mask=prepared_mask,
            request_timeout=request_timeout,
            provider_alias=provider_alias,
        )

    async def _call_gemini_content(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        prompt: str,
        size: str,
        aspect_ratio: str,
        fmt: str = _DEFAULT_FORMAT,
        quality: str = _DEFAULT_QUALITY,
        background: str,
        prepared_refs: list[PreparedImage],
        prepared_mask: PreparedImage | None,
        request_timeout: int,
        provider_alias: str,
    ) -> tuple[str | None, str | None]:
        gemini_base = base_url.strip().rstrip("/")
        url = f"{gemini_base}/models/{model}:generateContent"
        is_banana3 = _is_nano_banana_3(model)

        parts: list[dict[str, Any]] = []
        for idx, ref in enumerate(prepared_refs):
            part: dict[str, Any] = {
                "inlineData": {
                    "mimeType": ref.mime_type,
                    "data": base64.b64encode(ref.data).decode("ascii"),
                }
            }
            if is_banana3 and prepared_mask is not None and idx == 0:
                part["imageMetadata"] = {"referenceType": "BASE_IMAGE"}
            parts.append(part)
        text_prompt = prompt
        if prepared_mask is not None:
            mask_part: dict[str, Any] = {
                "inlineData": {
                    "mimeType": prepared_mask.mime_type,
                    "data": base64.b64encode(prepared_mask.data).decode("ascii"),
                }
            }
            if is_banana3:
                mask_part["imageMetadata"] = {"referenceType": "MASK"}
            else:
                text_prompt = (
                    "The last attached image is an alpha inpainting mask for the first image: "
                    "modify only the transparent region of the mask and preserve all opaque areas unchanged.\n"
                    f"{text_prompt}"
                )
            parts.append(mask_part)
        if not is_banana3 and background == "transparent" and "transparent" not in text_prompt.lower():
            text_prompt = f"{text_prompt}\nUse a clean transparent background."
        parts.append({"text": text_prompt})

        gen_config: dict[str, Any] = {"responseModalities": ["TEXT", "IMAGE"]}
        image_config = _resolve_gemini_image_config(
            size,
            aspect_ratio,
            model=model,
            fmt=fmt,
            background=background,
        )
        if image_config:
            gen_config["imageConfig"] = image_config
        if is_banana3:
            thinking_level = _BANANA3_THINKING_LEVEL.get(quality.lower().strip())
            if thinking_level:
                gen_config["thinkingConfig"] = {"thinkingLevel": thinking_level}

        payload = {
            "contents": [{"role": "user", "parts": parts}],
            "generationConfig": gen_config,
        }
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
        logger.debug(
            "generate_image: POST %s (model=%s refs=%d mask=%s)",
            url,
            model,
            len(prepared_refs),
            bool(prepared_mask),
        )
        async with (
            observability.model_call(slot="image", provider=provider_alias, model=model, api_type="gemini") as call,
            aiohttp.ClientSession() as session,
            session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=request_timeout),
            ) as resp,
        ):
            if resp.status != 200:
                body = (await resp.text())[:500]
                raise RuntimeError(f"Gemini generateContent image API failed (HTTP {resp.status}): {body}")
            data = await resp.json()
            call.usage = observability.api_usage(data, "gemini")

            text_notes: list[str] = []
            for candidate in data.get("candidates") or []:
                content = candidate.get("content") or {}
                for part in content.get("parts") or []:
                    if part.get("thought"):
                        continue
                    inline = part.get("inlineData") or part.get("inline_data")
                    if isinstance(inline, dict) and inline.get("data"):
                        mime = str(inline.get("mimeType") or inline.get("mime_type") or "").lower()
                        if not mime or (mime.startswith("image/") and mime != "image/svg+xml"):
                            return None, str(inline["data"])
                    if isinstance(part.get("text"), str) and part["text"].strip():
                        text_notes.append(part["text"].strip())

            detail = f": {' '.join(text_notes)[:200]}" if text_notes else ""
            raise RuntimeError(f"Gemini generateContent returned no image{detail}")

    async def _call_gemini_imagen(
        self,
        *,
        base_url: str,
        api_key: str,
        model: str,
        prompt: str,
        size: str,
        fmt: str,
        quality: str,
        request_timeout: int,
        provider_alias: str,
    ) -> tuple[str | None, str | None]:
        gemini_base = base_url.strip().rstrip("/")
        url = f"{gemini_base}/models/{model}:generateImages"
        config: dict[str, Any] = {"numberOfImages": 1}
        if size and size != "auto":
            config["size"] = size
        if fmt:
            config["format"] = fmt
        if quality and quality != "auto":
            config["quality"] = quality
        payload = {
            "prompt": prompt,
            "config": config,
        }
        headers = {"Content-Type": "application/json", "x-goog-api-key": api_key}
        logger.debug("generate_image: POST %s (model=%s)", url, model)
        async with (
            observability.model_call(slot="image", provider=provider_alias, model=model, api_type="gemini") as call,
            aiohttp.ClientSession() as session,
            session.post(
                url,
                json=payload,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=request_timeout),
            ) as resp,
        ):
            if resp.status != 200:
                raise RuntimeError(f"Gemini generateImages API failed (HTTP {resp.status})")
            data = await resp.json()
            call.usage = observability.api_usage(data, "gemini")

            images = data.get("generatedImages", data.get("images", []))
            if not images:
                raise RuntimeError("Gemini API returned no images")
            image_b64 = images[0].get("image", {}).get("imageBytes")
            if not image_b64:
                raise RuntimeError("Gemini API returned no image bytes")
            return None, image_b64


class CheckImageQueueTool(Tool):
    """查询绘图队列状态并倒查历史生成记录与 prompt。"""

    @property
    def category(self) -> str:
        return "input"

    @property
    def group(self) -> str:
        return "image_generation"

    @property
    def name(self) -> str:
        return "check_image_queue"

    @property
    def description(self) -> str:
        return "查看当前进行中的绘图任务，并可按关键词倒查历史绘图记录、使用的 prompt 及对应的 file_id"

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "按 prompt 关键词搜索历史绘图记录（可选）",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 20,
                    "description": "返回的历史完成/失败记录条数，默认 5",
                },
                "all_conversations": {
                    "type": "boolean",
                    "description": "是否跨会话查询所有绘图记录；默认 false 仅查当前会话",
                },
            },
        }

    async def execute(self, params: dict[str, Any], context: dict[str, Any]) -> Any:
        pool = context["pool"]
        conversation_id = context.get("conversation_id")
        all_conversations = bool(params.get("all_conversations", False))
        limit = max(1, min(int(params.get("limit") or 5), 20))
        query = str(params.get("query") or "").strip()

        pending_conditions = ["status = 'pending'"]
        pending_args: list[Any] = []
        if not all_conversations and isinstance(conversation_id, int):
            pending_args.append(conversation_id)
            pending_conditions.append(f"conversation_id = ${len(pending_args)}")

        pending_rows = await pool.fetch(
            f"""
            SELECT *
            FROM image_generations
            WHERE {' AND '.join(pending_conditions)}
            ORDER BY created_at DESC, id DESC
            """,
            *pending_args,
        )

        history_conditions = ["status <> 'pending'"]
        history_args: list[Any] = []
        if not all_conversations and isinstance(conversation_id, int):
            history_args.append(conversation_id)
            history_conditions.append(f"conversation_id = ${len(history_args)}")
        if query:
            history_args.append(f"%{query}%")
            history_conditions.append(f"prompt ILIKE ${len(history_args)}")
        history_args.append(limit)

        history_rows = await pool.fetch(
            f"""
            SELECT *
            FROM image_generations
            WHERE {' AND '.join(history_conditions)}
            ORDER BY created_at DESC, id DESC
            LIMIT ${len(history_args)}
            """,
            *history_args,
        )

        pending = [_serialize_generation_row(row) for row in pending_rows]
        history = [_serialize_generation_row(row) for row in history_rows]
        return {
            "pending": pending,
            "completed": history,
            "pending_count": len(pending),
            "completed_count": len(history),
        }


async def _generate_and_send(
    *,
    task_id: str,
    base_url: str,
    api_key: str,
    model_name: str,
    api_type: str,
    prompt: str,
    callback_text: str | None,
    request_timeout: int,
    size: str,
    fmt: str,
    quality: str,
    context: dict[str, Any],
    aspect_ratio: str = _DEFAULT_ASPECT_RATIO,
    background: str = _DEFAULT_BACKGROUND,
    deliver: bool = True,
    prepared_refs: list[PreparedImage] | None = None,
    prepared_mask: PreparedImage | None = None,
    provider_alias: str = "",
) -> None:
    """后台 task：调 API → FileStore 落盘 → 可选按 file_id 发图 → VLM 描述 → 更新记录。"""
    tool = ImageGenerationTool()
    pool = context["pool"]
    refs = prepared_refs or []

    try:
        if api_type == "gemini":
            image_url, image_b64 = await tool._call_gemini(
                base_url,
                api_key,
                model_name,
                prompt,
                size,
                fmt,
                quality,
                request_timeout,
                aspect_ratio=aspect_ratio,
                background=background,
                prepared_refs=refs,
                prepared_mask=prepared_mask,
                provider_alias=provider_alias,
            )
        else:
            image_url, image_b64 = await tool._call_openai(
                base_url,
                api_key,
                model_name,
                prompt,
                size,
                fmt,
                quality,
                request_timeout,
                background=background,
                prepared_refs=refs,
                prepared_mask=prepared_mask,
                provider_alias=provider_alias,
            )
    except Exception as e:
        logger.exception(
            "generate_image: API call failed (model=%s api_type=%s)",
            model_name,
            api_type,
        )
        await _complete_generation_task(pool, task_id, ok=False, error=f"image API call failed: {e}")
        return

    if not image_url and not image_b64:
        logger.warning("generate_image: API returned no image data (model=%s)", model_name)
        await _complete_generation_task(
            pool,
            task_id,
            ok=False,
            error=f"image API returned no image data: {model_name}",
        )
        return

    logger.debug(
        "generate_image: received image (url=%s, b64_len=%d)",
        bool(image_url),
        len(image_b64) if image_b64 else 0,
    )

    message_service: MessageService = context["message_service"]
    store = context["store"]
    file_store: FileStore | None = context.get("file_store")
    conversation_id = context.get("conversation_id")
    if deliver and not isinstance(conversation_id, int):
        logger.warning("generate_image: current conversation id is missing")
        await _complete_generation_task(pool, task_id, ok=False, error="current conversation id is missing")
        return

    image_data: bytes | None = None
    stored_file: StoredFile | None = None
    try:
        if image_b64:
            image_data = base64.b64decode(image_b64)
        elif image_url:
            if file_store is not None:
                image_data = await file_store.fetch_bytes(
                    image_url,
                    max_bytes=file_store._max_bytes_for("image"),
                )
            else:
                async with aiohttp.ClientSession() as session:
                    from sophos.vision import fetch_image

                    fetch_result = await fetch_image(image_url, session)
                    if fetch_result:
                        image_data, _ = fetch_result
        if image_data is not None and file_store is not None:
            stored_file = await file_store.put_bytes(image_data, kind="image")
    except Exception as e:
        logger.exception("generate_image: failed to persist generated image")
        await _complete_generation_task(pool, task_id, ok=False, error=f"failed to store image: {e}")
        return

    message_id: int | None = None
    callback_message_id: int | None = None
    callback_error: str | None = None
    if deliver:
        assert isinstance(conversation_id, int)
        generation_meta = {
            "task_id": task_id,
            "model": model_name,
            "prompt": prompt,
            "reference_file_ids": [r.file_id for r in refs],
            "mask_file_id": prepared_mask.file_id if prepared_mask else None,
        }
        try:
            if stored_file is not None:
                initial_image_meta: dict[str, Any] = {"file_id": stored_file.id, "status": "completed"}
                if stored_file.phash:
                    initial_image_meta["hash"] = stored_file.phash
                sent = await message_service.send_message(
                    SendMessageRequest(
                        conversation_id=conversation_id,
                        attachment_ids=(stored_file.id,),
                        metadata={"images": [initial_image_meta], "generation": generation_meta},
                    )
                )
            else:
                if image_b64:
                    image_segment = {"type": "image", "data": {"base64": image_b64}}
                else:
                    image_segment = {"type": "image", "data": {"url": image_url}}
                sent = await message_service.send_message(
                    SendMessageRequest(
                        conversation_id=conversation_id,
                        inline_media=(image_segment,),
                        metadata={"generation": generation_meta},
                    )
                )
        except Exception as e:
            logger.exception("generate_image: failed to send image")
            await _complete_generation_task(
                pool,
                task_id,
                ok=False,
                file_id=stored_file.id if stored_file else None,
                error=f"failed to send image: {e}",
            )
            return

        message_id = sent.message_id
        logger.info(
            "generate_image: image sent (message_id=%s, file_id=%s, conversation_id=%s)",
            message_id,
            stored_file.id if stored_file else None,
            conversation_id,
        )

        if callback_text:
            try:
                callback_message_id = await _send_callback_text(
                    message_service=message_service,
                    conversation_id=conversation_id,
                    callback_text=callback_text,
                )
            except Exception as e:
                callback_error = f"failed to send callback text: {e}"
                logger.exception("generate_image: failed to send callback text")

    await _complete_generation_task(
        pool,
        task_id,
        ok=callback_error is None,
        file_id=stored_file.id if stored_file else None,
        image_message_id=message_id,
        callback_message_id=callback_message_id,
        error=callback_error,
    )

    # VLM 描述（直接复用内存字节，零二次下载）
    if image_data is not None:
        vision_provider = context.get("vision_provider")
        if vision_provider is not None:
            try:
                from sophos.vision import (
                    compute_hash,
                    describe_image,
                    get_or_create_cache_entry,
                    update_cache_after_explore,
                )

                hash_str = stored_file.phash if stored_file and stored_file.phash else await compute_hash(image_data)
                mime_type = stored_file.mime_type if stored_file else "image/png"
                if hash_str:
                    entry = await get_or_create_cache_entry(pool, hash_str)
                    description = await describe_image(
                        vision_provider,
                        image_data,
                        mime_type,
                        context_messages=None,
                        prev_description=entry.get("description", ""),
                    )
                    await update_cache_after_explore(pool, hash_str, description)
                    if message_id is not None:
                        meta_item: dict[str, Any] = {
                            "hash": hash_str,
                            "description": description,
                            "status": "completed",
                        }
                        if stored_file is not None:
                            meta_item["file_id"] = stored_file.id
                        await store.update_image_metadata(message_id, [meta_item])
                    logger.info(
                        "generate_image: VLM described image (file_id=%s, hash=%s, desc[:80]=%r)",
                        stored_file.id if stored_file else None,
                        hash_str,
                        description[:80],
                    )
            except Exception:
                logger.exception("generate_image: VLM description failed")


IMAGE_GEN_TOOLS: list[Tool] = [ImageGenerationTool(), CheckImageQueueTool()]
