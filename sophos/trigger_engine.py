"""触发器引擎。

四个职责：
  1. 延迟积累 — 简易触发（私聊 / @bot / 关键词）后等待 trigger_delay 秒再响应
  2. 前置防抖汇总 — 群聊普通消息在静默窗口内合并批次，再交由轻量 LLM 评估
  3. 多维评分 + 有状态双通道决策 — LLM 只输出 (d, i, v) 维度分，代码结合疲劳度与连击阻尼采样
  4. Per-context 频率限制 — Token bucket 硬保护
"""

from __future__ import annotations

import asyncio
import enum
import inspect
import json
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from sophos import observability, prompts, runtime_config, trigger_context
from sophos.agent.runs import get_run_tracker
from sophos.enrichment import get_enrichment_registry
from sophos.llm.provider import CachePlan, ProviderRequestOptions

if TYPE_CHECKING:
    from sophos.pipeline import PipelineContext

logger = logging.getLogger(__name__)

# ── 类型 ──────────────────────────────────────────────────────

ContextKey = tuple[str, int]  # ("conversation", internal conversation_id)

_STREAK_TTL_SECONDS = 180.0

# 主动冒泡基础概率表：行 = interest (0..3)，列 = value (0..2)。
# 硬封顶 <= 0.60，防止纯兴趣话题退化为每句必回。
_PROACTIVE_TABLE: tuple[tuple[float, float, float], ...] = (
    (0.00, 0.00, 0.00),
    (0.00, 0.02, 0.14),
    (0.00, 0.07, 0.36),
    (0.00, 0.14, 0.55),
)

# direct == 2（延续与 bot 的对话）的基础概率：索引 = value (0..2)。
_DIRECT2_BASE: tuple[float, float, float] = (0.10, 0.70, 0.95)


def _context_key(ctx: PipelineContext) -> ContextKey:
    return ("conversation", ctx.conversation_id)


# ── 评分与决策模型 ────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class TriggerScores:
    direct: int  # 0..3
    interest: int  # 0..3
    value: int  # 0..2
    reason: str = ""


@dataclass(frozen=True, slots=True)
class TriggerModifiers:
    """外部状态调制因子（预留给日程、心情等系统）。"""

    proactive: float = 1.0
    responsive: float = 1.0


@dataclass(frozen=True, slots=True)
class TriggerDecision:
    should_trigger: bool
    probability: float
    roll: float
    p_direct: float
    p_proactive: float
    fatigue: float
    streak: int


ModifierProvider = Callable[[int], TriggerModifiers | Awaitable[TriggerModifiers]]


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, value))


def decide_trigger(
    scores: TriggerScores,
    *,
    fatigue: float,
    streak: int,
    proactive_scale: float = 1.0,
    modifiers: TriggerModifiers | None = None,
    roll: float | None = None,
) -> TriggerDecision:
    """根据三维评分与对话状态计算双通道触发概率并采样。"""
    mod = modifiers or TriggerModifiers()
    eff_fatigue = max(0.0, fatigue)
    eff_streak = max(0, streak)

    if scores.direct == 3:
        p_direct = _clamp01(0.98 * mod.responsive)
    elif scores.direct == 2:
        p_direct = _clamp01(_DIRECT2_BASE[scores.value] * (0.65**eff_streak) * mod.responsive)
    else:
        p_direct = 0.0

    if scores.interest == 0 or scores.value == 0:
        p_proactive = 0.0
    else:
        base = _PROACTIVE_TABLE[scores.interest][scores.value]
        if scores.direct == 1:
            base += 0.04
        damp = math.exp(-eff_fatigue)
        p_proactive = _clamp01(base * damp * max(0.0, proactive_scale) * mod.proactive)

    probability = _clamp01(1.0 - (1.0 - p_direct) * (1.0 - p_proactive))
    actual_roll = random.random() if roll is None else roll
    return TriggerDecision(
        should_trigger=actual_roll < probability,
        probability=probability,
        roll=actual_roll,
        p_direct=p_direct,
        p_proactive=p_proactive,
        fatigue=eff_fatigue,
        streak=eff_streak,
    )


