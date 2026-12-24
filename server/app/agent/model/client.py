"""模型客户端初始化与 OpenAI 兼容端点的必要协议适配。"""

from __future__ import annotations

import asyncio
import email.utils
import json
import math
import random
from collections.abc import AsyncIterator, Sequence
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field
from datetime import timezone
from typing import Any, Literal
from uuid import uuid4

import httpx
import httpx2
import openai
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import _convert_message_to_dict
from pydantic import Field, field_validator

from app.agent.model.runtime import (
    ACTIVE_MODEL_CALL_ID,
    ACTIVE_RUN_ID,
    ModelGateError,
    ModelRuntime,
)
from app.core.config import settings
from app.core.logger import CURRENT_CALL_ID, error_reason, logger


async def close_model_client(model: BaseChatModel) -> None:
    """关闭由本轮构建器显式创建的模型连接池，测试替身没有自有连接时保持无操作。"""
    if isinstance(model, ReasoningChatOpenAI):
        await model.aclose_owned_transport()


_CONTEXT_HEADER = "X-ModelGate-Context"
_BREAKDOWN_KEYS = ("system", "tools", "summary", "user", "assistant", "tool_results")
# 物理调用返回前的上下文事实按 X-Call-ID 暂存；请求结束后必须移除。
_PENDING_CONTEXT: dict[str, dict[str, Any]] = {}
# 供应商在 OpenAI 兼容响应中把思考放在扩展字段或内容块里，这里统一提取供流式事件使用。
_REASONING_FIELDS = ("reasoning_content",)
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})


def extract_reasoning_text(message: BaseMessage) -> str:
    """从消息或流式分片的扩展字段与内容块中提取思考文本。"""
    # 扩展字段与内容块可能同时存在，优先使用扩展字段避免重复拼接思考。
    for key in _REASONING_FIELDS:
        value = message.additional_kwargs.get(key)
        if isinstance(value, str) and value:
            return value
    if isinstance(message.content, list):
        parts: list[str] = []
        for block in message.content:
            if isinstance(block, dict) and block.get("type") in _REASONING_BLOCK_TYPES:
                text = block.get("thinking") or block.get("reasoning") or block.get("text")
                if isinstance(text, str) and text:
                    parts.append(text)
        return "".join(parts)
    return ""


def _parse_breakdown(raw: Any) -> dict[str, int] | None:
    """校验并提取可选的 6 项上下文 Token 分桶字典。"""
    if not isinstance(raw, dict):
        return None
    out: dict[str, int] = {}
    for key in _BREAKDOWN_KEYS:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            return None
        out[key] = value
    return out


def _parse_gate_context(raw: str) -> dict[str, Any] | None:
    """解析网关响应头中的上下文事实；格式错误时忽略而不是破坏模型调用。"""
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            raise ValueError("context must be an object")
        values: dict[str, Any] = {
            key: payload[key]
            for key in ("input_tokens", "input_budget", "context_window")
        }
    except (KeyError, TypeError, ValueError):
        logger.bind(phase="model").warning("ModelGate 上下文响应头无法解析，已忽略")
        return None
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values.values()):
        logger.bind(phase="model").warning("ModelGate 上下文响应头字段类型不合法，已忽略")
        return None
    if values["input_tokens"] < 0 or values["input_budget"] <= 0 or values["context_window"] <= 0:
        return None
    if (breakdown := _parse_breakdown(payload.get("breakdown"))) is not None:
        values["breakdown"] = breakdown
    return values


def _clean_message_dict(raw: dict[str, Any]) -> dict[str, Any]:
    """将 LangChain 转换后的消息字典对齐到 ModelGate 估算契约。"""
    cleaned = {k: v for k, v in raw.items() if v is not None}
    if cleaned.get("role") == "developer":
        cleaned["role"] = "system"
    return cleaned


