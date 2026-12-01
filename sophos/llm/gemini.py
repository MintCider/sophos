"""Gemini 原生 API 的 LLM Provider 实现。

使用 /v1beta/models/{model}:generateContent 端点，
在 API 边界做 OpenAI ↔ Gemini 格式双向转换。
内部消息格式统一为 OpenAI Chat Completions 格式。
"""

import ast
import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import aiohttp
from jsonschema import Draft202012Validator

from sophos.llm.provider import (
    ChatResponse,
    FirstTokenCallback,
    LLMProvider,
    Message,
    ProviderRequestOptions,
    UsageInfo,
)
from sophos.llm.schema import compile_gemini_schema

logger = logging.getLogger(__name__)

TRACE = 5
_MAX_REQUEST_ATTEMPTS = 3
_INITIAL_RETRY_DELAY_SECONDS = 1.0
_MAX_RETRY_DELAY_SECONDS = 30.0
_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})


class GeminiToolCallFormatError(ValueError):
    """A required tool call was returned as unusable text."""


def _parse_text_call(text: str) -> tuple[str, dict[str, Any]]:
    legacy = re.fullmatch(r"send_message\(reply_to_message_id=(\d+)\)[ \t]+(.+)", text, re.DOTALL)
    if legacy:
        return "send_message", {"reply_to_message_id": int(legacy[1]), "text": legacy[2]}
    match = re.fullmatch(r"([A-Za-z_]\w*)\s*\((.*)\)", text, re.DOTALL)
    if not match:
        raise ValueError
    if match[2].lstrip().startswith("{"):
        args = json.loads(match[2])
    else:
        call = ast.parse(text, mode="eval").body
        if (
            not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
            or call.func.id != match[1] or call.args or ast.get_source_segment(text, call) != text
        ):
            raise ValueError
        args = {}
        for kw in call.keywords:
            if kw.arg is None or kw.arg in args:
                raise ValueError
            args[kw.arg] = ast.literal_eval(kw.value)
    return match[1], args


def _recover_required_call(response: ChatResponse, tools: list[dict[str, Any]]) -> None:
    if response["message"].get("tool_calls"):
        return
    if response.get("native_metadata", {}).get("finishReason") != "STOP":
        raise GeminiToolCallFormatError("Gemini did not finish a required tool call")
    functions = {t["function"]["name"]: t["function"] for t in tools if t.get("type") == "function"}
    try:
        name, args = _parse_text_call((response["message"].get("content") or "").strip())
        schema = functions[name].get("parameters") or {"type": "object"}
        if not Draft202012Validator({"additionalProperties": False, **schema}).is_valid(args):
            raise ValueError
        arguments = json.dumps(args, ensure_ascii=False, allow_nan=False)
    except (ValueError, TypeError, KeyError, SyntaxError, RecursionError):
        raise GeminiToolCallFormatError("Gemini text did not match a declared tool call") from None
    response["message"] = {
        "role": "assistant",
        "tool_calls": [{"id": f"call_{uuid.uuid4().hex[:8]}", "type": "function",
                        "function": {"name": name, "arguments": arguments}}],
    }
    response["finish_reason"] = "tool_calls"
    response["native_metadata"]["recovered_text_call"] = True
    logger.debug("Recovered Gemini text tool call: %s", name)


def _flatten_tool_results(messages: list[Message]) -> str:
    chunks: list[str] = []
    for message in messages:
        name = str(message.get("name") or "")
        content = str(message.get("content") or "")
        chunks.append(f"{name}: {content}" if name else content)
    return "\n".join(chunk for chunk in chunks if chunk)


def _function_response_part(message: Message) -> dict[str, Any]:
    try:
        result = json.loads(message.get("content", "{}"))
    except json.JSONDecodeError:
        result = {"result": message.get("content", "")}
    if not isinstance(result, dict):
        result = {"result": result}
    return {
        "functionResponse": {
            "name": message.get("name", ""),
            "response": result,
        },
    }


def _can_attach_function_response(contents: list[dict[str, Any]]) -> bool:
    if not contents:
        return False
    last = contents[-1]
    parts = last.get("parts") or []
    if last.get("role") == "user" and any("functionResponse" in part for part in parts):
        return True
    return last.get("role") == "model" and any("functionCall" in part for part in parts)


class _GeminiAPIError(RuntimeError):
    def __init__(self, status: int, body: str, retry_after: str | None) -> None:
        super().__init__(f"Gemini API error {status}: {body}")
        self.status = status
        self.body = body
        self.retry_after = retry_after