def _parse_int_in_range(raw: Any, lo: int, hi: int) -> int | None:
    if isinstance(raw, bool) or not isinstance(raw, int):
        return None
    return raw if lo <= raw <= hi else None


def _parse_scores(content: str) -> TriggerScores | None:
    """解析模型输出的一行 JSON：{"r":"...","d":0-3,"i":0-3,"v":0-2}。"""
    text = content.strip()
    if text.startswith("```"):
        lines = [line for line in text.splitlines() if not line.strip().startswith("```")]
        text = "\n".join(lines).strip()

    obj: Any = None
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            try:
                obj = json.loads(text[start : end + 1])
            except json.JSONDecodeError:
                return None

    if not isinstance(obj, dict):
        return None
    direct = _parse_int_in_range(obj.get("d"), 0, 3)
    interest = _parse_int_in_range(obj.get("i"), 0, 3)
    value = _parse_int_in_range(obj.get("v"), 0, 2)
    if direct is None or interest is None or value is None:
        return None
    raw_reason = obj.get("r")
    reason = " ".join(str(raw_reason).split())[:80] if isinstance(raw_reason, str) else ""
    return TriggerScores(direct=direct, interest=interest, value=value, reason=reason)


# ── Token Bucket ──────────────────────────────────────────────


@dataclass
class TokenBucket:
    """Per-context 频率限制桶。"""

    tokens: float
    max_tokens: float
    refill_interval: float  # 秒/token
    last_refill: float

    def try_consume(self) -> bool:
        """补充 token 并尝试消耗 1。"""
        now = time.monotonic()
        elapsed = now - self.last_refill
        self.tokens = min(self.max_tokens, self.tokens + elapsed / self.refill_interval)
        self.last_refill = now
        if self.tokens >= 1.0:
            self.tokens -= 1.0
            return True
        return False


# ── 状态机 ────────────────────────────────────────────────────


class TriggerState(enum.Enum):
    IDLE = "idle"
    DEBOUNCING = "debouncing"
    EVALUATING = "evaluating"
    RESPONDING = "responding"


@dataclass
class ContextState:
    """Per-context 触发器状态。"""

    state: TriggerState = TriggerState.IDLE
    last_eval_id: int = 0
    debounce_task: asyncio.Task[None] | None = None
    debounce_started: float = 0.0
    pending_ctx: PipelineContext | None = None
    pending_delay: asyncio.Task[None] | None = None
    fatigue: float = 0.0
    fatigue_updated_at: float = 0.0
    streak: int = 0
    last_reply_time: float = 0.0
    last_interacted_user_id: int | None = None


# ── 引擎 ──────────────────────────────────────────────────────


