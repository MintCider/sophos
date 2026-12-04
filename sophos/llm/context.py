"""上下文构建：将 MessageStore 的消息数据转换为 LLM 可用的 messages 列表。

两种模式：
- 多轮模式（默认）：每条消息独立为一个 Message，bot 消息用 assistant role
- 拍平模式（降级）：所有消息合并为单条 user message，兼容不支持连续 user message 的模型

通过 settings.llm_flatten_context 开关切换。

跨 context 背景注入（settings.cross_context_mode）：
- "inline"：每条带 background 的 Sophos 消息附带背景信息
- "off"：不注入
"""

import json
from typing import Any
from zoneinfo import ZoneInfo

from sophos import runtime_config
from sophos.config import settings
from sophos.llm.provider import Message
from sophos.message_store import MessageStore


async def build_chat_context(
    store: MessageStore,
    *,
    conversation_id: int,
    system_prompt: str,
) -> list[Message]:
    """从 MessageStore 构建 LLM 对话上下文。

    Args:
        store:         消息存储实例
        conversation_id: Sophos 内部会话 ID
        system_prompt: 系统提示词

    Returns:
        OpenAI 格式的 messages 列表，以 system message 开头
    """
    messages, _ = await build_chat_context_snapshot(
        store,
        conversation_id=conversation_id,
        system_prompt=system_prompt,
    )
    return messages


def build_messages_from_rows(
    rows: list[dict[str, Any]],
    system_prompt: str,
) -> tuple[list[Message], int, tuple[int | None, ...]]:
    """将已加载的消息行构建为 LLM messages、可见游标及对应的消息 ID 序列。"""
    visible_cursor = max((int(row["id"]) for row in rows), default=0)
    inline_bg = runtime_config.get("cross_context_mode") != "off"
    if runtime_config.get("llm_flatten_context"):
        messages = _build_flat(rows, system_prompt, inline_bg=inline_bg)
        history_ids: tuple[int | None, ...] = (None, visible_cursor if rows else None)
    else:
        messages = _build_multi_turn(rows, system_prompt, inline_bg=inline_bg)
        history_ids = (None, *(int(row["id"]) for row in rows))
    return messages, visible_cursor, history_ids


async def build_chat_context_snapshot(
    store: MessageStore,
    *,
    conversation_id: int,
    system_prompt: str,
) -> tuple[list[Message], int]:
    """构建连续完成上下文，并返回最后实际可见的消息 DB id。"""
    rows = await store.get_context(
        conversation_id=conversation_id,
        include_co_account=runtime_config.get("include_co_account_in_context"),
    )
    messages, visible_cursor, _ = build_messages_from_rows(rows, system_prompt)
    return messages, visible_cursor


def _build_multi_turn(
    rows: list[dict[str, Any]],
    system_prompt: str,
    *,
    inline_bg: bool = False,
) -> list[Message]:
    """多轮模式：每条消息独立，bot 消息用 assistant role。"""
    messages: list[Message] = [{"role": "system", "content": system_prompt}]
    for row in rows:
        messages.append({
            "role": "assistant" if row.get("source") == "sophos" else "user",
            "content": format_history_message(row, inline_bg=inline_bg),
        })
    return messages


def _build_flat(
    rows: list[dict[str, Any]],
    system_prompt: str,
    *,
    inline_bg: bool = False,
) -> list[Message]:
    """拍平模式：所有消息合并为单条 user message。"""
    chat_log = "\n".join(format_history_message(row, inline_bg=inline_bg) for row in rows)
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": f"以下是最近的聊天记录：\n\n{chat_log}"},
    ]


# ── 格式化工具（公开 API，供 QueryMessagesTool 等复用）────


