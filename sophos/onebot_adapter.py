"""OneBot 11 adapter for the platform-neutral messaging boundary."""

from __future__ import annotations

import base64
import logging
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from sophos.config import settings
from sophos.file_store import normalize_md5_hex
from sophos.onebot_api import OneBotAPI

if TYPE_CHECKING:
    from sophos.file_store import FileStore
from sophos.platform import (
    AdapterSendRequest,
    AdapterSendResult,
    Capability,
    ConversationInfo,
    ConversationKind,
    ConversationRef,
    EnrichedContent,
    IdentityRef,
    MemberInfo,
    MemberRole,
    MessageEvent,
)
from sophos.platform_store import PlatformStore
from sophos.segment import expand_segments

logger = logging.getLogger(__name__)


class OneBot11Adapter:
    capabilities = frozenset(
        {
            Capability.MESSAGE_SEND,
            Capability.MESSAGE_REPLY,
            Capability.MESSAGE_MENTION,
            Capability.MESSAGE_IMAGE,
            Capability.MESSAGE_ATTACHMENT,
            Capability.MESSAGE_RECALL,
            Capability.MESSAGE_PIN,
            Capability.MEMBER_LIST,
            Capability.MEMBER_INFO,
            Capability.MEMBER_KICK,
            Capability.MEMBER_MUTE,
            Capability.MEMBER_NICKNAME,
            Capability.MEMBER_TITLE,
            Capability.MEMBER_ROLE,
            Capability.CONVERSATION_INFO,
            Capability.CONVERSATION_RENAME,
            Capability.CONVERSATION_MUTE_ALL,
            Capability.CONVERSATION_ANNOUNCE,
            Capability.CONVERSATION_LEAVE,
            Capability.AVATAR,
            Capability.FILE_UPLOAD,
        }
    )

    def __init__(
        self,
        *,
        api: OneBotAPI,
        platform_store: PlatformStore,
        binding_id: int,
        account_id: int,
        self_identity: IdentityRef,
        file_store: FileStore | None = None,
    ) -> None:
        self.api = api
        self.platform_store = platform_store
        self.binding_id = binding_id
        self.account_id = account_id
        self.self_identity = self_identity
        self.file_store = file_store

    @classmethod
    async def create(
        cls,
        *,
        api: OneBotAPI,
        platform_store: PlatformStore,
        self_external_id: str,
        implementation: str,
        display_name: str = "",
        file_store: FileStore | None = None,
    ) -> OneBot11Adapter:
        """``implementation`` names the binding: message IDs are only meaningful to the
        OneBot implementation (NapCat, SnowLuma, ...) that issued them."""
        self_identity = await platform_store.resolve_identity(
            platform="qq",
            identity_namespace="global",
            external_user_id=self_external_id,
            display_name=display_name,
            metadata={"is_bot_account": True},
        )
        account_id, binding_id = await platform_store.ensure_account_binding(
            platform="qq",
            identity_namespace="global",
            external_account_id=self_external_id,
            adapter_kind="onebot11",
            binding_name=implementation,
            display_name=display_name,
        )
        return cls(
            api=api,
            platform_store=platform_store,
            binding_id=binding_id,
            account_id=account_id,
            self_identity=self_identity,
            file_store=file_store,
        )

    async def normalize_event(self, event: dict[str, Any]) -> MessageEvent | None:
        if event.get("post_type") not in {"message", "message_sent"}:
            return None
        if event.get("message_id") is None:
            return None
        message_type = event.get("message_type", "private")
        sender_external_id = str(event.get("user_id") or event.get("sender", {}).get("user_id") or "")
        if not sender_external_id:
            return None

        if message_type == "group":
            external_conversation_id = str(event.get("group_id") or "")
            kind = ConversationKind.GROUP
            conversation_name = str(event.get("group_name") or "")
        else:
            kind = ConversationKind.DIRECT
            if sender_external_id != self.self_identity.external_user_id:
                external_conversation_id = sender_external_id
            else:
                # OneBot implementations differ for self-message echoes. Only accept an
                # explicit peer; Sophos-originated sends are already stored by MessageService.
                peer = event.get("target_id") or event.get("peer_id") or event.get("peer_user_id")
                if not peer:
                    logger.warning("Ignoring OneBot private self echo without an explicit peer")
                    return None
                external_conversation_id = str(peer)
            conversation_name = ""
        if not external_conversation_id:
            return None

        sender_data = event.get("sender") or {}
        # A group temp session is a direct conversation scoped under its source group;
        # replying requires that group's ID.
        parent_conversation_id = None
        temp_group_id = sender_data.get("group_id") if event.get("sub_type") == "group" else None
        if kind == ConversationKind.DIRECT and temp_group_id:
            source_group = await self.platform_store.resolve_conversation(
                account_id=self.account_id,
                kind=ConversationKind.GROUP,
                external_conversation_id=str(temp_group_id),
            )
            parent_conversation_id = source_group.conversation_id
        conversation = await self.platform_store.resolve_conversation(
            account_id=self.account_id,
            kind=kind,
            external_conversation_id=external_conversation_id,
            parent_conversation_id=parent_conversation_id,
            display_name=conversation_name,
        )
        nickname = str(sender_data.get("nickname") or "").strip()
        card = str(sender_data.get("card") or "").strip()
        display_name = card or nickname
        sender_meta: dict[str, Any] = {}
        if nickname:
            sender_meta["nickname"] = nickname
        if kind == ConversationKind.GROUP:
            sender_meta["card"] = card
            sender_meta["cards"] = {str(conversation.conversation_id): card}
        sender = await self.platform_store.resolve_identity(
            platform="qq",
            identity_namespace="global",
            external_user_id=sender_external_id,
            display_name=display_name,
            metadata=sender_meta,
        )
        raw_segments = event.get("message") if isinstance(event.get("message"), list) else []
        segments = await self._normalize_segments(raw_segments)
        plain_text = "".join(
            segment.get("data", {}).get("text", "")
            for segment in segments
            if isinstance(segment, dict) and segment.get("type") == "text"
        )
        raw_time = event.get("time")
        occurred_at = datetime.fromtimestamp(raw_time, tz=UTC) if raw_time else datetime.now(tz=UTC)
        return MessageEvent(
            adapter_binding_id=self.binding_id,
            account_id=self.account_id,
            conversation=conversation,
            sender=sender,
            self_identity=self.self_identity,
            external_message_id=str(event["message_id"]),
            segments=segments,
            plain_text=plain_text.strip(),
            occurred_at=occurred_at,
            source="co_account" if sender.identity_id == self.self_identity.identity_id else "user",
            raw_payload=event,
            metadata={
                "onebot_post_type": event.get("post_type", "message"),
                "mentioned_self": any(
                    segment.get("type") == "mention"
                    and segment.get("data", {}).get("user_id") == self.self_identity.user_id
                    for segment in segments
                ),
                "leading_self_mention": bool(
                    segments
                    and segments[0].get("type") == "mention"
                    and segments[0].get("data", {}).get("user_id") == self.self_identity.user_id
                ),
                "requires_content_enrichment": any(
                    segment.get("type") not in {"text", "image"} for segment in segments
                ),
            },
        )

    async def enrich_message_content(
        self,
        message: MessageEvent,
        *,
        store: Any,
        http_session: Any,
        vision_provider: Any,
        on_first_token: Any = None,
    ) -> EnrichedContent:
        """Render OneBot-specific rich segments behind the adapter boundary."""
        raw_segments = message.raw_payload.get("message")
        if not isinstance(raw_segments, list):
            return EnrichedContent(message.plain_text)
        group_id = (
            self._coerce_id(message.conversation.external_conversation_id)
            if message.conversation.kind == ConversationKind.GROUP
            else None
        )
        previews: list[str] = []
        text = await expand_segments(
            raw_segments,
            api=self.api,
            store=store,
            session=http_session,
            pool=store.pool,
            vision_provider=vision_provider,
            group_id=group_id,
            adapter_binding_id=message.adapter_binding_id,
            conversation_id=message.conversation.conversation_id,
            on_first_token=on_first_token,
            rich_previews=previews,
        )
        return EnrichedContent(text, tuple(previews))

    async def _normalize_segments(self, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        normalized: list[dict[str, Any]] = []
        for segment in segments:
            segment_type = str(segment.get("type") or "")
            data = segment.get("data") if isinstance(segment.get("data"), dict) else {}
            if segment_type == "text":
                normalized.append({"type": "text", "data": {"text": str(data.get("text", ""))}})
            elif segment_type == "at":
                external_user_id = str(data.get("qq") or "")
                if external_user_id == "all":
                    normalized.append({"type": "mention_all", "data": {}})
                elif external_user_id:
                    identity = await self.platform_store.resolve_identity(
                        platform="qq",
                        identity_namespace="global",
                        external_user_id=external_user_id,
                        display_name=str(data.get("name") or ""),
                    )
                    normalized.append(
                        {
                            "type": "mention",
                            "data": {"user_id": identity.user_id, "display_name": identity.display_name},
                        }
                    )
            elif segment_type == "reply":
                external_message_id = data.get("id")
                if external_message_id is not None:
                    normalized.append(
                        {
                            "type": "reply",
                            "data": {"external_message_id": str(external_message_id)},
                        }
                    )
            elif segment_type == "image":
                image_data = {
                    key: data[key] for key in ("url", "file", "file_id", "summary") if data.get(key) is not None
                }
                content_md5 = normalize_md5_hex(str(data.get("file") or ""))
                if content_md5:
                    image_data["content_md5"] = content_md5
                if data.get("sub_type") in (1, "1") or data.get("summary") == "[动画表情]":
                    image_data["is_sticker"] = True
                normalized.append({"type": "image", "data": image_data})
            elif segment_type == "face":
                normalized.append({"type": "emoji", "data": {"platform": "qq", "external_id": str(data.get("id", ""))}})
            elif segment_type == "record":
                normalized.append({"type": "audio", "data": dict(data)})
            elif segment_type == "forward":
                normalized.append({"type": "message_bundle", "data": {"external_id": str(data.get("id", ""))}})
            elif segment_type in {"json", "xml"}:
                normalized.append(
                    {"type": "rich_card", "data": {"format": segment_type, "payload": data.get("data", "")}}
                )
            elif segment_type == "share":
                normalized.append(
                    {
                        "type": "link",
                        "data": {key: data[key] for key in ("title", "url", "content", "image") if data.get(key)},
                    }
                )
            elif segment_type == "video":
                normalized.append({"type": "video", "data": dict(data)})
            elif segment_type == "file":
                normalized.append({"type": "file", "data": {"name": data.get("name"), "size": data.get("size")}})
            else:
                normalized.append(
                    {
                        "type": "platform_segment",
                        "data": {"platform": "qq", "segment_type": segment_type, "payload": dict(data)},
                    }
                )
        return normalized

    async def send_message(self, request: AdapterSendRequest) -> AdapterSendResult:
        segments = await self._to_onebot_segments(request.segments)
        params: dict[str, Any] = {"message": segments}
        conversation = request.conversation
        if conversation.kind == ConversationKind.GROUP:
            params.update(message_type="group", group_id=self._coerce_id(conversation.external_conversation_id))
        elif conversation.kind == ConversationKind.DIRECT:
            params.update(message_type="private", user_id=self._coerce_id(conversation.external_conversation_id))
            if conversation.parent_conversation_id is not None:
                source_group = await self.platform_store.get_conversation(conversation.parent_conversation_id)
                if source_group is None:
                    raise ValueError(f"temp session source group {conversation.parent_conversation_id} not found")
                params["group_id"] = self._coerce_id(source_group.external_conversation_id)
        else:
            raise ValueError(f"OneBot 11 cannot send to {conversation.kind.value} conversations")
        result = await self.api.call("send_msg", params)
        external_message_id = result.get("message_id")
        if external_message_id is None:
            raise RuntimeError("OneBot send_msg returned no message_id")
        return AdapterSendResult(
            external_message_id=str(external_message_id),
            occurred_at=datetime.now(tz=UTC),
            raw_payload=result,
        )

    async def recall_message(self, conversation: ConversationRef, external_message_id: str) -> None:
        del conversation
        await self.api.call("delete_msg", {"message_id": self._coerce_id(external_message_id)})

    async def upload_file(
        self,
        conversation: ConversationRef,
        *,
        file_id: int,
        filename: str,
    ) -> AdapterSendResult:
        """Upload a non-image file via OneBot upload_group_file / upload_private_file."""
        if self.file_store is None:
            raise RuntimeError("OneBot11Adapter requires file_store to upload files")
        raw_bytes = await self.file_store.read(file_id)
        safe_name = Path(filename or f"file_{file_id}").name or f"file_{file_id}"
        handoff_root = Path(settings.handoff_dir)
        handoff_path: Path | None = None
        try:
            handoff_root.mkdir(parents=True, exist_ok=True)
            handoff_path = handoff_root / f"{uuid.uuid4().hex}_{safe_name}"
            handoff_path.write_bytes(raw_bytes)
            file_arg = str(handoff_path)
        except OSError:
            file_arg = f"base64://{base64.b64encode(raw_bytes).decode('ascii')}"

        try:
            if conversation.kind == ConversationKind.GROUP:
                result = await self.api.call(
                    "upload_group_file",
                    {
                        "group_id": self._coerce_id(conversation.external_conversation_id),
                        "file": file_arg,
                        "name": safe_name,
                    },
                )
            elif conversation.kind == ConversationKind.DIRECT:
                result = await self.api.call(
                    "upload_private_file",
                    {
                        "user_id": self._coerce_id(conversation.external_conversation_id),
                        "file": file_arg,
                        "name": safe_name,
                    },
                )
            else:
                raise ValueError(f"OneBot 11 cannot upload files to {conversation.kind.value} conversations")
        finally:
            if handoff_path is not None:
                handoff_path.unlink(missing_ok=True)

        return AdapterSendResult(
            external_message_id=str((result or {}).get("message_id") or f"file:{uuid.uuid4().hex[:12]}"),
            occurred_at=datetime.now(tz=UTC),
            raw_payload=result if isinstance(result, dict) else {},
        )

    # ── ConversationAdmin ────────────────────────────────

    async def get_conversation_info(self, conversation: ConversationRef) -> ConversationInfo:
        data = await self.api.call("get_group_info", {"group_id": self._group_id(conversation), "no_cache": True})
        return ConversationInfo(
            conversation_id=conversation.conversation_id,
            display_name=str(data.get("group_name") or conversation.display_name),
            member_count=data.get("member_count"),
            max_member_count=data.get("max_member_count"),
            extra={key: data[key] for key in ("group_memo", "group_create_time") if data.get(key)},
        )

    async def list_conversation_members(self, conversation: ConversationRef) -> list[MemberInfo]:
        rows: Any = await self.api.call("get_group_member_list", {"group_id": self._group_id(conversation)})
        members: list[MemberInfo] = []
        for row in rows if isinstance(rows, list) else rows.get("members", []):
            member = await self._member_from_row(row, conversation_id=conversation.conversation_id)
            if member is not None:
                members.append(member)
        return members

    async def get_member_info(self, conversation: ConversationRef, user_id: int) -> MemberInfo:
        row = await self.api.call(
            "get_group_member_info",
            {**await self._member_params(conversation, user_id), "no_cache": True},
        )
        member = await self._member_from_row(row, conversation_id=conversation.conversation_id)
        if member is None:
            raise ValueError(f"用户 {user_id} 不在该群中")
        return member

    async def sync_known_group_members(self, conversation: ConversationRef) -> int:
        """Refresh nickname/card for already-known users in a group without creating new users."""
        rows: Any = await self.api.call(
            "get_group_member_list",
            {"group_id": self._group_id(conversation), "no_cache": True},
        )
        items = rows if isinstance(rows, list) else rows.get("members", [])
        profiles: list[dict[str, Any]] = []
        for row in items:
            ext_id = str(row.get("user_id") or "")
            if not ext_id:
                continue
            nickname = str(row.get("nickname") or "").strip()
            card = str(row.get("card") or "").strip()
            meta: dict[str, Any] = {
                "cards": {str(conversation.conversation_id): card},
            }
            if card:
                meta["card"] = card
            if nickname:
                meta["nickname"] = nickname
            profiles.append(
                {
                    "external_user_id": ext_id,
                    "display_name": card or nickname,
                    "metadata": meta,
                }
            )
        return await self.platform_store.sync_existing_identities(
            platform="qq",
            identity_namespace="global",
            profiles=profiles,
        )

    async def kick_member(
        self, conversation: ConversationRef, user_id: int, *, block: bool = False, reason: str | None = None
    ) -> None:
        del reason  # OneBot 11 has no reason field.
        await self.api.call(
            "set_group_kick",
            {**await self._member_params(conversation, user_id), "reject_add_request": block},
        )

    async def mute_member(
        self, conversation: ConversationRef, user_id: int, *, duration_seconds: int, reason: str | None = None
    ) -> None:
        del reason
        await self.api.call(
            "set_group_ban",
            {**await self._member_params(conversation, user_id), "duration": max(int(duration_seconds), 0)},
        )

    async def set_member_nickname(self, conversation: ConversationRef, user_id: int, nickname: str) -> None:
        await self.api.call("set_group_card", {**await self._member_params(conversation, user_id), "card": nickname})

    async def set_member_title(self, conversation: ConversationRef, user_id: int, title: str) -> None:
        await self.api.call(
            "set_group_special_title",
            {**await self._member_params(conversation, user_id), "special_title": title},
        )

    async def set_member_role(self, conversation: ConversationRef, user_id: int, role: MemberRole) -> None:
        if role == MemberRole.OWNER:
            raise ValueError("OneBot 11 不支持转让群主")
        await self.api.call(
            "set_group_admin",
            {**await self._member_params(conversation, user_id), "enable": role == MemberRole.ADMIN},
        )

    async def rename_conversation(self, conversation: ConversationRef, name: str) -> None:
        await self.api.call("set_group_name", {"group_id": self._group_id(conversation), "group_name": name})

    async def set_conversation_mute_all(self, conversation: ConversationRef, enabled: bool) -> None:
        await self.api.call("set_group_whole_ban", {"group_id": self._group_id(conversation), "enable": enabled})

    async def post_announcement(self, conversation: ConversationRef, text: str) -> None:
        # go-cqhttp / NapCat extension, not part of the OneBot 11 standard.
        await self.api.call("_send_group_notice", {"group_id": self._group_id(conversation), "content": text})

    async def set_message_pinned(self, conversation: ConversationRef, external_message_id: str, pinned: bool) -> None:
        # Essence messages: go-cqhttp / NapCat extension.
        self._group_id(conversation)
        action = "set_essence_msg" if pinned else "delete_essence_msg"
        await self.api.call(action, {"message_id": self._coerce_id(external_message_id)})

    async def leave_conversation(self, conversation: ConversationRef) -> None:
        await self.api.call("set_group_leave", {"group_id": self._group_id(conversation), "is_dismiss": False})

    def _group_id(self, conversation: ConversationRef) -> int | str:
        if conversation.kind != ConversationKind.GROUP:
            raise ValueError("OneBot 11 群管理操作仅适用于群聊会话")
        return self._coerce_id(conversation.external_conversation_id)

    async def _member_params(self, conversation: ConversationRef, user_id: int) -> dict[str, Any]:
        group_id = self._group_id(conversation)
        identity = await self.platform_store.get_identity_for_account(user_id=user_id, account_id=self.account_id)
        if identity is None:
            raise ValueError(f"用户 {user_id} 没有 QQ 身份")
        return {"group_id": group_id, "user_id": self._coerce_id(identity.external_user_id)}

    async def _member_from_row(
        self,
        row: dict[str, Any],
        *,
        conversation_id: int | None = None,
    ) -> MemberInfo | None:
        external_user_id = str(row.get("user_id") or "")
        if not external_user_id:
            return None
        nickname = str(row.get("nickname") or "").strip()
        card = str(row.get("card") or "").strip()
        meta: dict[str, Any] = {"card": card}
        if nickname:
            meta["nickname"] = nickname
        if conversation_id is not None:
            meta["cards"] = {str(conversation_id): card}
        identity = await self.platform_store.resolve_identity(
            platform="qq",
            identity_namespace="global",
            external_user_id=external_user_id,
            display_name=card or nickname,
            metadata=meta,
        )
        role = str(row.get("role") or "member")
        return MemberInfo(
            user_id=identity.user_id,
            display_name=card or nickname or identity.display_name,
            role=MemberRole(role) if role in MemberRole._value2member_map_ else MemberRole.MEMBER,
            nickname=card,
            title=str(row.get("title") or ""),
            joined_at=self._timestamp(row.get("join_time")),
            last_active_at=self._timestamp(row.get("last_sent_time")),
            muted_until=self._timestamp(row.get("shut_up_timestamp")),
            extra={key: row[key] for key in ("level",) if row.get(key)},
        )

    @staticmethod
    def _timestamp(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromtimestamp(int(value), tz=UTC)
        except (TypeError, ValueError, OverflowError):
            return None

    async def _to_onebot_segments(self, segments: list[dict[str, Any]]) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for segment in segments:
            segment_type = segment.get("type")
            data = segment.get("data", {})
            if segment_type == "text":
                result.append({"type": "text", "data": {"text": str(data.get("text", ""))}})
            elif segment_type == "reply":
                result.append({"type": "reply", "data": {"id": self._coerce_id(str(data["external_message_id"]))}})
            elif segment_type == "mention":
                identity = await self.platform_store.get_identity_for_account(
                    user_id=int(data["user_id"]),
                    account_id=self.account_id,
                )
                if identity is None:
                    raise ValueError(f"user {data['user_id']} has no identity on this account's platform")
                result.append({"type": "at", "data": {"qq": self._coerce_id(identity.external_user_id)}})
            elif segment_type == "image":
                if data.get("file_id") is not None:
                    if self.file_store is None:
                        raise RuntimeError("OneBot11Adapter requires file_store to send file_id image segments")
                    raw_bytes = await self.file_store.read(int(data["file_id"]))
                    ob_data: dict[str, Any] = {"file": f"base64://{base64.b64encode(raw_bytes).decode('ascii')}"}
                    if data.get("is_sticker"):
                        ob_data["sub_type"] = 1
                        ob_data["summary"] = "[动画表情]"
                    result.append({"type": "image", "data": ob_data})
                elif data.get("base64"):
                    result.append({"type": "image", "data": {"file": f"base64://{data['base64']}"}})
                elif data.get("url"):
                    result.append({"type": "image", "data": {"url": str(data["url"])}})
                else:
                    raise ValueError("canonical image segment requires file_id, base64, or url")
            else:
                raise ValueError(f"unsupported canonical segment type for OneBot: {segment_type}")
        return result

    @staticmethod
    def resolve_avatar_url(
        subject_type: str,
        external_id: str,
        *,
        conversation_kind: str | None = None,
    ) -> str | None:
        """Return the QQ qlogo avatar URL for a user identity or group conversation."""
        ext = str(external_id or "").strip()
        if not ext.isdecimal():
            return None
        if subject_type == "identity":
            return f"https://q1.qlogo.cn/g?b=qq&nk={ext}&s=640"
        if subject_type == "conversation":
            if conversation_kind == ConversationKind.GROUP or conversation_kind == "group":
                return f"https://p.qlogo.cn/gh/{ext}/{ext}/640"
            if conversation_kind == ConversationKind.DIRECT or conversation_kind == "direct":
                return f"https://q1.qlogo.cn/g?b=qq&nk={ext}&s=640"
        return None

    @staticmethod
    def _coerce_id(value: str) -> int | str:
        return int(value) if value.isdecimal() else value
