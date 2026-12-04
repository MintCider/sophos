"""Persistence helpers for platform-neutral accounts, identities, and conversations."""

from __future__ import annotations

import json
from typing import Any

import asyncpg

from sophos.platform import ConversationKind, ConversationRef, IdentityRef


def _merge_identity_metadata(
    existing: dict[str, Any],
    incoming: dict[str, Any] | None,
) -> tuple[dict[str, Any], bool]:
    """Merge incoming identity metadata (including nested ``cards`` map) and report if anything changed."""
    if not incoming:
        return existing, False
    merged = dict(existing)
    changed = False
    for key, value in incoming.items():
        if key == "cards" and isinstance(value, dict):
            prev_cards = merged.get("cards")
            next_cards = dict(prev_cards) if isinstance(prev_cards, dict) else {}
            cards_changed = False
            for ck, cv in value.items():
                if next_cards.get(ck) != cv:
                    next_cards[ck] = cv
                    cards_changed = True
            if cards_changed:
                merged["cards"] = next_cards
                changed = True
        elif merged.get(key) != value:
            merged[key] = value
            changed = True
    return merged, changed


class PlatformStore:
    def __init__(self, pool: asyncpg.Pool):
        self._pool = pool

    async def resolve_identity(
        self,
        *,
        platform: str,
        identity_namespace: str,
        external_user_id: str,
        display_name: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> IdentityRef:
        """Resolve an observed platform identity, creating an independent user if needed."""
        external_user_id = str(external_user_id)
        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                """
                SELECT i.id AS identity_id, i.user_id, i.platform, i.identity_namespace,
                       i.external_user_id, i.display_name AS identity_display_name,
                       u.display_name AS user_display_name, i.metadata AS identity_metadata
                FROM user_identities i
                JOIN users u ON u.id = i.user_id
                WHERE i.platform = $1 AND i.identity_namespace = $2 AND i.external_user_id = $3
                """,
                platform,
                identity_namespace,
                external_user_id,
            )
            if row:
                raw_meta = row["identity_metadata"]
                existing_meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
                merged_meta, meta_changed = _merge_identity_metadata(existing_meta, metadata)
                next_name = display_name or row["identity_display_name"] or row["user_display_name"] or ""
                identity_name_changed = bool(display_name and display_name != row["identity_display_name"])
                user_name_changed = bool(display_name and display_name != row["user_display_name"])

                if identity_name_changed or meta_changed:
                    await conn.execute(
                        """
                        UPDATE user_identities
                        SET display_name = $2, metadata = $3::jsonb, updated_at = now()
                        WHERE id = $1
                        """,
                        row["identity_id"],
                        next_name,
                        json.dumps(merged_meta, ensure_ascii=False),
                    )
                if user_name_changed:
                    await conn.execute(
                        "UPDATE users SET display_name = $2, updated_at = now() WHERE id = $1",
                        row["user_id"],
                        next_name,
                    )
                return IdentityRef(
                    identity_id=row["identity_id"],
                    user_id=row["user_id"],
                    platform=row["platform"],
                    identity_namespace=row["identity_namespace"],
                    external_user_id=row["external_user_id"],
                    display_name=next_name,
                )

            # Serialize first observation of the same external identity without a global lock.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"identity:{platform}:{identity_namespace}:{external_user_id}",
            )
            row = await conn.fetchrow(
                """
                SELECT i.id AS identity_id, i.user_id, i.platform, i.identity_namespace,
                       i.external_user_id, COALESCE(NULLIF(i.display_name, ''), u.display_name) AS display_name
                FROM user_identities i
                JOIN users u ON u.id = i.user_id
                WHERE i.platform = $1 AND i.identity_namespace = $2 AND i.external_user_id = $3
                """,
                platform,
                identity_namespace,
                external_user_id,
            )
            if row:
                return IdentityRef(**dict(row))

            user_id = await conn.fetchval(
                "INSERT INTO users (display_name) VALUES ($1) RETURNING id",
                display_name,
            )
            identity_id = await conn.fetchval(
                """
                INSERT INTO user_identities
                    (user_id, platform, identity_namespace, external_user_id, display_name, metadata)
                VALUES ($1, $2, $3, $4, $5, $6::jsonb)
                RETURNING id
                """,
                user_id,
                platform,
                identity_namespace,
                external_user_id,
                display_name,
                json.dumps(metadata or {}, ensure_ascii=False),
            )
            return IdentityRef(
                identity_id=identity_id,
                user_id=user_id,
                platform=platform,
                identity_namespace=identity_namespace,
                external_user_id=external_user_id,
                display_name=display_name,
            )

    async def sync_existing_identities(
        self,
        *,
        platform: str,
        identity_namespace: str,
        profiles: list[dict[str, Any]],
    ) -> int:
        """Update display_name/nickname/card for already-known identities without creating new users."""
        if not profiles:
            return 0
        by_ext = {str(p["external_user_id"]): p for p in profiles if p.get("external_user_id")}
        if not by_ext:
            return 0
        updated = 0
        async with self._pool.acquire() as conn, conn.transaction():
            rows = await conn.fetch(
                """
                SELECT i.id AS identity_id, i.user_id, i.external_user_id,
                       i.display_name AS identity_display_name,
                       u.display_name AS user_display_name,
                       i.metadata AS identity_metadata
                FROM user_identities i
                JOIN users u ON u.id = i.user_id
                WHERE i.platform = $1
                  AND i.identity_namespace = $2
                  AND i.external_user_id = ANY($3::text[])
                """,
                platform,
                identity_namespace,
                list(by_ext.keys()),
            )
            for row in rows:
                profile = by_ext[str(row["external_user_id"])]
                display_name = str(profile.get("display_name") or "").strip()
                incoming_meta = profile.get("metadata") if isinstance(profile.get("metadata"), dict) else None
                raw_meta = row["identity_metadata"]
                existing_meta = json.loads(raw_meta) if isinstance(raw_meta, str) else dict(raw_meta or {})
                merged_meta, meta_changed = _merge_identity_metadata(existing_meta, incoming_meta)
                next_name = display_name or row["identity_display_name"] or row["user_display_name"] or ""
                identity_changed = bool(display_name and display_name != row["identity_display_name"])
                user_changed = bool(display_name and display_name != row["user_display_name"])
                if identity_changed or meta_changed:
                    await conn.execute(
                        """
                        UPDATE user_identities
                        SET display_name = $2, metadata = $3::jsonb, updated_at = now()
                        WHERE id = $1
                        """,
                        row["identity_id"],
                        next_name,
                        json.dumps(merged_meta, ensure_ascii=False),
                    )
                    updated += 1
                if user_changed:
                    await conn.execute(
                        "UPDATE users SET display_name = $2, updated_at = now() WHERE id = $1",
                        row["user_id"],
                        next_name,
                    )
        return updated

    async def ensure_account_binding(
        self,
        *,
        platform: str,
        identity_namespace: str,
        external_account_id: str,
        adapter_kind: str,
        binding_name: str,
        display_name: str = "",
    ) -> tuple[int, int]:
        async with self._pool.acquire() as conn, conn.transaction():
            account_id = await conn.fetchval(
                """
                INSERT INTO platform_accounts
                    (platform, identity_namespace, external_account_id, display_name)
                VALUES ($1, $2, $3, $4)
                ON CONFLICT (platform, identity_namespace, external_account_id)
                DO UPDATE SET display_name = CASE
                    WHEN EXCLUDED.display_name = '' THEN platform_accounts.display_name
                    ELSE EXCLUDED.display_name
                END, updated_at = now()
                RETURNING id
                """,
                platform,
                identity_namespace,
                str(external_account_id),
                display_name,
            )
            binding_id = await conn.fetchval(
                """
                INSERT INTO adapter_bindings (account_id, adapter_kind, name)
                VALUES ($1, $2, $3)
                ON CONFLICT (account_id, adapter_kind, name)
                DO UPDATE SET enabled = TRUE, updated_at = now()
                RETURNING id
                """,
                account_id,
                adapter_kind,
                binding_name,
            )
            return account_id, binding_id

    async def resolve_conversation(
        self,
        *,
        account_id: int,
        kind: ConversationKind,
        external_conversation_id: str,
        parent_conversation_id: int | None = None,
        display_name: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> ConversationRef:
        row = await self._pool.fetchrow(
            """
            INSERT INTO conversations
                (account_id, kind, external_conversation_id, parent_conversation_id, display_name, metadata)
            VALUES ($1, $2, $3, $4, $5, $6::jsonb)
            ON CONFLICT (account_id, kind, parent_conversation_id, external_conversation_id)
            DO UPDATE SET display_name = CASE
                              WHEN EXCLUDED.display_name = '' THEN conversations.display_name
                              ELSE EXCLUDED.display_name
                          END,
                          metadata = conversations.metadata || EXCLUDED.metadata,
                          updated_at = now()
            RETURNING id AS conversation_id, account_id, kind, external_conversation_id,
                      parent_conversation_id, display_name
            """,
            account_id,
            kind.value,
            str(external_conversation_id),
            parent_conversation_id,
            display_name,
            json.dumps(metadata or {}, ensure_ascii=False),
        )
        return self._conversation_ref(row)

    async def get_conversation(self, conversation_id: int) -> ConversationRef | None:
        row = await self._pool.fetchrow(
            """
            SELECT id AS conversation_id, account_id, kind, external_conversation_id,
                   parent_conversation_id, display_name
            FROM conversations WHERE id = $1
            """,
            conversation_id,
        )
        return self._conversation_ref(row) if row else None

    async def get_identity_for_account(self, *, user_id: int, account_id: int) -> IdentityRef | None:
        row = await self._pool.fetchrow(
            """
            SELECT i.id AS identity_id, i.user_id, i.platform, i.identity_namespace,
                   i.external_user_id, COALESCE(NULLIF(i.display_name, ''), u.display_name) AS display_name
            FROM user_identities i
            JOIN users u ON u.id = i.user_id
            JOIN platform_accounts a
              ON a.id = $2 AND a.platform = i.platform
             AND a.identity_namespace = i.identity_namespace
            WHERE i.user_id = $1
            ORDER BY i.id
            LIMIT 1
            """,
            user_id,
            account_id,
        )
        return IdentityRef(**dict(row)) if row else None

    @staticmethod
    def _conversation_ref(row: asyncpg.Record) -> ConversationRef:
        values = dict(row)
        values["kind"] = ConversationKind(values["kind"])
        return ConversationRef(**values)
