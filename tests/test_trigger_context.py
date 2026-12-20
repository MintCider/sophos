import asyncio
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from sophos import prompts, runtime_config
from sophos.trigger_context import bot_name, build_trigger_context, persona_values
from sophos.trigger_engine import (
    TriggerEngine,
    TriggerEval,
    TriggerModifiers,
    _format_summary,
    _parse_eval,
    decide_trigger,
)

BOT = 7


def _row(mid: int, uid: int, text: str, *, source: str = "user", **extra: Any) -> dict[str, Any]:
    return {
        "id": mid,
        "message_id": mid,
        "user_id": uid,
        "nickname": "九命还魂喵呜仙" if uid == BOT else f"用户{uid}",
        "card": "",
        "source": source,
        "plain_text": text,
        "enrichment_status": extra.pop("enrichment_status", "completed"),
        "raw_message": extra.pop("raw_message", []),
        "reply_to_message_id": extra.pop("reply_to_message_id", None),
        "extra": extra or None,
    }


class _Embedding:
    async def embed_single(self, text: str) -> list[float]:
        return [1.0]


class _MemoryStore:
    def __init__(self, hits: list[dict[str, Any]]) -> None:
        self.hits = hits

    async def get_profile_self(self) -> str | None:
        return "大家有时叫我猫"

    async def get_profile_context(self, scope_type: str, scope_id: int) -> str | None:
        return None

    async def search_similar(self, vec: list[float], *, limit: int, min_score: float) -> list[dict[str, Any]]:
        return [h for h in self.hits if h["score"] >= min_score][:limit]


class TriggerContextTests(unittest.TestCase):
    def test_splits_history_and_pending_lines(self) -> None:
        rows = [
            _row(1, 10, "陛下腿好长"),
            _row(2, BOT, "[回复 用户10(10): 陛下腿好长]腿好长喵", source="sophos"),
            _row(3, 10, "[回复 九命还魂喵呜仙(7): 腿好长喵]哈哈", reply_to_message_id=2),
        ]
        tc = build_trigger_context(rows, self_user_id=BOT, since_id=0)
        assert tc is not None
        name = bot_name()
        self.assertEqual(tc.history_text, f"用户10: 陛下腿好长\n{name}: 腿好长喵")
        self.assertEqual(tc.pending_text, f"用户10: [回复 {name}: 腿好长喵]哈哈")
        self.assertEqual(
            tc.text,
            f"用户10: 陛下腿好长\n{name}: 腿好长喵\n用户10: [回复 {name}: 腿好长喵]哈哈",
        )
        self.assertEqual(tc.pending_ids, [3])

    def test_pending_image_message_is_visible(self) -> None:
        rows = [_row(1, 10, "", enrichment_status="pending", raw_message=[{"type": "image", "data": {}}])]
        tc = build_trigger_context(rows, self_user_id=BOT, since_id=0)
        assert tc is not None
        self.assertEqual(tc.history_text, "")
        self.assertEqual(tc.pending_text, "用户10: [图片识别中]")

    def test_since_id_collects_all_new_messages(self) -> None:
        rows = [_row(1, 10, "m1"), _row(2, 10, "m2"), _row(3, 10, "m3"), _row(4, 11, "m4")]
        tc = build_trigger_context(rows, self_user_id=BOT, since_id=2)
        assert tc is not None
        self.assertEqual(tc.history_text, "用户10: m1\n用户10: m2")
        self.assertEqual(tc.pending_text, "用户10: m3\n用户11: m4")
        self.assertEqual(tc.pending_ids, [3, 4])
        self.assertEqual(tc.query, "m3\nm4")

    def test_nothing_new(self) -> None:
        rows = [_row(1, 10, "a"), _row(2, BOT, "b", source="sophos")]
        self.assertIsNone(build_trigger_context(rows, self_user_id=BOT, since_id=1))


class PersonaValuesTests(unittest.TestCase):
    def setUp(self) -> None:
        self._saved = dict(prompts._current)

    def tearDown(self) -> None:
        prompts._current.clear()
        prompts._current.update(self._saved)

    def _values(self, hits: list[dict[str, Any]]) -> dict[str, str]:
        return asyncio.run(
            persona_values(_MemoryStore(hits), _Embedding(), conversation_id=1, query="要不要换个模型")  # type: ignore[arg-type]
        )

    def test_profiles_and_memories(self) -> None:
        prompts._current["trigger.persona"] = prompts.PromptVersion(1, "{{profile_self}}\n{{memories}}", "", None)  # type: ignore[arg-type]
        values = self._values([{"content": "主人换了模型", "created_at": None, "score": 0.8}])
        self.assertEqual(values["profile_self"], "大家有时叫我猫")
        self.assertEqual(values["profile_context"], "（暂无）")
        self.assertEqual(values["memories"], "- [?] 主人换了模型")

    def test_memories_below_threshold_or_unused(self) -> None:
        prompts._current["trigger.persona"] = prompts.PromptVersion(1, "{{memories}}", "", None)  # type: ignore[arg-type]
        self.assertEqual(self._values([{"content": "无关", "created_at": None, "score": 0.1}])["memories"], "")
        prompts._current["trigger.persona"] = prompts.PromptVersion(1, "{{profile_self}}", "", None)  # type: ignore[arg-type]
        self.assertEqual(self._values([{"content": "x", "created_at": None, "score": 0.9}])["memories"], "")


