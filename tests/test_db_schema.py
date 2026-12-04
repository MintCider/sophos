import re
import unittest

from sophos.db import (
    _CREATE_ATTACHMENTS_TABLE,
    _CREATE_CONVERSATIONS_TABLE,
    _CREATE_CUSTOM_TOOLS_TABLE,
    _CREATE_FILES_TABLE,
    _CREATE_IDENTITY_AUTH_AUDIT_TABLE,
    _CREATE_IMAGE_ASSETS_TABLE,
    _CREATE_IMAGE_GENERATIONS_TABLE,
    _CREATE_INDEXES,
    _CREATE_LLM_PROVIDERS_TABLE,
    _CREATE_MESSAGES_TABLE,
    _CREATE_USER_IDENTITIES_TABLE,
    SCHEMA_VERSION,
)


def _declared_columns(create_table_sql: str) -> set[str]:
    """提取简单 CREATE TABLE DDL 中声明的列名。"""
    columns: set[str] = set()
    for raw_line in create_table_sql.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("--", "CREATE ", ");", "CHECK ")):
            continue
        match = re.match(r"([a-z_][a-z0-9_]*)\s+", line)
        if match:
            columns.add(match.group(1))
    return columns


class DatabaseSchemaTests(unittest.TestCase):
    def test_messages_schema_contains_runtime_managed_columns(self) -> None:
        columns = _declared_columns(_CREATE_MESSAGES_TABLE)
        self.assertTrue(
            {
                "adapter_binding_id",
                "conversation_id",
                "sender_identity_id",
                "external_message_id",
                "reply_to_message_id",
                "content",
                "raw_payload",
                "plain_text",
                "enrichment_status",
                "enrichment_error",
                "occurred_at",
                "last_accessed_at",
                "metadata",
            }.issubset(columns)
        )

    def test_schema_has_platform_neutral_identity_and_conversation_keys(self) -> None:
        self.assertEqual(SCHEMA_VERSION, 11)
        self.assertIn("platform, identity_namespace, external_user_id", _CREATE_USER_IDENTITIES_TABLE)
        self.assertIn("parent_conversation_id", _CREATE_CONVERSATIONS_TABLE)
        self.assertIn("'direct', 'group', 'channel', 'thread'", _CREATE_CONVERSATIONS_TABLE)
        self.assertIn("verification_method", _CREATE_IDENTITY_AUTH_AUDIT_TABLE)
        self.assertIn("conversation_kinds", _CREATE_CUSTOM_TOOLS_TABLE)
        self.assertNotIn("scope           TEXT", _CREATE_CUSTOM_TOOLS_TABLE)

    def test_files_attachments_and_image_generations_schema(self) -> None:
        file_cols = _declared_columns(_CREATE_FILES_TABLE)
        self.assertTrue(
            {
                "sha256",
                "md5",
                "size_bytes",
                "kind",
                "mime_type",
                "width",
                "height",
                "frame_count",
                "has_alpha",
                "phash",
                "stored",
            }.issubset(file_cols)
        )
        att_cols = _declared_columns(_CREATE_ATTACHMENTS_TABLE)
        self.assertTrue({"message_id", "segment_index", "filename", "file_id", "source_url"}.issubset(att_cols))
        self.assertNotIn("storage_ref", att_cols)
        gen_cols = _declared_columns(_CREATE_IMAGE_GENERATIONS_TABLE)
        self.assertTrue(
            {
                "task_id",
                "conversation_id",
                "message_id",
                "file_id",
                "status",
                "prompt",
                "params",
                "reference_file_ids",
                "mask_file_id",
            }.issubset(gen_cols)
        )
        asset_cols = _declared_columns(_CREATE_IMAGE_ASSETS_TABLE)
        self.assertTrue(
            {"slug", "kind", "title", "description", "file_id", "scope_type", "scope_id"}.issubset(asset_cols)
        )
        indexes = "\n".join(_CREATE_INDEXES)
        self.assertIn("idx_files_md5", indexes)
        self.assertIn("idx_files_stored_lru", indexes)
        self.assertIn("idx_attachments_file", indexes)
        self.assertIn("idx_image_generations_conversation_time", indexes)
        self.assertIn("idx_image_assets_scope", indexes)

    def test_message_query_and_cleanup_indexes_are_declared(self) -> None:
        indexes = "\n".join(_CREATE_INDEXES)
        self.assertIn("uidx_messages_external_locator", indexes)
        self.assertIn("adapter_binding_id, conversation_id, external_message_id", indexes)
        self.assertIn("idx_messages_conversation_id", indexes)
        self.assertIn("conversation_id, id DESC", indexes)
        self.assertIn("idx_messages_conversation_time", indexes)
        self.assertIn("idx_messages_pending", indexes)
        self.assertIn("WHERE enrichment_status IN ('pending', 'streaming')", indexes)
        self.assertIn("idx_messages_lru", indexes)
        self.assertIn("COALESCE(last_accessed_at, occurred_at), id", indexes)
        self.assertIn("idx_memories_lru", indexes)
        self.assertIn("COALESCE(last_hit, created_at), id", indexes)

    def test_provider_schema_declares_request_policy_without_runtime_migration(self) -> None:
        columns = _declared_columns(_CREATE_LLM_PROVIDERS_TABLE)
        self.assertIn("request_policy", columns)


if __name__ == "__main__":
    unittest.main()