def format_history_message(row: dict[str, Any], *, inline_bg: bool = False) -> str:
    bot = row.get("source") == "sophos"
    schema = runtime_config.get("llm_bot_schema" if bot else "llm_user_schema")
    if (reply_to := row.get("reply_to_message_id")) is not None:
        if "{{mid}}" in schema:
            schema = schema.replace("{{mid}}", "{{mid}}" + f" · 回复 #{reply_to}")
        else:
            schema = schema.replace("{{message}}", f"[回复 #{reply_to}] " + "{{message}}")
    line = apply_schema(
        schema,
        time=format_timestamp(row), mid=str(row.get("message_id", row.get("id", ""))),
        name=(settings.bot_nickname or "Sophos") if bot else get_display_name(row),
        uid=str(row.get("user_id") or ""), message=_history_body(row),
    )
    return _maybe_append_inline_bg(line, row) if bot and inline_bg else line


def _label(kind: str, *details: Any) -> str:
    value = " ".join(str(item) for item in details if item is not None and item != "")
    return f"[{kind}: {value}]" if value else f"[{kind}]"


def _history_body(row: dict[str, Any]) -> str:
    segments = row.get("raw_message") or []
    extra = row.get("extra") or {}
    if isinstance(segments, str):
        segments = json.loads(segments)
    if isinstance(extra, str):
        extra = json.loads(extra)
    plain = row.get("plain_text") or ""
    previews = iter(extra.get("rich_previews") or ())
    infos = extra.get("images") or []
    all_images_described = bool(infos) and len(infos) == sum(seg.get("type") == "image" for seg in segments)
    images = iter(infos)
    parts = []
    for seg in segments:
        kind, data = seg.get("type"), seg.get("data") or {}
        if kind == "reply":
            if row.get("reply_to_message_id") is None:
                parts.append("[回复]")
        elif kind == "text":
            parts.append(data.get("text", ""))
        elif kind == "mention":
            parts.append(f"@{data.get('display_name') or data.get('user_id') or '用户'}")
        elif kind == "mention_all":
            parts.append("@全体成员")
        elif kind == "image":
            # The vision pipeline processes image segments with a URL, in order.
            info = next(images, None) if all_images_described or data.get("url") or data.get("file_id") else None
            if info:
                parts.append(_image_label(info))
            elif extra.get("images_recognizing") or row.get("enrichment_status") in {"pending", "streaming"}:
                parts.append("[图片识别中]")
            elif row.get("enrichment_status") == "failed":
                parts.append("[图片解析失败]")
            elif data.get("file_id") is not None:
                parts.append(_label(f"图片#f{data['file_id']}", data.get("description") or data.get("summary")))
            else:
                parts.append(_label("图片", data.get("description") or data.get("summary")))
        elif kind in {"rich_card", "message_bundle"}:
            preview = next(previews, None)
            if not preview and kind == "rich_card" and any(data.get(key) for key in ("title", "summary", "url")):
                preview = _label("卡片", data.get("title"), data.get("summary"), data.get("url"))
            elif not preview and kind == "message_bundle":
                preview = data.get("summary")
            if not preview and plain and plain != "".join(
                s["data"]["text"] for s in segments if s.get("type") == "text"
            ).strip():  # Earlier rows store expanded cards/bundles as a single text.
                return " ".join(filter(None, (plain, format_image_descriptions(row))))
            parts.append(preview or ("[卡片]" if kind == "rich_card" else "[合并转发]"))
        elif kind == "link":
            parts.append(_label("链接", data.get("title"), data.get("url")))
        elif kind == "file":
            size = data.get("size")
            file_tag = f"文件#f{data['file_id']}" if data.get("file_id") is not None else "文件"
            parts.append(_label(file_tag, data.get("name"), f"{size} B" if size is not None else None))
        elif kind == "emoji":
            parts.append(_label("表情", data.get("name")))
        elif kind == "audio":
            parts.append(_label("语音", data.get("transcript")))
        elif kind == "video":
            parts.append(_label("视频", data.get("summary")))
        else:
            parts.append(_label(data.get("segment_type") or kind or "消息"))
    return "".join(parts) if segments else " ".join(filter(None, (plain, format_image_descriptions(row))))


def apply_schema(
    schema: str,
    *,
    time: str = "",
    mid: str = "",
    name: str = "",
    uid: str = "",
    message: str = "",
) -> str:
    """应用 schema 模板，替换 {{placeholder}} 占位符。"""
    return (
        schema.replace("{{time}}", time)
        .replace("{{mid}}", mid)
        .replace("{{name}}", name)
        .replace("{{uid}}", uid)
        .replace("{{message}}", message)
    )


