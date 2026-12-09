import asyncio
import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

from sophos import prompts, runtime_config
from sophos.trigger_context import bot_name, build_trigger_context, persona_values
from sophos.trigger_engine import (
    TriggerEngine,
    TriggerModifiers,
    TriggerScores,
    _parse_scores,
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
        self.assertEqual(tc.pending_user_ids, (10,))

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
        self.assertEqual(tc.pending_user_ids, (10, 11))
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


class ParseScoresTests(unittest.TestCase):
    def test_valid_json_and_fences(self) -> None:
        s = _parse_scores('{"r":"茶茶晒卡组","d":1,"i":2,"v":1}')
        self.assertEqual(s, TriggerScores(direct=1, interest=2, value=1, reason="茶茶晒卡组"))

        fenced = _parse_scores('```json\n{"r":"喊猫猫改图","d":3,"i":0,"v":2}\n```')
        self.assertEqual(fenced, TriggerScores(direct=3, interest=0, value=2, reason="喊猫猫改图"))

        wrapped = _parse_scores('结果：{"d":0,"i":1,"v":0}')
        self.assertEqual(wrapped, TriggerScores(direct=0, interest=1, value=0, reason=""))

    def test_rejects_invalid_or_out_of_range(self) -> None:
        self.assertIsNone(_parse_scores("relevant_done"))
        self.assertIsNone(_parse_scores('{"d":4,"i":1,"v":1}'))
        self.assertIsNone(_parse_scores('{"d":1,"i":2,"v":3}'))
        self.assertIsNone(_parse_scores('{"d":true,"i":2,"v":1}'))
        self.assertIsNone(_parse_scores('{"d":1,"i":2}'))


class DecideTriggerTests(unittest.TestCase):
    def test_direct_call_bypasses_fatigue_and_respects_responsive_modifier(self) -> None:
        scores = TriggerScores(direct=3, interest=0, value=2)
        d = decide_trigger(scores, fatigue=5.0, streak=4, roll=0.5)
        self.assertTrue(d.should_trigger)
        self.assertAlmostEqual(d.probability, 0.98)

        sleeping = decide_trigger(scores, fatigue=0.0, streak=0, modifiers=TriggerModifiers(proactive=0.0, responsive=0.1), roll=0.5)
        self.assertFalse(sleeping.should_trigger)
        self.assertAlmostEqual(sleeping.probability, 0.098)

    def test_direct2_decays_with_streak_and_wraps_up_on_low_value(self) -> None:
        first = decide_trigger(TriggerScores(direct=2, interest=1, value=1), fatigue=0.0, streak=0, roll=0.5)
        third = decide_trigger(TriggerScores(direct=2, interest=1, value=1), fatigue=2.0, streak=2, roll=0.5)
        wrapup = decide_trigger(TriggerScores(direct=2, interest=2, value=0), fatigue=1.0, streak=1, roll=0.5)
        self.assertGreater(first.probability, 0.65)
        self.assertLess(third.probability, 0.35)
        self.assertLess(wrapup.probability, 0.10)

    def test_proactive_monologue_damps_sharply_and_stays_capped(self) -> None:
        # 01:50 Slay the Spire scenario: first screenshot vs subsequent self-monologues
        opening = decide_trigger(TriggerScores(direct=0, interest=2, value=2), fatigue=0.0, streak=0, roll=0.2)
        monologue = decide_trigger(TriggerScores(direct=1, interest=2, value=1), fatigue=1.0, streak=1, roll=0.2)
        maxed = decide_trigger(TriggerScores(direct=0, interest=3, value=2), fatigue=0.0, streak=0, roll=0.9)
        disliked = decide_trigger(TriggerScores(direct=0, interest=0, value=2), fatigue=0.0, streak=0, roll=0.0)

        self.assertTrue(opening.should_trigger)
        self.assertAlmostEqual(opening.probability, 0.36)
        self.assertFalse(monologue.should_trigger)
        self.assertLess(monologue.probability, 0.06)
        self.assertLessEqual(maxed.probability, 0.60)
        self.assertEqual(disliked.probability, 0.0)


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

    async def test_fatigue_and_streak_update_on_reply(self) -> None:
        engine = TriggerEngine()
        cs = engine._get_state(("conversation", 48))
        engine._record_reply(cs, user_id=10, now=100.0)
        self.assertAlmostEqual(engine._decayed_fatigue(cs, now=100.0), 1.0)
        self.assertEqual(engine._effective_streak(cs, (10,), now=120.0), 1)
        self.assertEqual(engine._effective_streak(cs, (11,), now=120.0), 0)

        engine._record_reply(cs, user_id=10, now=120.0)
        self.assertEqual(engine._effective_streak(cs, (10,), now=130.0), 2)
        self.assertGreater(engine._decayed_fatigue(cs, now=120.0), 1.9)


if __name__ == "__main__":
    unittest.main()
