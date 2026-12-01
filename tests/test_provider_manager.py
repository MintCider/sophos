import json
import unittest
from unittest.mock import AsyncMock, patch

from sophos.llm.openai_compat import OpenAICompatProvider
from sophos.llm.provider import normalize_provider_policy
from sophos.llm.provider_manager import (
    ProviderManager,
    _normalize_base_urls,
    resolve_base_url,
)

DEEPSEEK_POLICY = {
    "openai": {
        "allowed_body_parameters": [
            "model",
            "messages",
            "max_tokens",
            "tools",
            "stream",
            "thinking",
        ],
        "accumulated_message_fields": ["reasoning_content"],
        "requires_assistant_content_for_tool_calls": True,
        "strict_optional_mode": "required",
    }
}


class ProviderPolicyValidationTests(unittest.TestCase):
    def test_normalization_validates_known_fields_and_preserves_future_sections(self) -> None:
        policy = {
            **DEEPSEEK_POLICY,
            "future_api": {"arbitrary": True},
        }

        normalized = normalize_provider_policy(policy)

        self.assertEqual(normalized["openai"]["strict_optional_mode"], "required")
        self.assertEqual(normalized["future_api"], {"arbitrary": True})

    def test_allowed_parameters_must_keep_protocol_required_fields(self) -> None:
        with self.assertRaisesRegex(ValueError, "messages"):
            normalize_provider_policy(
                {"openai": {"allowed_body_parameters": ["model", "tools"]}}
            )


class CollectorProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_collector_switch_uses_an_independent_slot_and_request_policy(self) -> None:
        pool = AsyncMock()
        pool.fetchrow.return_value = {
            "id": 7,
            "alias": "DeepSeekBeta",
            "base_urls": {"openai": "https://api.deepseek.com/beta"},
            "api_key": "test-key",
            "stream": True,
            "request_policy": DEEPSEEK_POLICY,
        }
        pool.fetchval.return_value = 45
        manager = ProviderManager(pool)

        result = await manager.switch_collector(
            "DeepSeekBeta",
            "deepseek-v4-flash",
            api_type="openai",
        )

        self.assertEqual(result, "已切换 collector 到 DeepSeekBeta / deepseek-v4-flash")
        collector = manager.get_collector_provider()
        self.assertIsInstance(collector, OpenAICompatProvider)
        self.assertEqual(collector._request_timeout, 45)
        self.assertNotIn("tool_choice", collector._request_policy.allowed_body_parameters or ())
        self.assertEqual(manager.current_info()["collector_alias"], "DeepSeekBeta")
        with self.assertRaisesRegex(RuntimeError, "No LLM provider"):
            manager.get_provider()
        upsert_sql = pool.execute.await_args.args[0]
        self.assertIn("VALUES ('collector'", upsert_sql)

    async def test_add_provider_persists_normalized_request_policy(self) -> None:
        pool = AsyncMock()
        manager = ProviderManager(pool)

        await manager.add_provider(
            "DeepSeekBeta",
            {"openai": "https://api.deepseek.com/beta"},
            "test-key",
            request_policy=DEEPSEEK_POLICY,
        )

        persisted = json.loads(pool.execute.await_args.args[5])
        self.assertEqual(persisted, DEEPSEEK_POLICY)


class BaseUrlNormalizationTests(unittest.TestCase):
    def test_explicit_gemini_url_is_preserved_for_standard_and_vertex_endpoints(self) -> None:
        urls = _normalize_base_urls(
            {
                "openai": "https://gateway.example/v1/",
                "gemini": "https://generativelanguage.googleapis.com/v1beta/",
                "anthropic": "https://api.anthropic.com/v1/",
            }
        )
        self.assertEqual(urls["openai"], "https://gateway.example/v1")
        self.assertEqual(urls["gemini"], "https://generativelanguage.googleapis.com/v1beta")
        self.assertEqual(urls["anthropic"], "https://api.anthropic.com")

        vertex = _normalize_base_urls(
            {"gemini": "https://aiplatform.googleapis.com/v1/publishers/google/"}
        )
        self.assertEqual(
            vertex["gemini"],
            "https://aiplatform.googleapis.com/v1/publishers/google",
        )
        self.assertEqual(
            resolve_base_url(vertex, "gemini"),
            "https://aiplatform.googleapis.com/v1/publishers/google",
        )

    def test_resolve_base_url_derives_fallback_endpoints_from_openai(self) -> None:
        openai_only = {"openai": "https://generativelanguage.googleapis.com/v1beta/openai"}
        self.assertEqual(
            resolve_base_url(openai_only, "gemini"),
            "https://generativelanguage.googleapis.com/v1beta",
        )
        self.assertEqual(
            resolve_base_url({"openai": "https://proxy.example/v1"}, "gemini"),
            "https://proxy.example/v1beta",
        )
        self.assertEqual(
            resolve_base_url({"openai": "https://proxy.example/v1"}, "anthropic"),
            "https://proxy.example",
        )


