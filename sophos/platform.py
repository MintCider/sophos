"""Platform-neutral identities, conversations, messages, and adapter contracts."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable


class ConversationKind(StrEnum):
    DIRECT = "direct"
    GROUP = "group"
    CHANNEL = "channel"
    THREAD = "thread"


class Capability(StrEnum):
    MESSAGE_SEND = "message.send"
    MESSAGE_REPLY = "message.reply"
    MESSAGE_MENTION = "message.mention"
    MESSAGE_IMAGE = "message.image"
    MESSAGE_ATTACHMENT = "message.attachment"
    MESSAGE_RECALL = "message.recall"
    MESSAGE_PIN = "message.pin"
    MEMBER_LIST = "member.list"
    MEMBER_INFO = "member.info"
    MEMBER_KICK = "member.kick"
    MEMBER_MUTE = "member.mute"
    MEMBER_NICKNAME = "member.nickname"
    MEMBER_TITLE = "member.title"
    MEMBER_ROLE = "member.role"
    CONVERSATION_INFO = "conversation.info"
    CONVERSATION_RENAME = "conversation.rename"
    CONVERSATION_MUTE_ALL = "conversation.mute_all"
    CONVERSATION_ANNOUNCE = "conversation.announce"
    CONVERSATION_LEAVE = "conversation.leave"
    AVATAR = "avatar"
    FILE_UPLOAD = "file.upload"


@dataclass(frozen=True, slots=True)
class IdentityRef:
    identity_id: int
    user_id: int
    platform: str
    identity_namespace: str
    external_user_id: str
    display_name: str = ""


@dataclass(frozen=True, slots=True)
class ConversationRef:
    conversation_id: int
    account_id: int
    kind: ConversationKind
    external_conversation_id: str
    parent_conversation_id: int | None = None
    display_name: str = ""


@dataclass(frozen=True, slots=True)
class MessageEvent:
    adapter_binding_id: int
    account_id: int
    conversation: ConversationRef
    sender: IdentityRef
    self_identity: IdentityRef
    external_message_id: str
    segments: list[dict[str, Any]]
    plain_text: str
    occurred_at: datetime
    source: str
    raw_payload: dict[str, Any]
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class EnrichedContent:
    text: str
    rich_previews: tuple[str, ...] = ()  # card / bundle previews in message order


@dataclass(frozen=True, slots=True)
class SendMessageRequest:
    conversation_id: int
    text: str = ""
    reply_to_message_id: int | None = None
    mention_user_ids: tuple[int, ...] = ()
    attachment_ids: tuple[int, ...] = ()
    inline_media: tuple[dict[str, Any], ...] = ()
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class AdapterSendRequest:
    conversation: ConversationRef
    segments: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class AdapterSendResult:
    external_message_id: str
    occurred_at: datetime
    raw_payload: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class SentMessage:
    message_id: int
    conversation_id: int
    external_message_id: str


@runtime_checkable
class MessagingAdapter(Protocol):
    binding_id: int
    account_id: int
    self_identity: IdentityRef
    capabilities: frozenset[Capability]

    async def send_message(self, request: AdapterSendRequest) -> AdapterSendResult: ...

    async def recall_message(self, conversation: ConversationRef, external_message_id: str) -> None: ...


@runtime_checkable
class PlatformAdapter(MessagingAdapter, Protocol):
    """Full inbound/outbound adapter boundary consumed by the core pipeline."""

    async def normalize_event(self, event: dict[str, Any]) -> MessageEvent | None: ...

    async def enrich_message_content(
        self,
        message: MessageEvent,
        *,
        store: Any,
        http_session: Any,
        vision_provider: Any,
        on_first_token: Callable[[], Awaitable[None]] | None = None,
    ) -> EnrichedContent: ...


class MemberRole(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"


@dataclass(frozen=True, slots=True)
class MemberInfo:
    user_id: int
    display_name: str
    role: MemberRole = MemberRole.MEMBER
    nickname: str = ""
    title: str = ""
    joined_at: datetime | None = None
    last_active_at: datetime | None = None
    muted_until: datetime | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ConversationInfo:
    conversation_id: int
    display_name: str
    member_count: int | None = None
    max_member_count: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class ConversationAdmin(Protocol):
    """Optional conversation/member management surface.

    Each method corresponds to one Capability; adapters implement only what they declare.
    All IDs are Sophos internal IDs. Durations of 0 mean "lift".
    """

    async def get_conversation_info(self, conversation: ConversationRef) -> ConversationInfo: ...

    async def list_conversation_members(self, conversation: ConversationRef) -> list[MemberInfo]: ...

    async def get_member_info(self, conversation: ConversationRef, user_id: int) -> MemberInfo: ...

    async def kick_member(
        self, conversation: ConversationRef, user_id: int, *, block: bool = False, reason: str | None = None
    ) -> None: ...

    async def mute_member(
        self, conversation: ConversationRef, user_id: int, *, duration_seconds: int, reason: str | None = None
    ) -> None: ...

    async def set_member_nickname(self, conversation: ConversationRef, user_id: int, nickname: str) -> None: ...

    async def set_member_title(self, conversation: ConversationRef, user_id: int, title: str) -> None: ...

    async def set_member_role(self, conversation: ConversationRef, user_id: int, role: MemberRole) -> None: ...

    async def rename_conversation(self, conversation: ConversationRef, name: str) -> None: ...

    async def set_conversation_mute_all(self, conversation: ConversationRef, enabled: bool) -> None: ...

    async def post_announcement(self, conversation: ConversationRef, text: str) -> None: ...

    async def set_message_pinned(
        self, conversation: ConversationRef, external_message_id: str, pinned: bool
    ) -> None: ...

    async def leave_conversation(self, conversation: ConversationRef) -> None: ...


class AdapterUnavailableError(RuntimeError):
    """No live adapter can serve the requested account/capability."""


class CapabilityUnavailableError(RuntimeError):
    """The active adapter does not expose a requested capability."""


# TODO(milky): implement a Milky PlatformAdapter after the Milky protocol integration is scheduled.