def serialize_context_payload(
    messages: Sequence[BaseMessage],
    *,
    system_prompt: str | SystemMessage | None = None,
    tools: Sequence[Any] | None = None,
    tool_choice: Any = None,
    model: str | None = None,
) -> dict[str, Any]:
    """把 LangChain 消息与工具定义序列化为 ModelGate `/v1/context/estimate` 请求体。"""
    serialized: list[dict[str, Any]] = []
    if isinstance(system_prompt, SystemMessage):
        serialized.append(_clean_message_dict(_convert_message_to_dict(system_prompt)))
    elif isinstance(system_prompt, str) and system_prompt:
        serialized.append({"role": "system", "content": system_prompt})
    for message in messages:
        entry = _clean_message_dict(_convert_message_to_dict(message))
        if message.additional_kwargs.get("lc_source") == "summarization":
            entry["category"] = "summary"
        serialized.append(entry)
    payload: dict[str, Any] = {"messages": serialized}
    if model:
        payload["model"] = model
    if tools:
        converted_tools: list[dict[str, Any]] = []
        for tool in tools:
            if isinstance(tool, dict):
                converted_tools.append(tool)
            else:
                converted_tools.append(convert_to_openai_tool(tool))
        payload["tools"] = converted_tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
    return payload


async def estimate_context(
    runtime: ModelRuntime,
    payload: dict[str, Any],
    *,
    timeout: float = 3.0,
) -> dict[str, Any] | None:
    """调用 ModelGate 无状态估算接口取得实时上下文水位；网络或协议异常时返回 None。"""
    url = f"{settings.model_gate.base_url.rstrip('/')}/context/estimate"
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(
                url,
                headers={"Authorization": f"Bearer {runtime.api_key}", "Accept": "application/json"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.bind(phase="model").warning("ModelGate 上下文估算请求失败，已降级忽略：{}", error_reason(exc))
        return None
    if response.status_code != 200:
        logger.bind(phase="model").warning(
            "ModelGate 上下文估算返回非 200 status={}", response.status_code,
        )
        return None
    try:
        body = response.json()
    except ValueError:
        logger.bind(phase="model").warning("ModelGate 上下文估算响应非合法 JSON，已忽略")
        return None
    data = body.get("data") if isinstance(body, dict) and body.get("code") == 0 else None
    if not isinstance(data, dict):
        return None
    tokens = data.get("input_tokens")
    budget = data.get("input_budget")
    window = data.get("context_window")
    if any(isinstance(v, bool) or not isinstance(v, int) for v in (tokens, budget, window)):
        return None
    if tokens < 0 or budget <= 0 or window <= 0:
        return None
    result: dict[str, Any] = {
        "model": str(data.get("model") or runtime.model),
        "input_tokens": tokens,
        "input_budget": budget,
        "context_window": window,
        "exceeds": bool(data.get("exceeds", tokens > budget)),
    }
    if (breakdown := _parse_breakdown(data.get("breakdown"))) is not None:
        result["breakdown"] = breakdown
    return result


def _gateway_model_missing(exc: BaseException) -> bool:
    """识别网关目录未命中的 404，转为提示重新选择的模型错误。"""
    return isinstance(exc, openai.NotFoundError) and "model not found" in str(exc).lower()


def _gate_error_code(exc: BaseException) -> str | None:
    """读取 OpenAI SDK BadRequestError 的稳定错误码，兼容 body 字典形态。"""
    code = getattr(exc, "code", None)
    if isinstance(code, str) and code:
        return code
    body = getattr(exc, "body", None)
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("code"), str):
            return error["code"]
    return None


# Chat Completions 流的合法结束原因：缺少结束帧必须按残缺流处理。
_FINISH_REASONS = frozenset({"stop", "tool_calls", "length", "content_filter", "function_call"})
# 建连与 TLS 握手上限：避免死链或黑洞路由按 300s 读超时卡死整次重试。
_CONNECT_TIMEOUT = 15.0
# 统一的模型层重试节奏：与 OpenAI SDK 默认退避一致，并限制单次服务端指导等待时长。
_INITIAL_RETRY_DELAY = 0.5
_MAX_RETRY_DELAY = 8.0
_MAX_RETRY_AFTER = 30.0
# 传输层异常集合：触发连接池与代理配置轮换，不误伤 429/5xx 的健康长连接。
_TRANSPORT_ERRORS = (
    ModelConnectionError,
    ModelTimeoutError,
    openai.APIConnectionError,
    openai.APITimeoutError,
    httpx2.TransportError,
    TimeoutError,
)
_RETRYABLE_ERRORS = (
    *_TRANSPORT_ERRORS,
    ModelRateLimitError,
    ModelAPIError,
    openai.RateLimitError,
    openai.InternalServerError,
)


def _build_http_timeout(timeout: float) -> httpx2.Timeout:
    """构造分段 HTTP 超时：保留流式读写长超时，同时让建连与 TLS 握手快速失败。"""
    return httpx2.Timeout(timeout, connect=min(timeout, _CONNECT_TIMEOUT))


def _build_async_http_client(base_url: str, timeout: httpx2.Timeout) -> httpx2.AsyncClient:
    """构造不重试的独立异步 HTTP 客户端，并挂载 ModelGate 响应关联头校验钩子。"""
    return httpx2.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        limits=openai.DEFAULT_CONNECTION_LIMITS,
        follow_redirects=True,
        trust_env=True,
        # httpx 默认不重试；模型层统一控制重试次数，每次重试生成新的 X-Call-ID。
        event_hooks={"response": [_verify_model_gate_response_headers]},
    )