class GeminiProvider(LLMProvider):
    """Gemini 原生 API Provider。"""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        model: str,
        default_temperature: float | None = None,
        default_max_tokens: int = 4096,
        request_timeout: int = 60,
        stream: bool = True,
        extra_body: dict[str, Any] | None = None,
    ) -> None:
        self._root = base_url.strip().rstrip("/")
        self._api_key = api_key
        self._model = model
        self._default_temperature = default_temperature
        self._default_max_tokens = default_max_tokens
        self._request_timeout = request_timeout
        self._stream = stream
        self._extra_body = extra_body or {}
        self._session: aiohttp.ClientSession | None = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": self._api_key,
                },
            )
        return self._session

    # ── OpenAI → Gemini 转换 ──────────────────────────────

    @staticmethod
    def _convert_user_parts(content: Any) -> list[dict[str, Any]]:
        if isinstance(content, list):
            parts: list[dict[str, Any]] = []
            for item in content:
                if not isinstance(item, dict):
                    continue
                itype = item.get("type")
                if itype == "text":
                    parts.append({"text": str(item.get("text", ""))})
                elif itype == "image_url":
                    url = str((item.get("image_url") or {}).get("url") or "")
                    if url.startswith("data:") and ";base64," in url:
                        header, b64_data = url.split(";base64,", 1)
                        mime_type = header.removeprefix("data:") or "image/png"
                        parts.append({"inlineData": {"mimeType": mime_type, "data": b64_data}})
            return parts or [{"text": ""}]
        return [{"text": "" if content is None else str(content)}]

    @classmethod
    def _convert_messages(
        cls,
        messages: list[Message],
    ) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """将 OpenAI messages 转换为 Gemini contents + systemInstruction。

        Returns:
            (system_instruction, contents)
        """
        system_instruction: dict[str, Any] | None = None
        contents: list[dict[str, Any]] = []
        for msg in messages:
            role = msg.get("role", "user")

            if role == "system":
                system_instruction = {"parts": [{"text": msg.get("content", "")}]}
                continue

            if role == "user":
                user_parts = cls._convert_user_parts(msg.get("content", ""))
                if (
                    contents
                    and contents[-1]["role"] == "user"
                    and not any("functionResponse" in p for p in contents[-1]["parts"])
                ):
                    contents[-1]["parts"].extend(user_parts)
                else:
                    contents.append({"role": "user", "parts": user_parts})
                continue

            if role == "assistant":
                parts: list[dict[str, Any]] = []
                text_sig = msg.get("_gemini_text_signature")
                if msg.get("content"):
                    text_part: dict[str, Any] = {"text": msg["content"]}
                    if text_sig:
                        text_part["thoughtSignature"] = text_sig
                    parts.append(text_part)
                for index, tc in enumerate(msg.get("tool_calls") or []):
                    fn = tc.get("function", {})
                    raw = fn.get("arguments", "{}")
                    try:
                        args = raw if isinstance(raw, dict) else json.loads(raw)
                    except json.JSONDecodeError:
                        args = {}
                    fc_part: dict[str, Any] = {
                        "functionCall": {"name": fn.get("name", ""), "args": args},
                    }
                    if tc.get("thought_signature"):
                        fc_part["thoughtSignature"] = tc["thought_signature"]
                    elif index == 0:
                        # Gemini's REST placeholder for imported calls without a signature.
                        fc_part["thoughtSignature"] = "skip_thought_signature_validator"
                    parts.append(fc_part)
                if parts:
                    if (
                        contents
                        and contents[-1]["role"] == "model"
                        and not any("functionCall" in p for p in contents[-1]["parts"])
                        and not any("functionCall" in p for p in parts)
                    ):
                        contents[-1]["parts"].extend(parts)
                    else:
                        contents.append({"role": "model", "parts": parts})
                continue

            if role == "tool":
                if _can_attach_function_response(contents):
                    fr_part = _function_response_part(msg)
                    if (
                        contents
                        and contents[-1]["role"] == "user"
                        and any("functionResponse" in p for p in contents[-1]["parts"])
                    ):
                        contents[-1]["parts"].append(fr_part)
                    else:
                        contents.append({"role": "user", "parts": [fr_part]})
                else:
                    results = _flatten_tool_results([msg])
                    if results:
                        if contents and contents[-1]["role"] == "user":
                            contents[-1]["parts"].append({"text": results})
                        else:
                            contents.append({"role": "user", "parts": [{"text": results}]})

        return system_instruction, contents

    @staticmethod
    def _convert_tools(tools: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """将 OpenAI tool schemas 转换为 Gemini functionDeclarations。"""
        declarations = []
        for tool in tools:
            if tool.get("type") != "function":
                continue
            fn = tool["function"]
            decl: dict[str, Any] = {
                "name": fn["name"],
                "description": fn.get("description", ""),
            }
            if fn.get("parameters"):
                decl["parameters"] = compile_gemini_schema(fn["parameters"])
            declarations.append(decl)
        return [{"functionDeclarations": declarations}] if declarations else []

    def _build_payload(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None,
        temperature: float | None,
        max_tokens: int | None,
        request_options: ProviderRequestOptions | None,
    ) -> dict[str, Any]:
        options = request_options or ProviderRequestOptions()
        system_instruction, contents = self._convert_messages(messages)
        payload: dict[str, Any] = {"contents": contents}
        if system_instruction:
            payload["systemInstruction"] = system_instruction
        if tools and options.tool_choice != "none":
            payload["tools"] = self._convert_tools(tools)
            mode = "ANY" if options.tool_choice == "required" else "VALIDATED"
            payload["toolConfig"] = {"functionCallingConfig": {"mode": mode}}
        elif options.tool_choice == "none":
            payload["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}

        gen_config: dict[str, Any] = {
            "maxOutputTokens": max_tokens if max_tokens is not None else self._default_max_tokens,
        }
        temp = temperature if temperature is not None else self._default_temperature
        if temp is not None:
            gen_config["temperature"] = temp
        gen_config.update(self._extra_body)
        payload["generationConfig"] = gen_config
        return payload

    # ── Gemini → OpenAI 转换 ──────────────────────────────

    @staticmethod
    def _parse_gemini_response(data: dict[str, Any]) -> ChatResponse:
        """将 Gemini API 响应转换为 OpenAI ChatResponse。"""
        candidates = data.get("candidates", [])
        if not candidates:
            # 可能被安全过滤
            return {
                "message": {"role": "assistant", "content": "[Gemini: 响应被过滤]"},
                "usage": None,
                "finish_reason": "stop",
            }

        candidate = candidates[0]
        parts = candidate.get("content", {}).get("parts", [])

        # 拆分 text 和 functionCall
        # thought parts（thought=true）跳过，不 round-trip；
        # 但保留 text/functionCall 上的 thoughtSignature 用于 round-trip。
        text_parts: list[str] = []
        text_signature: str | None = None
        tool_calls: list[dict[str, Any]] = []
        for part in parts:
            if part.get("thought"):
                continue
            if "text" in part:
                text_parts.append(part["text"])
                if "thoughtSignature" in part:
                    text_signature = part["thoughtSignature"]
            elif "functionCall" in part:
                fc = part["functionCall"]
                tc: dict[str, Any] = {
                    "id": f"call_{uuid.uuid4().hex[:8]}",
                    "type": "function",
                    "function": {
                        "name": fc.get("name", ""),
                        "arguments": json.dumps(
                            fc.get("args", {}),
                            ensure_ascii=False,
                        ),
                    },
                }
                if "thoughtSignature" in part:
                    tc["thought_signature"] = part["thoughtSignature"]
                tool_calls.append(tc)

        message: Message = {"role": "assistant"}  # type: ignore[typeddict-item]
        content = "".join(text_parts)
        if content:
            message["content"] = content
        if tool_calls:
            message["tool_calls"] = tool_calls
        if text_signature:
            message["_gemini_text_signature"] = text_signature  # type: ignore[typeddict-item]

        # finishReason 映射
        raw_reason = candidate.get("finishReason", "STOP")
        reason_map = {
            "STOP": "stop",
            "MAX_TOKENS": "length",
            "SAFETY": "stop",
            "RECITATION": "stop",
            "OTHER": "stop",
        }
        finish_reason = reason_map.get(raw_reason, "stop")
        if tool_calls and finish_reason == "stop":
            finish_reason = "tool_calls"

        # usage
        usage: UsageInfo | None = None
        um = data.get("usageMetadata")
        if um:
            usage = {
                "prompt_tokens": um.get("promptTokenCount", 0),
                "completion_tokens": um.get("candidatesTokenCount", 0),
                "total_tokens": um.get("totalTokenCount", 0),
                "cached_input_tokens": um.get("cachedContentTokenCount", 0),
                "raw": um,
            }

        result: ChatResponse = {
            "message": message,
            "usage": usage,
            "finish_reason": finish_reason,
            "provider": "gemini",
            "native_metadata": {
                key: data[key]
                for key in ("modelVersion", "responseId", "promptFeedback")
                if key in data
            },
        }
        result["native_metadata"]["finishReason"] = candidate.get("finishReason")
        logger.log(
            TRACE,
            "Gemini response:\n%s",
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
        )
        return result

    # ── chat 主方法 ───────────────────────────────────────

    async def chat(
        self,
        messages: list[Message],
        tools: list[dict[str, Any]] | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        on_first_token: FirstTokenCallback | None = None,
        request_options: ProviderRequestOptions | None = None,
    ) -> ChatResponse:
        payload = self._build_payload(messages, tools, temperature, max_tokens, request_options)

        session = self._get_session()
        logger.log(
            TRACE,
            "Gemini payload:\n%s",
            json.dumps(payload, ensure_ascii=False, indent=2),
        )

        first_token_notified = False

        async def notify_first_token_once() -> None:
            nonlocal first_token_notified
            if first_token_notified or on_first_token is None:
                return
            first_token_notified = True
            await on_first_token()

        for attempt in range(1, _MAX_REQUEST_ATTEMPTS + 1):
            try:
                response = await self._chat_once(
                    session,
                    payload,
                    messages_count=len(messages),
                    tools_count=len(tools) if tools else 0,
                    on_first_token=notify_first_token_once,
                )
                if tools and request_options and request_options.tool_choice == "required":
                    _recover_required_call(response, tools)
                return response
            except _GeminiAPIError as exc:
                if attempt >= _MAX_REQUEST_ATTEMPTS or not self._is_retryable_response(
                    exc.status,
                    exc.body,
                ):
                    raise
                delay = self._retry_delay(exc.retry_after, attempt)
                reason = f"HTTP {exc.status}"
            except (aiohttp.ClientError, TimeoutError) as exc:
                if attempt >= _MAX_REQUEST_ATTEMPTS:
                    raise
                delay = self._retry_delay(None, attempt)
                reason = type(exc).__name__

            logger.warning(
                "Gemini request failed with %s; retrying in %.1fs (attempt %d/%d)",
                reason,
                delay,
                attempt + 1,
                _MAX_REQUEST_ATTEMPTS,
            )
            await asyncio.sleep(delay)

        raise AssertionError("unreachable")

    async def _chat_once(
        self,
        session: aiohttp.ClientSession,
        payload: dict[str, Any],
        *,
        messages_count: int,
        tools_count: int,
        on_first_token: FirstTokenCallback,
    ) -> ChatResponse:
        if self._stream:
            url = f"{self._root}/models/{self._model}:streamGenerateContent?alt=sse"
            logger.debug(
                "Gemini request (stream): model=%s, messages=%d, tools=%s",
                self._model,
                messages_count,
                tools_count,
            )
            timeout = aiohttp.ClientTimeout(
                total=self._request_timeout * 5,
                sock_read=float(self._request_timeout),
            )
            async with session.post(url, json=payload, timeout=timeout) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    raise _GeminiAPIError(
                        resp.status,
                        body,
                        resp.headers.get("Retry-After"),
                    )
                return await self._consume_stream(resp, on_first_token=on_first_token)
        else:
            url = f"{self._root}/models/{self._model}:generateContent"
            logger.debug(
                "Gemini request: model=%s, messages=%d, tools=%s",
                self._model,
                messages_count,
                tools_count,
            )
            timeout = aiohttp.ClientTimeout(total=self._request_timeout)
            async with session.post(url, json=payload, timeout=timeout) as resp:
                if resp.status != 200:
                    body = await resp.text()
                    raise _GeminiAPIError(
                        resp.status,
                        body,
                        resp.headers.get("Retry-After"),
                    )
                data = await resp.json()
            return self._parse_gemini_response(data)

    @staticmethod
    def _is_retryable_response(status: int, body: str) -> bool:
        if status not in _RETRYABLE_HTTP_STATUSES:
            return False

        try:
            error = json.loads(body).get("error", {})
        except (json.JSONDecodeError, AttributeError):
            return True
        if not isinstance(error, dict):
            return True

        upstream_code = error.get("code")
        try:
            upstream_status = int(upstream_code)
        except (TypeError, ValueError):
            return True
        return not (400 <= upstream_status < 500 and upstream_status != 429)

    @staticmethod
    def _retry_delay(retry_after: str | None, failed_attempt: int) -> float:
        delay: float | None = None
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                try:
                    retry_at = parsedate_to_datetime(retry_after)
                    if retry_at.tzinfo is None:
                        retry_at = retry_at.replace(tzinfo=UTC)
                    delay = (retry_at - datetime.now(UTC)).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    delay = None
        if delay is None:
            delay = _INITIAL_RETRY_DELAY_SECONDS * (2 ** (failed_attempt - 1))
        return min(max(delay, 0.0), _MAX_RETRY_DELAY_SECONDS)

    # ── Streaming ─────────────────────────────────────────

    async def _consume_stream(
        self,
        resp: aiohttp.ClientResponse,
        *,
        on_first_token: FirstTokenCallback | None = None,
    ) -> ChatResponse:
        """读取 Gemini SSE stream，累积为完整 ChatResponse。

        Gemini streaming 每个 chunk 是完整的 candidate 结构（非 delta），
        text 和 functionCall 需要跨 chunk 累积。
        """
        text_parts: list[str] = []
        text_signature: str | None = None
        tool_calls: list[dict[str, Any]] = []
        finish_reason = "stop"
        native_reason = None
        usage: UsageInfo | None = None
        chunk_count = 0
        first_token_seen = False

        while True:
            line_bytes = await resp.content.readline()
            if not line_bytes:
                break
            line = line_bytes.decode("utf-8").strip()
            if not line or not line.startswith("data: "):
                continue
            data_str = line[6:]

            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                logger.warning("Malformed Gemini SSE chunk: %s", data_str[:200])
                continue

            chunk_count += 1

            # 累积 candidates
            candidates = chunk.get("candidates", [])
            if candidates:
                candidate = candidates[0]
                for part in candidate.get("content", {}).get("parts", []):
                    if part.get("thought"):
                        continue
                    if "text" in part:
                        text_parts.append(part["text"])
                        if part["text"] and not first_token_seen:
                            first_token_seen = True
                            if on_first_token is not None:
                                await on_first_token()
                        if "thoughtSignature" in part:
                            text_signature = part["thoughtSignature"]
                    elif "functionCall" in part:
                        fc = part["functionCall"]
                        tc: dict[str, Any] = {
                            "id": f"call_{uuid.uuid4().hex[:8]}",
                            "type": "function",
                            "function": {
                                "name": fc.get("name", ""),
                                "arguments": json.dumps(
                                    fc.get("args", {}),
                                    ensure_ascii=False,
                                ),
                            },
                        }
                        if "thoughtSignature" in part:
                            tc["thought_signature"] = part["thoughtSignature"]
                        tool_calls.append(tc)
                raw_reason = candidate.get("finishReason")
                if raw_reason:
                    native_reason = raw_reason
                    reason_map = {
                        "STOP": "stop",
                        "MAX_TOKENS": "length",
                        "SAFETY": "stop",
                        "RECITATION": "stop",
                    }
                    finish_reason = reason_map.get(raw_reason, "stop")

            # usageMetadata（通常在最后一个 chunk）
            um = chunk.get("usageMetadata")
            if um:
                usage = {
                    "prompt_tokens": um.get("promptTokenCount", 0),
                    "completion_tokens": um.get("candidatesTokenCount", 0),
                    "total_tokens": um.get("totalTokenCount", 0),
                    "cached_input_tokens": um.get("cachedContentTokenCount", 0),
                    "raw": um,
                }

        # 组装
        message: Message = {"role": "assistant"}  # type: ignore[typeddict-item]
        content = "".join(text_parts)
        if content:
            message["content"] = content
        if tool_calls:
            message["tool_calls"] = tool_calls
            if finish_reason == "stop":
                finish_reason = "tool_calls"
        if text_signature:
            message["_gemini_text_signature"] = text_signature  # type: ignore[typeddict-item]

        logger.debug(
            "Gemini stream complete: %d chunks, content_len=%d, tool_calls=%d, finish=%s",
            chunk_count,
            len(content),
            len(tool_calls),
            finish_reason,
        )
        result: ChatResponse = {
            "message": message,
            "usage": usage,
            "finish_reason": finish_reason,
            "provider": "gemini",
            "native_metadata": {"finishReason": native_reason},
        }
        logger.log(
            TRACE,
            "Gemini response:\n%s",
            json.dumps(result, ensure_ascii=False, indent=2, default=str),
        )
        return result

    async def close(self) -> None:
        if self._session and not self._session.closed:
            await self._session.close()
            self._session = None
