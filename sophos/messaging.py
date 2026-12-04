"""Unified message delivery service used by agents, commands, and fallbacks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from sophos import observability
from sophos.adapter_router import AdapterRouter
from sophos.message_store import MessageStore
from sophos.platform import (
    AdapterSendRequest,
    Capability,
    CapabilityUnavailableError,
    SendMessageRequest,
    SentMessage,
)
from sophos.platform_store import PlatformStore

if TYPE_CHECKING:
    from sophos.file_store import FileStore


class MessageService:
    def __init__(
        self,
        store: MessageStore,
        platform_store: PlatformStore,
        router: AdapterRouter,
        file_store: FileStore | None = None,
    ):
        self.store = store
        self.platform_store = platform_store
        self.router = router
        self.file_store = file_store

    async def send_message(self, request: SendMessageRequest) -> SentMessage:
        conversation = await self.platform_store.get_conversation(request.conversation_id)
        if conversation is None:
            raise ValueError(f"unknown conversation_id: {request.conversation_id}")
        adapter = self.router.for_account(conversation.account_id, Capability.MESSAGE_SEND)

        segments: list[dict[str, Any]] = []
        outbound_attachments: list[dict[str, Any]] = []
        metadata: dict[str, Any] = dict(request.metadata)

        if request.reply_to_message_id is not None:
            self._require_optional_capability(adapter, Capability.MESSAGE_REPLY)
            locator = await self.store.get_delivery_locator(request.reply_to_message_id)
            if locator is None:
                raise ValueError(f"unknown or undelivered reply_to_message_id: {request.reply_to_message_id}")
            binding_id, reply_conversation_id, external_message_id = locator
            if reply_conversation_id != conversation.conversation_id:
                raise ValueError("reply target belongs to another conversation")
            if binding_id != adapter.binding_id:
                raise ValueError(
                    f"message {request.reply_to_message_id} was delivered through a previous protocol "
                    "endpoint and cannot be quoted; send without reply_to_message_id"
                )
            segments.append({"type": "reply", "data": {"external_message_id": external_message_id}})
        for user_id in request.mention_user_ids:
            self._require_optional_capability(adapter, Capability.MESSAGE_MENTION)
            segments.append({"type": "mention", "data": {"user_id": user_id}})
        if request.text:
            segments.append({"type": "text", "data": {"text": request.text}})

        cached_image_infos: list[dict[str, Any]] = []
        file_uploads: list[tuple[Any, str]] = []
        filenames_map = metadata.get("filenames") if isinstance(metadata.get("filenames"), dict) else {}
        if request.attachment_ids:
            self._require_optional_capability(adapter, Capability.MESSAGE_ATTACHMENT)
            if self.file_store is None:
                raise RuntimeError("MessageService requires file_store to send attachments")
            is_sticker = bool(metadata.get("is_sticker"))
            for raw_file_id in request.attachment_ids:
                file_id = int(raw_file_id)
                stored = await self.file_store.get(file_id)
                if stored is None:
                    raise ValueError(f"unknown file_id: {file_id}")
                seg_index = len(segments)
                if stored.kind == "image":
                    self._require_optional_capability(adapter, Capability.MESSAGE_IMAGE)
                    seg_data: dict[str, Any] = {"file_id": stored.id}
                    if is_sticker:
                        seg_data["is_sticker"] = True
                    segments.append({"type": "image", "data": seg_data})
                    if "images" not in metadata:
                        desc = ""
                        if stored.phash:
                            desc = (
                                await self.store.pool.fetchval(
                                    "SELECT description FROM image_cache WHERE hash = $1",
                                    stored.phash,
                                )
                                or ""
                            )
                        info: dict[str, Any] = {"file_id": stored.id, "status": "completed"}
                        if stored.phash:
                            info["hash"] = stored.phash
                        if desc:
                            info["description"] = desc
                        if metadata.get("sticker_id") is not None:
                            info["sticker_id"] = metadata["sticker_id"]
                        cached_image_infos.append(info)
                    outbound_attachments.append(
                        {
                            "segment_index": seg_index,
                            "kind": stored.kind,
                            "mime_type": stored.mime_type,
                            "file_id": stored.id,
                        }
                    )
                else:
                    self._require_optional_capability(adapter, Capability.FILE_UPLOAD)
                    fname = str(filenames_map.get(str(stored.id)) or filenames_map.get(stored.id) or "").strip()
                    if not fname:
                        db_fname = await self.store.pool.fetchval(
                            "SELECT filename FROM attachments WHERE file_id = $1 AND filename IS NOT NULL LIMIT 1",
                            stored.id,
                        )
                        fname = str(db_fname or f"file_{stored.id}")
                    file_uploads.append((stored, fname))
            if cached_image_infos and "images" not in metadata:
                metadata["images"] = cached_image_infos

        if request.inline_media:
            self._require_optional_capability(adapter, Capability.MESSAGE_IMAGE)
            for media in request.inline_media:
                seg_index = len(segments)
                segments.append(media)
                data = media.get("data") if isinstance(media, dict) else None
                if isinstance(data, dict) and data.get("file_id") is not None:
                    outbound_attachments.append(
                        {
                            "segment_index": seg_index,
                            "kind": str(media.get("type") or "image"),
                            "file_id": int(data["file_id"]),
                        }
                    )

        if not segments and not file_uploads:
            raise ValueError("message content cannot be empty")

        last_sent: SentMessage | None = None
        if segments:
            try:
                delivered = await adapter.send_message(
                    AdapterSendRequest(conversation=conversation, segments=segments)
                )
            except Exception as exc:
                with observability.scope(conversation_id=request.conversation_id):
                    await observability.record_error("send_message", exc)
                raise
            observability.message_sent(conversation.conversation_id)
            internal_id = await self.store.save_outbound_message(
                adapter_binding_id=adapter.binding_id,
                conversation_id=conversation.conversation_id,
                sender_identity_id=adapter.self_identity.identity_id,
                external_message_id=delivered.external_message_id,
                segments=segments,
                reply_to_message_id=request.reply_to_message_id,
                occurred_at=delivered.occurred_at,
                metadata=metadata,
                raw_payload=delivered.raw_payload,
            )
            if outbound_attachments:
                await self.store.save_attachments(internal_id, outbound_attachments)
            last_sent = SentMessage(
                message_id=internal_id,
                conversation_id=conversation.conversation_id,
                external_message_id=delivered.external_message_id,
            )

        for stored, fname in file_uploads:
            upload_fn = getattr(adapter, "upload_file", None)
            if not callable(upload_fn):
                raise CapabilityUnavailableError("adapter does not implement upload_file")
            try:
                delivered = await upload_fn(conversation, file_id=stored.id, filename=fname)
            except Exception as exc:
                with observability.scope(conversation_id=request.conversation_id):
                    await observability.record_error("upload_file", exc)
                raise
            observability.message_sent(conversation.conversation_id)
            file_segs = [
                {
                    "type": "file",
                    "data": {"file_id": stored.id, "name": fname, "size": stored.size_bytes},
                }
            ]
            file_msg_id = await self.store.save_outbound_message(
                adapter_binding_id=adapter.binding_id,
                conversation_id=conversation.conversation_id,
                sender_identity_id=adapter.self_identity.identity_id,
                external_message_id=delivered.external_message_id,
                segments=file_segs,
                occurred_at=delivered.occurred_at,
                metadata={},
                raw_payload=delivered.raw_payload,
            )
            await self.store.save_attachments(
                file_msg_id,
                [
                    {
                        "segment_index": 0,
                        "kind": "file",
                        "mime_type": stored.mime_type,
                        "filename": fname,
                        "file_id": stored.id,
                    }
                ],
            )
            last_sent = SentMessage(
                message_id=file_msg_id,
                conversation_id=conversation.conversation_id,
                external_message_id=delivered.external_message_id,
            )

        assert last_sent is not None
        return last_sent

    @staticmethod
    def _require_optional_capability(adapter: object, capability: Capability) -> None:
        capabilities = getattr(adapter, "capabilities", frozenset())
        if capability not in capabilities:
            binding_id = getattr(adapter, "binding_id", "unknown")
            raise CapabilityUnavailableError(f"adapter binding {binding_id} does not support {capability.value}")

    async def recall_message(self, message_id: int) -> None:
        locator = await self.store.get_delivery_locator(message_id)
        if locator is None:
            raise ValueError(f"unknown or undelivered message_id: {message_id}")
        binding_id, conversation_id, external_message_id = locator
        conversation = await self.platform_store.get_conversation(conversation_id)
        if conversation is None:
            raise ValueError(f"unknown conversation_id: {conversation_id}")
        adapter = self.router.for_binding(binding_id, Capability.MESSAGE_RECALL)
        await adapter.recall_message(conversation, external_message_id)