async def _verify_model_gate_response_headers(response: httpx2.Response) -> None:
    """校验成功响应回显的 ModelGate 关联头，并在 2xx 响应上暂存上下文位置事实。"""
    # 鉴权/限流失败发生在调用头回显之前，非 2xx 原样保留网关错误，避免协议校验覆盖 401。
    if not response.is_success:
        return
    for header in ("X-Run-ID", "X-Call-ID"):
        sent = response.request.headers.get(header)
        echoed = response.headers.get(header)
        if sent == echoed:
            continue
        logger.bind(phase="model").error(
            "ModelGate 响应关联头不一致 header={} sent={} echoed={}", header, sent, echoed,
        )
        if sent is None:
            raise ModelProtocolError(f"ModelGate 响应头 {header} 未在请求中携带")
        if echoed is None:
            raise ModelProtocolError(f"ModelGate 响应缺少 {header}")
        raise ModelProtocolError(f"ModelGate 响应头 {header} 与请求不一致")
    call_id = response.request.headers.get("X-Call-ID")
    if call_id:
        raw = response.headers.get(_CONTEXT_HEADER)
        if raw:
            parsed = _parse_gate_context(raw)
            if parsed is not None:
                _PENDING_CONTEXT[call_id] = parsed


def _retry_after_seconds(error: BaseException) -> float | None:
    """从异常携带的响应头解析 Retry-After 或 Retry-After-Ms 秒数。"""
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        headers = getattr(error, "headers", None)
    if headers is None:
        return None
    for name, divisor in (("retry-after-ms", 1000.0), ("retry-after", 1.0)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            return float(value) / divisor
        except (TypeError, ValueError):
            if name != "retry-after":
                continue
            try:
                retry_at = email.utils.parsedate_to_datetime(str(value))
            except (TypeError, ValueError, OverflowError):
                return None
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=timezone.utc)
            return retry_at.timestamp() - time.time()
    return None


@dataclass(frozen=True)
class ModelRetryPolicy:
    """所有模型调用共用的唯一重试策略：次数、错误分类、退避与日志。"""

    retry_limit: int = 0

    @property
    def attempts(self) -> int:
        """返回包含首次请求在内的总尝试次数。"""
        return self.retry_limit + 1

    def should_retry(self, error: BaseException) -> bool:
        """判断异常是否属于可安全重放的临时故障。"""
        if isinstance(error, _RETRYABLE_ERRORS):
            return True
        if isinstance(error, openai.APIStatusError):
            return error.status_code in {408, 409, 429} or error.status_code >= 500
        return False

    def delay(self, retry: int, error: BaseException) -> float:
        """计算第 retry 次重试前的等待秒数，优先遵守服务端 Retry-After。"""
        retry_after = _retry_after_seconds(error)
        if retry_after is not None and math.isfinite(retry_after) and retry_after >= 0:
            return min(retry_after, _MAX_RETRY_AFTER)
        backoff = min(_INITIAL_RETRY_DELAY * (2.0 ** min(retry - 1, 10)), _MAX_RETRY_DELAY)
        return backoff * (1 - 0.25 * random.random())

    async def wait(self, *, retry: int, error: Exception, model: str) -> None:
        """记录重试警告并按统一退避等待下一次尝试。"""
        seconds = self.delay(retry, error)
        logger.bind(phase="model").warning(
            "模型调用失败，{:.2f}s 后重试 · model={} retry={}/{} · 原因：{}",
            seconds,
            model,
            retry,
            self.retry_limit,
            error_reason(error),
        )
        await asyncio.sleep(seconds)

    def annotate(self, error: Exception, attempts: int) -> None:
        """在最终失败异常上标注实际尝试次数。"""
        error.add_note(f"模型调用最终失败：attempt={attempts}/{self.attempts}")