class ParseEvalTests(unittest.TestCase):
    def test_valid_json_and_fences(self) -> None:
        e = _parse_eval('{"reason":"茶茶继续晒卡组","decision":"chime"}')
        self.assertEqual(e, TriggerEval(decision="chime", reason="茶茶继续晒卡组"))

        fenced = _parse_eval('```json\n{"reason":"在向我提问什么梗","decision":"DIRECT"}\n```')
        self.assertEqual(fenced, TriggerEval(decision="direct", reason="在向我提问什么梗"))

        wrapped = _parse_eval('判定：{"decision":"ignore"}')
        self.assertEqual(wrapped, TriggerEval(decision="ignore", reason=""))

    def test_rejects_invalid_decision(self) -> None:
        self.assertIsNone(_parse_eval("relevant_done"))
        self.assertIsNone(_parse_eval('{"decision":"maybe"}'))
        self.assertIsNone(_parse_eval('{"decision":1}'))
        self.assertIsNone(_parse_eval('{"reason":"缺少字段"}'))


class DecideTriggerTests(unittest.TestCase):
    def test_direct_bypasses_heat_and_respects_responsive_modifier(self) -> None:
        ev = TriggerEval(decision="direct", reason="直接提问")
        d = decide_trigger(ev, heat=4.0, roll=0.95)
        self.assertTrue(d.should_trigger)
        self.assertAlmostEqual(d.probability, 1.0)
        self.assertIn("直接互动", _format_summary(ev, d))

        sleeping = decide_trigger(ev, heat=0.0, modifiers=TriggerModifiers(proactive=0.0, responsive=0.1), roll=0.5)
        self.assertFalse(sleeping.should_trigger)
        self.assertAlmostEqual(sleeping.probability, 0.1)

    def test_chime_decays_with_heat(self) -> None:
        ev = TriggerEval(decision="chime", reason="群友晒游戏截图")
        idle = decide_trigger(ev, heat=0.0, chime_rate=0.45, decay_factor=0.45, roll=0.3)
        after_one = decide_trigger(ev, heat=1.0, chime_rate=0.45, decay_factor=0.45, roll=0.3)
        after_two = decide_trigger(ev, heat=2.0, chime_rate=0.45, decay_factor=0.45, roll=0.3)

        self.assertTrue(idle.should_trigger)
        self.assertAlmostEqual(idle.probability, 0.45)
        self.assertFalse(after_one.should_trigger)
        self.assertAlmostEqual(after_one.probability, 0.2025)
        self.assertLess(after_two.probability, 0.10)
        self.assertIn("冷却跳过", _format_summary(ev, after_one))

    def test_ignore_is_always_zero(self) -> None:
        d = decide_trigger(TriggerEval(decision="ignore", reason="闲聊"), heat=0.0, roll=0.0)
        self.assertFalse(d.should_trigger)
        self.assertEqual(d.probability, 0.0)


class TriggerEngineDebounceTests(unittest.IsolatedAsyncioTestCase):
    async def test_debounce_coalesces_burst_into_single_eval(self) -> None:
        engine = TriggerEngine()
        eval_mock = AsyncMock(return_value=(False, None))
        engine._evaluate = eval_mock  # type: ignore[method-assign]

        def make_ctx(mid: int) -> Any:
            return SimpleNamespace(
                conversation_id=48,
                user_id=10,
                self_user_id=BOT,
                provider_mgr=SimpleNamespace(get_trigger_provider=lambda: object()),
                state={"message_row_id": mid},
            )

        with patch.dict(
            runtime_config._cache,
            {"trigger_debounce_seconds": 0.04, "trigger_debounce_max_wait": 0.2, "trigger_qps": 100.0},
        ):
            await engine.on_message(make_ctx(1), simple_triggered=False)
            await asyncio.sleep(0.015)
            await engine.on_message(make_ctx(2), simple_triggered=False)
            await asyncio.sleep(0.015)
            await engine.on_message(make_ctx(3), simple_triggered=False)
            await asyncio.sleep(0.08)

        eval_mock.assert_awaited_once()

    async def test_heat_updates_and_decays(self) -> None:
        engine = TriggerEngine()
        cs = engine._get_state(("conversation", 48))
        with patch.dict(runtime_config._cache, {"trigger_cooldown_half_life": 180.0}):
            engine._record_reply(cs, now=100.0)
            self.assertAlmostEqual(engine._decayed_heat(cs, now=100.0), 1.0)
            self.assertAlmostEqual(engine._decayed_heat(cs, now=280.0), 0.5)
            engine._record_reply(cs, now=280.0)
            self.assertAlmostEqual(engine._decayed_heat(cs, now=280.0), 1.5)


if __name__ == "__main__":
    unittest.main()