class TriggerEngine:
    """管理延迟积累、防抖汇总、多维 LLM 触发器与频率限制。"""

    def __init__(self) -> None:
        self._states: dict[ContextKey, ContextState] = {}
        self._buckets: dict[ContextKey, TokenBucket] = {}
        self._locks: dict[ContextKey, asyncio.Lock] = {}
        self._global_qps_last: float = 0.0
        self._modifier_provider: ModifierProvider | None = None

    def set_modifier_provider(self, provider: ModifierProvider | None) -> None:
        """注册外部状态调制回调（日程、心情等）。"""
        self._modifier_provider = provider

    def _get_state(self, key: ContextKey) -> ContextState:
        if key not in self._states:
            self._states[key] = ContextState()
        return self._states[key]

    def _get_lock(self, key: ContextKey) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    def get_conversation_lock(self, conversation_id: int) -> asyncio.Lock:
        """Return the shared per-conversation response lock (used by TriggerEngine & WakeupService)."""
        return self._get_lock(("conversation", conversation_id))

    def try_consume_conversation_bucket(self, conversation_id: int) -> bool:
        """Attempt to consume 1 rate-limit token for a conversation."""
        return self._get_bucket(("conversation", conversation_id)).try_consume()

    def _get_bucket(self, key: ContextKey) -> TokenBucket:
        cap = float(runtime_config.get("trigger_bucket_capacity", 10))
        refill = float(runtime_config.get("trigger_bucket_refill", 6.0))
        bucket = self._buckets.get(key)
        if bucket is None:
            bucket = self._buckets[key] = TokenBucket(
                tokens=cap,
                max_tokens=cap,
                refill_interval=refill,
                last_refill=time.monotonic(),
            )
        bucket.max_tokens = cap
        bucket.refill_interval = refill
        return bucket

    def _decayed_fatigue(self, cs: ContextState, now: float | None = None) -> float:
        if cs.fatigue <= 0.0:
            return 0.0
        cur = time.monotonic() if now is None else now
        elapsed = max(0.0, cur - cs.fatigue_updated_at)
        half_life = max(1.0, float(runtime_config.get("trigger_fatigue_half_life", 240.0)))
        value = cs.fatigue * (0.5 ** (elapsed / half_life))
        return 0.0 if value < 1e-4 else value

    def _effective_streak(self, cs: ContextState, pending_user_ids: tuple[int, ...], now: float) -> int:
        if cs.streak <= 0 or (now - cs.last_reply_time) > _STREAK_TTL_SECONDS:
            return 0
        if cs.last_interacted_user_id is None:
            return 0
        if any(uid != cs.last_interacted_user_id for uid in pending_user_ids):
            return 0
        return cs.streak

    def _record_reply(self, cs: ContextState, user_id: int, now: float | None = None) -> None:
        cur = time.monotonic() if now is None else now
        cs.fatigue = self._decayed_fatigue(cs, cur) + 1.0
        cs.fatigue_updated_at = cur
        if (cur - cs.last_reply_time) <= _STREAK_TTL_SECONDS and cs.last_interacted_user_id == user_id:
            cs.streak += 1
        else:
            cs.streak = 1
        cs.last_reply_time = cur
        cs.last_interacted_user_id = user_id

    async def _resolve_modifiers(self, conversation_id: int) -> TriggerModifiers:
        if self._modifier_provider is None:
            return TriggerModifiers()
        try:
            result = self._modifier_provider(conversation_id)
            if inspect.isawaitable(result):
                result = await result
            return result if isinstance(result, TriggerModifiers) else TriggerModifiers()
        except Exception:
            logger.warning("Trigger modifier provider failed for conversation %s", conversation_id, exc_info=True)
            return TriggerModifiers()

    def _cancel_debounce(self, cs: ContextState) -> None:
        if cs.debounce_task is not None and not cs.debounce_task.done():
            cs.debounce_task.cancel()
        cs.debounce_task = None
        cs.pending_ctx = None
        if cs.state == TriggerState.DEBOUNCING:
            cs.state = TriggerState.IDLE

    # ── 入口 ──────────────────────────────────────────────────

    async def on_message(
        self,
        ctx: PipelineContext,
        *,
        simple_triggered: bool,
    ) -> None:
        """TriggerLLMStage 调用入口。"""
        key = _context_key(ctx)
        logger.debug("TriggerEngine.on_message %s simple_triggered=%s", key, simple_triggered)

        if simple_triggered:
            self._cancel_debounce(self._get_state(key))
            await self._schedule_delayed(ctx, key)
        else:
            await self._feed_llm_trigger(ctx, key)

    # ── 延迟积累（简易触发）──────────────────────────────────

    async def _schedule_delayed(self, ctx: PipelineContext, key: ContextKey) -> None:
        """简易触发后安排延迟响应。同一 context 去重。"""
        cs = self._get_state(key)
        event_id = await observability.trigger_event(ctx.conversation_id, "simple", ctx.state.get("message_row_id"))
        if cs.pending_delay is not None and not cs.pending_delay.done():
            await observability.update_trigger(event_id, status="coalesced")
            logger.debug("Delayed trigger already pending for %s, skipping", key)
            return

        cs.pending_delay = asyncio.create_task(self._delayed_respond(ctx, key, event_id))
        logger.debug("Scheduled delayed trigger for %s", key)

    async def _delayed_respond(self, ctx: PipelineContext, key: ContextKey, event_id: int | None = None) -> None:
        delay = float(runtime_config.get("trigger_delay", 2.0))
        await asyncio.sleep(delay)

        cs = self._get_state(key)
        cs.pending_delay = None

        logger.debug("Delayed trigger firing for %s after %.1fs", key, delay)
        await self._respond(ctx, key, event_id)

    async def _respond(self, ctx: PipelineContext, key: ContextKey, event_id: int | None) -> None:
        if not self._get_bucket(key).try_consume():
            await observability.update_trigger(event_id, status="rate_limited")
            return
        lock = self._get_lock(key)
        if lock.locked():
            await observability.update_trigger(event_id, status="locked")
            return
        cs = self._get_state(key)
        self._cancel_debounce(cs)
        async with lock:
            from sophos.pipeline import _handle_llm_trigger

            cs.state = TriggerState.RESPONDING
            trace = observability.ResponseTrace()
            with observability.scope(conversation_id=ctx.conversation_id, trigger_event_id=event_id, response=trace):
                await observability.update_trigger(event_id, status="responding")
                try:
                    await _handle_llm_trigger(ctx)
                except (Exception, asyncio.CancelledError) as exc:
                    trace.failed = True
                    await observability.record_error("workflow", exc)
                    raise
                finally:
                    ctx_state = getattr(ctx, "state", None)
                    msg_row_id = ctx_state.get("message_row_id") if isinstance(ctx_state, dict) else None
                    if msg_row_id is not None:
                        cs.last_eval_id = max(cs.last_eval_id, int(msg_row_id))
                    if trace.sent_count > 0:
                        user_id = getattr(ctx, "user_id", None)
                        self._record_reply(cs, int(user_id) if user_id is not None else 0)
                    cs.pending_ctx = None
                    cs.state = TriggerState.IDLE
                    status = "failed" if trace.failed else "replied" if trace.sent_count else "no_reply"
                    await observability.update_trigger(
                        event_id,
                        status=status,
                        sent_count=trace.sent_count,
                        run_id=trace.run_id,
                    )

    # ── 防抖汇总与 LLM 触发器 ─────────────────────────────────

    async def _feed_llm_trigger(self, ctx: PipelineContext, key: ContextKey) -> None:
        if ctx.provider_mgr.get_trigger_provider() is None:
            return

        cs = self._get_state(key)
        if cs.state == TriggerState.RESPONDING or self._get_lock(key).locked():
            logger.debug("LLM trigger skipped (%s responding)", key)
            return
        if cs.state == TriggerState.EVALUATING:
            cs.pending_ctx = ctx
            logger.debug("LLM trigger evaluating for %s, queued follow-up debounce", key)
            return

        self._schedule_debounce(ctx, key)

    def _schedule_debounce(self, ctx: PipelineContext, key: ContextKey) -> None:
        cs = self._get_state(key)
        now = time.monotonic()
        if cs.state != TriggerState.DEBOUNCING:
            cs.state = TriggerState.DEBOUNCING
            cs.debounce_started = now

        if cs.debounce_task is not None and not cs.debounce_task.done():
            cs.debounce_task.cancel()

        base_wait = max(0.0, float(runtime_config.get("trigger_debounce_seconds", 4.0)))
        max_wait = max(base_wait, float(runtime_config.get("trigger_debounce_max_wait", 12.0)))
        fatigue = self._decayed_fatigue(cs, now)
        quiet = min(max_wait, base_wait * (1.0 + 0.5 * min(fatigue, 3.0))) if fatigue >= 0.8 else base_wait
        remaining = max(0.0, max_wait - (now - cs.debounce_started))
        wait = min(quiet, remaining)

        logger.debug("Scheduled trigger debounce for %s (wait=%.1fs fatigue=%.2f)", key, wait, fatigue)
        cs.debounce_task = asyncio.create_task(self._run_debounced_eval(ctx, key, wait))

    async def _run_debounced_eval(self, ctx: PipelineContext, key: ContextKey, wait: float) -> None:
        cs = self._get_state(key)
        current_task = asyncio.current_task()
        try:
            if wait > 0:
                await asyncio.sleep(wait)
        except asyncio.CancelledError:
            return

        if cs.debounce_task is current_task:
            cs.debounce_task = None
        cs.pending_ctx = None

        if self._get_lock(key).locked():
            cs.state = TriggerState.IDLE
            return

        qps = float(runtime_config.get("trigger_qps", 0.5))
        min_interval = 1.0 / qps if qps > 0 else 2.0
        elapsed = time.monotonic() - self._global_qps_last
        if elapsed < min_interval:
            try:
                await asyncio.sleep(min_interval - elapsed)
            except asyncio.CancelledError:
                return
            if self._get_lock(key).locked():
                cs.state = TriggerState.IDLE
                return

        cs.state = TriggerState.EVALUATING
        self._global_qps_last = time.monotonic()
        should_trigger = False
        event_id: int | None = None
        try:
            should_trigger, event_id = await self._evaluate(ctx, key, since_id=cs.last_eval_id)
            if should_trigger:
                logger.debug("LLM trigger firing main LLM for %s", key)
                await self._respond(ctx, key, event_id)
                return
        except asyncio.CancelledError:
            await observability.update_trigger(event_id, status="interrupted")
            raise
        except Exception as exc:
            await observability.record_error("trigger_loop", exc)
            logger.exception("LLM trigger eval error for %s", key)
        finally:
            if cs.state == TriggerState.EVALUATING:
                cs.state = TriggerState.IDLE

        if not should_trigger and cs.pending_ctx is not None:
            next_ctx = cs.pending_ctx
            cs.pending_ctx = None
            self._schedule_debounce(next_ctx, key)

    @staticmethod
    async def _embedding_provider(ctx: PipelineContext) -> Any:
        """embedding 迁移期间向量维度不一致，跳过检索。"""
        provider = ctx.provider_mgr.get_embedding_provider()
        if provider is None:
            return None
        status = await ctx.store.pool.fetchval("SELECT migration_status FROM embedding_config WHERE id = 1")
        return None if status == "running" else provider

    async def _evaluate(
        self,
        ctx: PipelineContext,
        key: ContextKey,
        *,
        since_id: int,
    ) -> tuple[bool, int | None]:
        """调用 trigger provider 评分并结合状态做概率决策。"""
        provider = ctx.provider_mgr.get_trigger_provider()
        if provider is None:
            return False, None

        cs = self._get_state(key)
        rows = await trigger_context.load_rows(ctx.store, ctx.conversation_id)
        pending = trigger_context.pending_rows(rows, since_id=since_id, self_user_id=ctx.self_user_id)
        wait = float(runtime_config.get("trigger_eval_image_wait", 8.0))
        if pending and wait > 0:
            ids = [int(r["id"]) for r in pending]
            if await get_enrichment_registry().wait_for(ids, timeout=wait):
                rows = await trigger_context.load_rows(ctx.store, ctx.conversation_id)

        tc = trigger_context.build_trigger_context(rows, self_user_id=ctx.self_user_id, since_id=since_id)
        if tc is None:
            return False, None
        cs.last_eval_id = tc.latest_id

        # system 保持跨轮静态：persona（仅静态档案变量）+ 锁定评分规则
        memory_store = ctx.state.get("memory_store")
        values = await trigger_context.static_persona_values(
            memory_store,
            conversation_id=ctx.conversation_id,
        )
        persona = prompts.render("trigger.persona", values).text.strip()
        eval_fmt = prompts.get("trigger.eval_format")
        system_prompt = f"{persona}\n\n---\n\n{eval_fmt}" if persona else eval_fmt

        # 尾部块：待评估新消息 + 可选相关记忆，不污染前缀缓存
        pending_parts = [f"[待评估新消息]\n{tc.pending_text}"]
        used_vars, _ = prompts.references(prompts.get("trigger.persona"))
        if "memories" in used_vars:
            memories = await trigger_context.retrieve_trigger_memories(
                memory_store,
                await self._embedding_provider(ctx),
                query=tc.query,
            )
            if memories:
                pending_parts.append(f"[相关记忆]\n{memories}")

        messages: list[dict[str, Any]] = [{"role": "system", "content": system_prompt}]
        if tc.history_text:
            messages.append({"role": "user", "content": tc.history_text + "\n"})
        tail_block = "\n\n".join(pending_parts)
        messages.append({"role": "user", "content": tail_block})
        logger.debug("Trigger eval prompt for %s:\n%s\n=====\n%s\n-----\n%s", key, system_prompt, tc.history_text, tail_block)

        request_options = ProviderRequestOptions(
            cache=CachePlan(key=f"trigger:{ctx.conversation_id}"),
        )

        max_tokens = int(runtime_config.get("trigger_eval_max_tokens", 128))
        temperature = float(runtime_config.get("trigger_eval_temperature", 0.0))
        event_id = await observability.trigger_event(ctx.conversation_id, "llm", tc.latest_id)
        started = time.monotonic()
        try:
            response = await observability.chat(
                provider,
                messages,
                slot="trigger",
                temperature=temperature,
                max_tokens=max_tokens,
                request_options=request_options,
            )
        except Exception:
            await observability.update_trigger(
                event_id,
                status="failed",
                duration_ms=round((time.monotonic() - started) * 1000),
            )
            logger.warning("Trigger eval failed for %s", key, exc_info=True)
            return False, event_id

        content = (response["message"].get("content") or "").strip()
        duration_ms = round((time.monotonic() - started) * 1000)
        logger.debug("Trigger eval raw response for %s: %r", key, content)

        scores = _parse_scores(content)
        if scores is None:
            await observability.update_trigger(
                event_id,
                result="irrelevant",
                raw_result=content[:512],
                status="invalid",
                duration_ms=duration_ms,
            )
            get_run_tracker().stage("trigger", ctx.conversation_id, {"result": "invalid"})
            return False, event_id

        now = time.monotonic()
        fatigue = self._decayed_fatigue(cs, now)
        streak = self._effective_streak(cs, tc.pending_user_ids, now)
        proactive_scale = float(runtime_config.get("trigger_proactive_scale", 1.0))
        modifiers = await self._resolve_modifiers(ctx.conversation_id)
        decision = decide_trigger(
            scores,
            fatigue=fatigue,
            streak=streak,
            proactive_scale=proactive_scale,
            modifiers=modifiers,
        )

        result = "relevant_done" if decision.should_trigger else "irrelevant"
        status = "pending" if decision.should_trigger else "ignored"
        summary = (
            f"d={scores.direct} i={scores.interest} v={scores.value} "
            f"p={decision.probability:.2f} roll={decision.roll:.2f} "
            f"f={decision.fatigue:.2f} s={decision.streak}"
        )
        if scores.reason:
            summary = f"{summary} | {scores.reason}"

        logger.debug("LLM trigger decision for %s: %s (%s)", key, result, summary)
        await observability.update_trigger(
            event_id,
            result=result,
            raw_result=summary[:512],
            status=status,
            duration_ms=duration_ms,
        )
        get_run_tracker().stage(
            "trigger",
            ctx.conversation_id,
            {
                "result": result,
                "scores": {"d": scores.direct, "i": scores.interest, "v": scores.value},
                "probability": round(decision.probability, 3),
            },
        )
        return decision.should_trigger, event_id


# ── 单例 ──────────────────────────────────────────────────────

_engine: TriggerEngine | None = None


def get_trigger_engine() -> TriggerEngine:
    global _engine  # noqa: PLW0603
    if _engine is None:
        _engine = TriggerEngine()
    return _engine