def describe_schema(schema: str) -> str:
    """将 schema 模板转为人类可读的格式说明（给 LLM 看）。"""
    return apply_schema(
        schema,
        time="时间",
        mid="消息ID",
        name="昵称",
        uid="用户ID",
        message="内容",
    )


def format_timestamp(row: dict[str, Any]) -> str:
    """将 UTC 时间戳转为本地时间字符串 YYYY-MM-DD HH:MM。"""
    ts = row.get("timestamp")
    if ts is None:
        return "????-??-?? ??:??"
    local_time = ts.astimezone(ZoneInfo(settings.timezone))
    return local_time.strftime("%Y-%m-%d %H:%M")


def get_display_name(row: dict[str, Any]) -> str:
    """获取显示名：优先群名片 card，其次昵称 nickname。"""
    card = row.get("card", "")
    if card:
        return card
    return row.get("nickname", "") or str(row.get("user_id", "未知"))


# ── 跨 context 背景格式化 ─────────────────────────────────


def format_image_descriptions(row: dict[str, Any], *, brief: int | None = None) -> str:
    """从 extra.images 提取图片描述，格式化为 [图片(hash): desc]。

    brief：给定时省略 hash，描述截断到该长度（trigger 等精简视图用）。
    """
    extra = row.get("extra")
    if isinstance(extra, str):
        extra = json.loads(extra)
    if extra and extra.get("images_recognizing"):
        return "[图片识别中]"
    if not extra:
        if row.get("enrichment_status") == "failed":
            raw = row.get("raw_message") or []
            if isinstance(raw, str):
                raw = json.loads(raw)
            if any(isinstance(seg, dict) and seg.get("type") == "image" for seg in raw):
                return "[图片解析失败]"
            return "[消息解析失败]"
        return ""
    images = extra.get("images")
    if not images:
        return ""
    return " ".join(_image_label(img, brief=brief) for img in images)


def _image_label(img: dict[str, Any], *, brief: int | None = None) -> str:
    if img.get("status") == "failed":
        return "[图片解析失败]"
    desc = img.get("description", "")
    if brief is not None:
        desc = " ".join(desc.split())
        return _label("图片", desc[:brief] + "…" if len(desc) > brief else desc)
    file_id = img.get("file_id")
    sticker_id = img.get("sticker_id")
    if sticker_id is not None:
        prefix = f"表情包#s{sticker_id}/f{file_id}" if file_id is not None else f"表情包#s{sticker_id}"
        return _label(prefix, desc)
    if file_id is not None:
        return _label(f"图片#f{file_id}", desc)
    return _label(f"图片({img['hash']})" if img.get("hash") else "图片", desc)


def _maybe_append_inline_bg(content: str, row: dict[str, Any]) -> str:
    """inline 模式：如果消息带 cross_context 背景，附加到内容末尾。"""
    extra = row.get("extra")
    if isinstance(extra, str):
        extra = json.loads(extra)
    if not extra:
        return content
    cc = extra.get("cross_context")
    if not cc:
        return content

    summary = cc.get("summary", "")
    source_type = cc.get("source_type", "unknown")
    source_id = cc.get("source_id", "")
    ts = format_timestamp(row)

    type_label = "群聊" if source_type == "group" else "私聊"
    return f"{content}\n---\n[背景] 来自{type_label} {source_id}（{ts}）：{summary}"


# ── Tool loop 上下文刷新 ─────────────────────────────────


def format_new_messages(
    rows: list[dict[str, Any]],
    *,
    self_user_id: int | None = None,
) -> str | None:
    """将新到达的消息格式化为注入文本。无新消息返回 None。

    - 他人消息：用 llm_user_schema
    - 自己的消息（source='sophos'）：用 llm_bot_schema，让模型认出自己已发的内容
    """
    if not rows:
        return None

    return "[新消息 - 以下是你处理期间新到达的消息]\n" + "\n".join(format_history_message(row) for row in rows)