class FetchModelsParallelTests(unittest.IsolatedAsyncioTestCase):
    class _FakeResp:
        def __init__(self, status: int, data: object = None, body: str = "") -> None:
            self.status = status
            self._data = data
            self._body = body

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        async def json(self, content_type=None):
            return self._data

        async def text(self) -> str:
            return self._body

    class _FakeSession:
        def __init__(self, routes: dict[str, "FetchModelsParallelTests._FakeResp"]) -> None:
            self.routes = routes
            self.calls: list[tuple[str, dict[str, str]]] = []

        async def __aenter__(self):
            return self

        async def __aexit__(self, exc_type, exc, tb):
            return False

        def get(self, url: str, *, headers: dict[str, str], timeout=None):
            self.calls.append((url, headers))
            return self.routes[url]

    async def test_fetches_all_three_formats_concurrently_and_deduplicates(self) -> None:
        pool = AsyncMock()
        pool.fetchrow.return_value = {
            "base_urls": {
                "openai": "https://gw.example/v1",
                "anthropic": "https://gw.example/claude",
                "gemini": "https://gw.example/gemini/v1beta",
            },
            "api_key": "secret",
        }
        session = self._FakeSession(
            {
                "https://gw.example/v1/models": self._FakeResp(
                    200, {"data": [{"id": "gpt-5"}, {"id": "shared-model"}]}
                ),
                "https://gw.example/claude/v1/models?limit=1000": self._FakeResp(
                    200, {"data": [{"id": "claude-sonnet-5-5"}, {"id": "shared-model"}]}
                ),
                "https://gw.example/gemini/v1beta/models?pageSize=1000": self._FakeResp(
                    200,
                    {"models": [{"name": "models/gemini-4-carbon"}, {"name": "models/shared-model"}]},
                ),
            }
        )
        manager = ProviderManager(pool)
        with patch("sophos.llm.provider_manager.aiohttp.ClientSession", return_value=session):
            models = await manager.fetch_models("gw")

        self.assertEqual(
            models,
            ["claude-sonnet-5-5", "gemini-4-carbon", "gpt-5", "shared-model"],
        )
        headers_by_url = dict(session.calls)
        self.assertEqual(headers_by_url["https://gw.example/v1/models"]["Authorization"], "Bearer secret")
        self.assertEqual(
            headers_by_url["https://gw.example/claude/v1/models?limit=1000"]["x-api-key"], "secret"
        )
        self.assertIn(
            "anthropic-version",
            headers_by_url["https://gw.example/claude/v1/models?limit=1000"],
        )
        self.assertEqual(
            headers_by_url["https://gw.example/gemini/v1beta/models?pageSize=1000"]["x-goog-api-key"],
            "secret",
        )
        persisted = json.loads(pool.execute.await_args.args[1])
        self.assertEqual(persisted, models)

    async def test_partial_failure_still_persists_successful_endpoints(self) -> None:
        pool = AsyncMock()
        pool.fetchrow.return_value = {
            "base_urls": {
                "openai": "https://api.deepseek.com",
                "anthropic": "https://api.deepseek.com/anthropic",
            },
            "api_key": "k",
        }
        session = self._FakeSession(
            {
                "https://api.deepseek.com/models": self._FakeResp(
                    200, {"data": [{"id": "deepseek-chat"}]}
                ),
                "https://api.deepseek.com/anthropic/v1/models?limit=1000": self._FakeResp(
                    404, body="Not Found"
                ),
            }
        )
        manager = ProviderManager(pool)
        with patch("sophos.llm.provider_manager.aiohttp.ClientSession", return_value=session):
            models = await manager.fetch_models("Deepseek")

        self.assertEqual(models, ["deepseek-chat"])
        pool.execute.assert_awaited_once()

    async def test_all_failed_returns_combined_error_without_overwriting_db(self) -> None:
        pool = AsyncMock()
        pool.fetchrow.return_value = {
            "base_urls": {
                "openai": "https://gw.example/v1",
                "gemini": "https://gw.example/gemini/v1beta",
            },
            "api_key": "bad",
        }
        session = self._FakeSession(
            {
                "https://gw.example/v1/models": self._FakeResp(401, body="unauthorized"),
                "https://gw.example/gemini/v1beta/models?pageSize=1000": self._FakeResp(403, body="forbidden"),
            }
        )
        manager = ProviderManager(pool)
        with patch("sophos.llm.provider_manager.aiohttp.ClientSession", return_value=session):
            result = await manager.fetch_models("gw")

        self.assertIsInstance(result, str)
        self.assertIn("openai: (401)", result)
        self.assertIn("gemini: (403)", result)
        pool.execute.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