@dataclass
class _StreamAttempt:
    """记录单次流式尝试的产出、完整性与工具参数，用于判断失败后能否安全重放。"""

    chunks: int = 0
    meaningful: bool = False
    finished: bool = False
    arguments: dict[int, list[str]] = field(default_factory=dict)


def _has_meaningful_output(
    message: BaseMessage,
    *,
    thinking_len: int,
    text_len: int,
    tool_chunks: int,
    finish_reason: str | None,
) -> bool:
    """判断分片是否包含思考、正文、工具、结束帧或供应商附加内容。"""
    if thinking_len or text_len or tool_chunks or finish_reason is not None:
        return True
    # 非文本内容块与旧式 function_call、refusal、audio 等供应商扩展字段同样不可安全重放。
    if isinstance(message.content, list) and message.content:
        return True
    return any(
        any(bool(item) for item in value.values())
        if isinstance(value, dict)
        else bool(value)
        for value in message.additional_kwargs.values()
    )


class ModelOutputTruncatedError(RuntimeError):
    """模型输出达到上限，响应未完整结束。"""


class ModelProtocolError(RuntimeError):
    """模型流或工具调用协议不完整。"""


def validate_model_response(message: AIMessage) -> None:
    """在执行工具或提交摘要前校验聚合响应。"""
    if message.response_metadata.get("finish_reason") == "length":
        raise ModelOutputTruncatedError(
            "模型输出达到最大长度，响应未完整结束；请缩小本次输出规模后继续"
        )
    if message.invalid_tool_calls:
        raise ModelProtocolError("模型返回了无法解析的工具调用")
    ids = [call.get("id") for call in message.tool_calls]
    if any(not call.get("id") or not call.get("name") for call in message.tool_calls) or len(ids) != len(set(ids)):
        raise ModelProtocolError("模型返回了缺失或重复的工具调用标识")
    for call in message.tool_calls:
        if not isinstance(call.get("args"), dict):
            raise ModelProtocolError("模型返回的工具调用参数必须是 JSON 对象")


def attach_call_id(exc: BaseException, call_id: str | None) -> None:
    """把本次物理模型请求的 call_id 附加到异常，供错误日志关联具体请求。"""
    if not call_id:
        return
    try:
        exc.call_id = call_id
    except (AttributeError, TypeError):
        pass


def _normalize_model_error(exc: Exception, model_name: str) -> Exception:
    """把超时与网关错误归一为模型层可重试或可识别的异常。"""
    if isinstance(exc, TimeoutError):
        return ModelTimeoutError(str(exc))
    if isinstance(exc, openai.BadRequestError) and _gate_error_code(exc) == "context_length_exceeded":
        return ContextOverflowError(str(exc))
    if _gateway_model_missing(exc):
        return ModelGateError(f"模型 {model_name} 已不在 ModelGate 可用目录中，请重新选择模型")
    return exc


class ReasoningChatOpenAI(ChatOpenAI):
    """统一执行 OpenAI 协议请求编译与同轮思考字段保留的模型客户端。"""

    model_source: str = Field(default="", exclude=True)
    owned_http_client: httpx2.AsyncClient | None = Field(default=None, exclude=True)
    # 公开统一请求只包含能力开关和显式思考模式，不再透传任意厂商参数。
    supports_tools: bool = Field(default=True, exclude=True)
    reasoning_mode: Literal["off", "low", "high", "max"] = Field(exclude=True)
    record_usage: bool = Field(default=True, exclude=True)
    retry_limit: int = Field(default=0, ge=0, exclude=True)
    max_retries: int | None = Field(default=0, exclude=True)

    @asynccontextmanager
    async def _attempt_scope(self, call_id: str) -> AsyncIterator[None]:
        """在一次物理请求期间绑定 call_id，结束或取消时恢复调用方上下文。"""
        call_token = ACTIVE_MODEL_CALL_ID.set(call_id)
        log_token = CURRENT_CALL_ID.set(call_id)
        try:
            yield
        finally:
            CURRENT_CALL_ID.reset(log_token)
            ACTIVE_MODEL_CALL_ID.reset(call_token)

    @field_validator("max_retries")
    @classmethod
    def reject_sdk_retries(cls, value: int | None) -> int:
        """禁止 SDK 自行重试，确保重试只由模型层统一策略执行。"""
        if value not in (None, 0):
            raise ValueError("SDK 重试已关闭；模型重试次数由 Mentorly 配置统一控制")
        return 0

    async def aclose_owned_transport(self) -> None:
        """关闭本客户端显式持有的 HTTP 连接池；多个浅拷贝共享的是同一连接池。"""
        if self.owned_http_client is not None and not self.owned_http_client.is_closed:
            await self.owned_http_client.aclose()

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """以统一重试策略执行非流式调用；每次物理请求生成独立 X-Call-ID。"""
        policy = ModelRetryPolicy(self.retry_limit)
        for attempt_no in range(1, policy.attempts + 1):
            retry_error: Exception | None = None
            call_id = uuid4().hex
            async with self._attempt_scope(call_id):
                try:
                    result = await super()._agenerate(
                        messages, stop=stop, run_manager=run_manager, **kwargs,
                    )
                    context = _PENDING_CONTEXT.pop(call_id, None)
                    for generation in result.generations:
                        message = generation.message
                        message.response_metadata["call_id"] = call_id
                        if context is not None and isinstance(message, AIMessage):
                            message.response_metadata["model_gate_context"] = dict(context)
                        if isinstance(message, AIMessage):
                            try:
                                validate_model_response(message)
                            except Exception as exc:
                                attach_call_id(exc, call_id)
                                raise
                    return result
                except Exception as exc:
                    error = _normalize_model_error(exc, self.model_name)
                    attach_call_id(error, call_id)
                    if not policy.should_retry(error) or attempt_no >= policy.attempts:
                        policy.annotate(error, attempt_no)
                        if error is exc:
                            raise
                        raise error from exc
                    retry_error = error
                finally:
                    _PENDING_CONTEXT.pop(call_id, None)
            await policy.wait(retry=attempt_no, error=retry_error, model=self.model_name)
        raise AssertionError("模型重试循环意外结束")

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """以统一重试策略执行流式请求，仅在尚未产出有效分片时轮换连接池并重放。

        Args:
            messages: 本次请求的完整消息。
            stop: 传给供应商的停止词。
            run_manager: 框架的流式回调管理器。
            **kwargs: 框架传入的模型调用参数。

        Yields:
            保留思考字段的模型分片；已有有效产出后的断流通过异常终止，不自动重放。
        """
        policy = ModelRetryPolicy(self.retry_limit)
        for attempt_no in range(1, policy.attempts + 1):
            attempt = _StreamAttempt()
            retry_error: Exception | None = None
            # 每次实际重新发起流式请求都生成新的物理 call_id，重试不得复用。
            call_id = uuid4().hex
            async with self._attempt_scope(call_id):
                try:
                    async with aclosing(
                        self._stream_once(
                            messages,
                            attempt,
                            call_id=call_id,
                            stop=stop,
                            run_manager=run_manager,
                            **kwargs,
                        )
                    ) as stream:
                        async for chunk in stream:
                            yield chunk
                    return
                except Exception as exc:
                    error = _normalize_model_error(exc, self.model_name)
                    attach_call_id(error, call_id)
                    # 已产出任何有效分片后禁止重放，避免撤回正文或重复工具副作用。
                    if (
                        attempt.meaningful
                        or not policy.should_retry(error)
                        or attempt_no >= policy.attempts
                    ):
                        policy.annotate(error, attempt_no)
                        if error is exc:
                            raise
                        raise error from exc
                    retry_error = error
                finally:
                    _PENDING_CONTEXT.pop(call_id, None)
            await policy.wait(retry=attempt_no, error=retry_error, model=self.model_name)

    async def _stream_once(
        self,
        messages: list[BaseMessage],
        attempt: _StreamAttempt,
        *,
        call_id: str,
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """执行单次流式请求并更新本次尝试的完整性状态与物理 call_id。

        Args:
            messages: 本次请求的完整消息。
            attempt: 本次尝试独占的产出与工具参数状态。
            call_id: 本次物理 HTTP 请求的唯一标识。
            stop: 传给供应商的停止词。
            run_manager: 框架的流式回调管理器。
            **kwargs: 框架传入的模型调用参数。

        Yields:
            保留思考字段的模型分片；残缺响应通过异常终止，不提交工具调用。
        """
        try:
            async with aclosing(
                super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
            ) as stream:
                async for chunk in stream:
                    attempt.chunks += 1
                    message = chunk.message
                    thinking_len = len(extract_reasoning_text(message))
                    text_len = len(str(message.text))
                    tool_chunks = len(message.tool_call_chunks)
                    # 工具参数是增量 JSON 字符串，按调用序号分桶，等结束帧后再整体解析校验。
                    for call in message.tool_call_chunks:
                        index = call.get("index")
                        if index is not None:
                            attempt.arguments.setdefault(index, []).append(call.get("args") or "")
                    finish_reason = (chunk.generation_info or {}).get("finish_reason")
                    # 任何可见内容、工具参数、结束帧或供应商扩展内容都视为有效产出，此后失败不得重放。
                    if _has_meaningful_output(
                        message,
                        thinking_len=thinking_len,
                        text_len=text_len,
                        tool_chunks=tool_chunks,
                        finish_reason=finish_reason,
                    ):
                        attempt.meaningful = True
                    if finish_reason in _FINISH_REASONS:
                        # 仅在结束分片标注物理 call_id，避免分片合并时 response_metadata 字符串重复拼接。
                        message.response_metadata["call_id"] = call_id
                        context = _PENDING_CONTEXT.get(call_id)
                        if context is not None:
                            message.response_metadata["model_gate_context"] = dict(context)
                        if finish_reason == "length":
                            raise ModelOutputTruncatedError(
                                "模型输出达到最大长度，响应未完整结束；请缩小本次输出规模后继续"
                            )
                        # 结束帧到达意味着参数流已闭合，此时逐组拼接并确认是可解析的 JSON 对象。
                        for fragments in attempt.arguments.values():
                            raw_args = "".join(fragments)
                            if not raw_args.strip():
                                continue
                            try:
                                parsed = json.loads(raw_args)
                            except json.JSONDecodeError as exc:
                                raise ModelProtocolError("模型工具参数不是完整 JSON") from exc
                            if not isinstance(parsed, dict):
                                raise ModelProtocolError("模型工具参数必须是 JSON 对象")
                        attempt.finished = True
                    # 分片先原样交给上层，保证思考与正文的实时性；完整性校验只影响是否提交工具调用。
                    # Usage 由 ModelGate 落库，这里不再读取 usage 分片，按流协议读取到自然结束。
                    yield chunk
            if not attempt.finished:
                raise ModelConnectionError(f"模型流未收到结束标记: {self.model_name}")
        except Exception as exc:
            exc.add_note(
                f"模型流状态：chunks_received={attempt.chunks} "
                f"finish_received={attempt.finished}"
            )
            # 结束帧和工具参数已完整，收尾连接中断不应触发模型重放；用量由 ModelGate 按其实际收到的流记录。
            if attempt.finished and isinstance(
                exc, (ModelConnectionError, ModelTimeoutError, TimeoutError)
            ):
                logger.bind(phase="model").warning(
                    "模型响应已完整，收尾连接中断；保留已接收响应：{}",
                    error_reason(exc),
                )
                return
            # SDK 异常已由 ChatOpenAI 分类；仅补足框架分片计时器的标准库超时，
            # 统一转换为 ModelTimeoutError。
            error = _normalize_model_error(exc, self.model_name)
            attach_call_id(error, call_id)
            if error is exc:
                raise
            raise error from exc

    def _stamp_provider_fields(self, message: BaseMessage, raw_fields: dict[str, Any]) -> None:
        """从上游消息增量或完整对象中提取思考字段并标记模型来源标识。"""
        for key in _REASONING_FIELDS:
            if raw_fields.get(key) is not None:
                message.additional_kwargs[key] = raw_fields[key]
        if self.model_source:
            message.response_metadata["model_source"] = self.model_source

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type[Any],
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        """保留同轮思考字段与模型来源标识；Usage 由 ModelGate 负责，不在客户端解析。"""
        gen = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if gen is None:
            return None
        choices = chunk.get("choices") or []
        if choices:
            # 只搬运思考字段与来源标识，正文、工具调用仍由父类按标准协议解析。
            self._stamp_provider_fields(gen.message, choices[0].get("delta") or {})
        return gen

    def _create_chat_result(
        self,
        response: dict[str, Any] | openai.BaseModel,
        generation_info: dict[str, Any] | None = None,
    ) -> ChatResult:
        """在非流式响应解析中保留上游思考字段与模型来源标识。"""
        result = super()._create_chat_result(response, generation_info)
        # 非流式响应需要先还原成 dict 才能读到供应商私有字段；generations 与 choices 一一对应。
        raw = response if isinstance(response, dict) else response.model_dump(warnings=False)
        for choice, gen in zip(raw.get("choices") or [], result.generations, strict=True):
            self._stamp_provider_fields(gen.message, choice.get("message") or {})
        return result

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """只生成网关统一字段，并保留同轮工具续写所需的推理内容。"""
        messages = self._convert_input(input_).to_messages()
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        last_human = max(
            (index for index, message in enumerate(messages) if isinstance(message, HumanMessage)),
            default=-1,
        )
        for index, (raw, msg) in enumerate(zip(payload["messages"], messages, strict=True)):
            # SDK 会把部分系统提示改写为 developer，统一契约始终使用标准 system 角色。
            if msg.type == "system" and raw.get("role") == "developer":
                raw["role"] = "system"
            if isinstance(msg, AIMessage):
                keep_reasoning = (
                    index > last_human
                    and bool(msg.tool_calls)
                    and msg.response_metadata.get("model_source") == self.model_source
                )
                for key in _REASONING_FIELDS:
                    if keep_reasoning and key in msg.additional_kwargs:
                        raw[key] = msg.additional_kwargs[key]
                    else:
                        raw.pop(key, None)

        request: dict[str, Any] = {
            "model": payload.get("model") or self.model_name,
            "messages": payload["messages"],
            "stream": bool(payload.get("stream", False)),
        }
        # 只复制统一契约认可的会话字段；SDK 自带的 stream_options 和未知扩展不会透传。
        if self.supports_tools:
            for key in ("tools", "tool_choice"):
                if payload.get(key) is not None:
                    request[key] = payload[key]
        # 统一字段通过 SDK 的 extra_body 进入 JSON 请求体，不依赖 Chat Completions 类型声明。
        # reasoning_mode 必填且已由调用方校验，每轮始终发送前端选择的思考模式，不做本地默认省略。
        request["extra_body"] = {"reasoning": self.reasoning_mode}

        headers: dict[str, str] = {}
        if not self.record_usage:
            headers["X-Usage-Mode"] = "off"
        else:
            if run_id := ACTIVE_RUN_ID.get():
                headers["X-Run-ID"] = run_id
            headers["X-Call-ID"] = ACTIVE_MODEL_CALL_ID.get() or uuid4().hex
        request["extra_headers"] = headers
        return request

def build_model(
    runtime: ModelRuntime,
    *,
    streaming: bool,
    reasoning: Literal["off", "low", "high", "max"],
    model: str | None = None,
    record_usage: bool = True,
) -> ReasoningChatOpenAI:
    """构造持有独立连接池的模型客户端；思考模式由调用方显式传入，仅主 Agent 传 record_usage=True 记账。"""
    base_url = settings.model_gate.base_url
    http_timeout = _build_http_timeout(settings.model_gate.timeout_seconds)
    http_async_client = _build_async_http_client(base_url, http_timeout)
    target_model = (model or runtime.model).strip()
    capabilities = runtime.capabilities_for(target_model)
    return ReasoningChatOpenAI(
        model=target_model,
        api_key=runtime.api_key,
        base_url=base_url,
        timeout=http_timeout,
        http_async_client=http_async_client,
        owned_http_client=http_async_client,
        http_socket_options=(),
        stream_chunk_timeout=None,
        use_responses_api=False,
        streaming=streaming,
        model_source=runtime.source_id,
        profile={
            # profile 与工具能力均来自 ModelGate 模型目录，框架据此过滤不支持的媒体块。
            "image_inputs": capabilities.supports_images,
            "max_input_tokens": capabilities.context_window,
            "max_output_tokens": capabilities.max_output_tokens,
            "image_tool_message": False,
            "audio_inputs": False,
            "video_inputs": False,
            "pdf_inputs": False,
        },
        supports_tools=capabilities.supports_tools,
        reasoning_mode=reasoning,
        record_usage=record_usage,
        retry_limit=settings.model_gate.max_retries,
    )
