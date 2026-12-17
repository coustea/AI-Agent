"""模型客户端初始化与 OpenAI 兼容端点的必要协议适配。"""

from __future__ import annotations

import asyncio
import contextlib
import email.utils
import json
import math
import random
import time
import urllib.request
from collections.abc import AsyncIterator, Callable
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass, field, replace
from datetime import timezone
from typing import Any
from uuid import uuid4

import httpx2
import openai
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI
from pydantic import Field, field_validator

from app.agent.harness.context.images import image_source
from app.agent.harness.context.messages import (
    REASONING_FIELDS,
    extract_message_text,
    extract_reasoning_text,
)
from app.agent.runtime.model_gate import ACTIVE_MODEL_CALL_ID, ACTIVE_RUN_ID, ModelSpec
from app.core.async_utils import await_uninterruptible
from app.core.config import AppSettings, BaseModelEndpointSettings, ModelSettings
from app.core.logger import error_reason, logger


@dataclass
class ModelStreamState:
    """记录单次物理模型流式调用的实时分片进度，供可观测看门狗读取。"""

    started_at: float = field(default_factory=time.monotonic)
    first_chunk_at: float | None = None
    last_chunk_at: float | None = None
    chunks: int = 0
    thinking_chars: int = 0
    text_chars: int = 0
    tool_chunks: int = 0
    stage: str = "等待首包"
    retries: int = 0
    last_retry_at: float | None = None

    def record_chunk(
        self,
        *,
        thinking: int,
        text: int,
        tool_calls: int,
        now: float,
    ) -> None:
        """原地更新分片计数、字符量与当前阶段。"""
        # 首个分片时间仅记录一次，用于计算 TTFT。
        if self.first_chunk_at is None:
            self.first_chunk_at = now
        self.last_chunk_at = now
        self.chunks += 1
        # 同一分片可能同时含思考与正文，按字段分别累计；阶段取最后出现的非空内容类型。
        if thinking > 0:
            self.thinking_chars += thinking
            self.stage = "深度思考"
        if text > 0:
            self.text_chars += text
            self.stage = "输出正文"
        if tool_calls > 0:
            self.tool_chunks += tool_calls
            self.stage = "接收工具参数"

    def record_retry(self, now: float) -> None:
        """记录一次流式请求重试时间，供静默提示与心跳展示当前重试状态。"""
        self.retries += 1
        self.last_retry_at = now


ACTIVE_MODEL_STREAM: ContextVar[ModelStreamState | None] = ContextVar(
    "active_model_stream", default=None,
)
MODEL_RETRY_OBSERVER: ContextVar[Callable[[int, int], None] | None] = ContextVar(
    "model_retry_observer", default=None,
)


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


def _proxy_snapshot() -> tuple[tuple[str, str], ...]:
    """读取当前环境变量与系统代理快照，用于识别代理开关或端口变更。"""
    try:
        return tuple(sorted(urllib.request.getproxies().items()))
    except Exception:
        return ()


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
    """校验 ModelGate 回显的 X-Run-ID/X-Call-ID 与请求一致，缺失或不一致立即终止。"""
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


@dataclass
class _TransportLease:
    """跟踪单个异步 HTTP 客户端的在途借用数，退役且无在途流时安全关闭。"""

    client: httpx2.AsyncClient
    proxies: tuple[tuple[str, str], ...]
    in_flight: int = 0
    retired: bool = False


class _AsyncTransportManager:
    """管理模型客户端底层连接池：自动感知系统代理变更、连接故障后轮换并安全回收旧池。"""

    def __init__(
        self,
        *,
        base_url: str,
        timeout: httpx2.Timeout,
        client: httpx2.AsyncClient,
    ) -> None:
        """绑定初始异步 HTTP 客户端并记录构造时的代理快照。"""
        self._base_url = base_url
        self._timeout = timeout
        self._current = _TransportLease(client=client, proxies=_proxy_snapshot())

    def _swap_client(
        self,
        root_async_client: Any,
        *,
        reason: str,
        proxies: tuple[tuple[str, str], ...] | None = None,
    ) -> _TransportLease:
        """退役当前客户端并切换到全新连接池，重新读取实时系统/环境代理配置。"""
        previous = self._current
        previous.retired = True
        snapshot = _proxy_snapshot() if proxies is None else proxies
        fresh = _build_async_http_client(self._base_url, self._timeout)
        self._current = _TransportLease(client=fresh, proxies=snapshot)
        if root_async_client is not None:
            root_async_client._client = fresh
        logger.bind(phase="model").info(
            "已重建模型 HTTP 连接池 · reason={} proxies={}",
            reason,
            len(snapshot),
        )
        return previous

    async def _close_quietly(self, client: httpx2.AsyncClient) -> None:
        """在取消屏蔽作用域内静默关闭已退役客户端，避免泄漏套接字或打断上层取消。"""
        if client.is_closed:
            return
        with contextlib.suppress(Exception):
            await await_uninterruptible(client.aclose())

    async def acquire(self, root_async_client: Any) -> _TransportLease:
        """发起请求前检查代理配置是否变化，必要时先轮换连接池再登记在途借用。"""
        stale: _TransportLease | None = None
        proxies = _proxy_snapshot()
        if proxies != self._current.proxies:
            stale = self._swap_client(root_async_client, reason="proxy_changed", proxies=proxies)
        lease = self._current
        lease.in_flight += 1
        if stale is not None and stale.in_flight == 0:
            await self._close_quietly(stale.client)
        return lease

    async def release(self, lease: _TransportLease) -> None:
        """归还一次在途借用；若客户端已退役且无其他在途流，则立即关闭释放套接字。"""
        lease.in_flight = max(0, lease.in_flight - 1)
        if lease.retired and lease.in_flight == 0:
            await self._close_quietly(lease.client)

    def rotate_on_failure(
        self,
        lease: _TransportLease,
        error: BaseException,
        root_async_client: Any,
    ) -> None:
        """仅在传输层故障时轮换到全新连接池；同一代并发失败仅重建一次防止惊群。"""
        if self._current is lease and isinstance(error, _TRANSPORT_ERRORS):
            self._swap_client(root_async_client, reason="transport_error")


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
        observer = MODEL_RETRY_OBSERVER.get()
        if observer is not None:
            observer(retry + 1, self.attempts)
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
        if call["name"] == "review":
            # 工具参数本身会进入历史，在写入图状态前检查原件引用。
            try:
                image_source(call["args"].get("image_url"))
            except ValueError as exc:
                raise ModelProtocolError(str(exc)) from exc


def attach_call_id(exc: BaseException, call_id: str | None) -> None:
    """把本次物理模型请求的 call_id 附加到异常，供上层 Usage 事件精确关联。"""
    if not call_id:
        return
    try:
        exc.call_id = call_id
    except (AttributeError, TypeError):
        pass


class ReasoningChatOpenAI(ChatOpenAI):
    """统一执行跨厂商 Wire 协议编译与同轮思考字段保留的 OpenAI 兼容客户端。"""

    model_source: str = Field(default="", exclude=True)
    endpoint_config: BaseModelEndpointSettings | None = Field(default=None, exclude=True)
    transport_manager: _AsyncTransportManager | None = Field(default=None, exclude=True)
    enable_thinking: bool = Field(default=False, exclude=True)
    # 是否支持 thinking 由 ModelGate ModelSpec 决定；不支持时不能向前端协议发送
    # reasoning_effort，包括表示关闭的 "none"（网关会严格拒绝不支持的参数）。
    supports_thinking: bool = Field(default=True, exclude=True)
    retry_limit: int = Field(default=0, ge=0, exclude=True)
    max_retries: int | None = Field(default=0, exclude=True)

    @asynccontextmanager
    async def _use_transport(self) -> AsyncIterator[_TransportLease | None]:
        """为单次物理模型尝试借用异步传输层，并在离开作用域时安全归还与回收。"""
        manager = self.transport_manager
        if manager is None:
            yield None
            return
        lease = await manager.acquire(self.root_async_client)
        try:
            yield lease
        finally:
            await manager.release(lease)

    @field_validator("max_retries")
    @classmethod
    def reject_sdk_retries(cls, value: int | None) -> int:
        """禁止 SDK 自行重试，确保重试只由模型层统一策略执行。"""
        if value not in (None, 0):
            raise ValueError("SDK 重试已关闭；模型重试次数由 agent.llm.max_retries 统一控制")
        return 0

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
            call_token = ACTIVE_MODEL_CALL_ID.set(call_id)
            try:
                async with self._use_transport() as lease:
                    try:
                        result = await super()._agenerate(
                            messages, stop=stop, run_manager=run_manager, **kwargs,
                        )
                    except Exception as exc:
                        error = exc if not isinstance(exc, TimeoutError) else ModelTimeoutError(str(exc))
                        attach_call_id(error, call_id)
                        if not policy.should_retry(error) or attempt_no >= policy.attempts:
                            policy.annotate(error, attempt_no)
                            if error is exc:
                                raise
                            raise error from exc
                        if lease is not None and self.transport_manager is not None:
                            self.transport_manager.rotate_on_failure(
                                lease, error, self.root_async_client,
                            )
                        retry_error = error
                    else:
                        # 非流式结果在路径外统一标注本次物理请求 call_id，供 Usage 事件关联。
                        for generation in result.generations:
                            generation.message.response_metadata["call_id"] = call_id
                        return result
            finally:
                ACTIVE_MODEL_CALL_ID.reset(call_token)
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
        # 看门狗状态由 trace 中间件注入；独立调用模型时该 ContextVar 为空，跳过细粒度统计。
        stream_state = ACTIVE_MODEL_STREAM.get()
        for attempt_no in range(1, policy.attempts + 1):
            attempt = _StreamAttempt()
            retry_error: Exception | None = None
            # 每次实际重新发起流式请求都生成新的物理 call_id，重试不得复用。
            call_id = uuid4().hex
            call_token = ACTIVE_MODEL_CALL_ID.set(call_id)
            try:
                async with self._use_transport() as lease:
                    try:
                        async with aclosing(
                            self._stream_once(
                                messages,
                                attempt,
                                stream_state,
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
                        # 已产出任何有效分片后禁止重放，避免撤回正文或重复工具副作用。
                        attach_call_id(exc, call_id)
                        if (
                            attempt.meaningful
                            or not policy.should_retry(exc)
                            or attempt_no >= policy.attempts
                        ):
                            policy.annotate(exc, attempt_no)
                            raise
                        if lease is not None and self.transport_manager is not None:
                            self.transport_manager.rotate_on_failure(
                                lease, exc, self.root_async_client,
                            )
                        retry_error = exc
            finally:
                ACTIVE_MODEL_CALL_ID.reset(call_token)
            if stream_state is not None:
                stream_state.record_retry(time.monotonic())
            await policy.wait(retry=attempt_no, error=retry_error, model=self.model_name)

    async def _stream_once(
        self,
        messages: list[BaseMessage],
        attempt: _StreamAttempt,
        stream_state: ModelStreamState | None,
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
            stream_state: trace 中间件注入的共享流式进度状态。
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
                    text_len = len(extract_message_text(message.content))
                    tool_chunks = len(message.tool_call_chunks)
                    # 每收到一个分片就刷新阶段与字符量，长流期间心跳日志可直接读取这些指标。
                    if stream_state is not None:
                        stream_state.record_chunk(
                            thinking=thinking_len,
                            text=text_len,
                            tool_calls=tool_chunks,
                            now=time.monotonic(),
                        )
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
                        # 输出因 length 截断时交由上层识别为 ModelOutputTruncatedError，不误判为协议错误。
                        if finish_reason != "length":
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
            # 异常附加流状态快照：区分“首包未到”“思考中途卡住”“工具参数收了一半”等场景。
            if stream_state is not None:
                idle_s = time.monotonic() - max(
                    stream_state.last_chunk_at or stream_state.started_at,
                    stream_state.last_retry_at or stream_state.started_at,
                )
                exc.add_note(
                    f"模型流状态：stage={stream_state.stage} chunks={stream_state.chunks} "
                    f"thinking={stream_state.thinking_chars} text={stream_state.text_chars} "
                    f"tool_chunks={stream_state.tool_chunks} idle={idle_s:.1f}s "
                    f"finish_received={attempt.finished} retries={stream_state.retries}"
                )
            else:
                exc.add_note(
                    f"模型流状态：chunks_received={attempt.chunks} "
                    f"finish_received={attempt.finished}"
                )
            # 结束帧和工具参数已完整，缺失可选的用量帧不应触发模型重放。
            if attempt.finished and isinstance(
                exc, (ModelConnectionError, ModelTimeoutError, TimeoutError)
            ):
                logger.bind(phase="model").warning(
                    "模型响应已完整，收尾连接中断；保留响应，用量按实际收到的统计记录：{}",
                    error_reason(exc),
                )
                return
            # SDK 异常已由 ChatOpenAI 分类；仅补足框架分片计时器的标准库超时，
            # 统一转换为 ModelTimeoutError。
            if isinstance(exc, TimeoutError):
                error = ModelTimeoutError(str(exc))
                attach_call_id(error, call_id)
                raise error from exc
            attach_call_id(exc, call_id)
            raise

    def _stamp_provider_fields(self, message: BaseMessage, raw_fields: dict[str, Any]) -> None:
        """从上游消息增量或完整对象中提取思考字段并标记模型来源标识。"""
        for key in REASONING_FIELDS:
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
        # 不同兼容端点可能把 choices 放在顶层或 chunk 包装层，两种形态都兼容。
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
        if choices:
            # 只搬运思考字段与来源标识，正文、工具调用仍由父类按标准协议解析。
            self._stamp_provider_fields(gen.message, choices[0].get("delta") or {})
        return gen

    def _create_chat_result(
        self,
        response: dict[str, Any] | openai.BaseModel,
        generation_info: dict[str, Any] | None = None,
    ) -> ChatResult:
        """在非流式响应解析中保留 `message.reasoning_content` / `message.reasoning`。"""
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
        """序列化消息、补回同轮推理字段，并按目标厂商协议单点编译最终请求载荷。"""
        messages = self._convert_input(input_).to_messages()
        # 推理范围由输入层确定，SDK 只负责图片、工具结果和正文的标准编码。
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        # 父类序列化会丢弃私有推理字段，且会对所有 ^o\d 模型名强制改写 system->developer。
        for raw, msg in zip(payload["messages"], messages, strict=True):
            if msg.type == "system" and raw.get("role") == "developer":
                raw["role"] = "system"
            if isinstance(msg, AIMessage):
                for key in REASONING_FIELDS:
                    if key in msg.additional_kwargs:
                        raw[key] = msg.additional_kwargs[key]
        if self.endpoint_config is not None:
            config = self.endpoint_config
            payload["extra_body"] = {**config.extra_body, **(payload.get("extra_body") or {})}
            for key in ("temperature", "top_p"):
                value = getattr(config, key)
                if value is not None:
                    payload.setdefault(key, value)
            if self.supports_thinking:
                # 思考开关统一映射为 reasoning_effort：关闭显式发 none，开启沿用配置强度。
                if not self.enable_thinking:
                    payload["reasoning_effort"] = "none"
                elif config.reasoning_effort is not None:
                    payload.setdefault("reasoning_effort", config.reasoning_effort)
            else:
                # 不支持思考的模型不能收到 reasoning_effort（包括 none）。
                payload.pop("reasoning_effort", None)
        # 真实 HTTP Header：X-Run-ID 关联整轮运行，X-Call-ID 唯一标识本次物理模型请求。
        headers = dict(payload.get("extra_headers") or {})
        if run_id := ACTIVE_RUN_ID.get():
            headers["X-Run-ID"] = run_id
        headers["X-Call-ID"] = ACTIVE_MODEL_CALL_ID.get() or uuid4().hex
        payload["extra_headers"] = headers
        return payload


_CLIENT_CACHE: dict[tuple[str, bool, bool, int], ReasoningChatOpenAI] = {}


def clear_model_client_cache() -> None:
    """清空共享模型客户端缓存，供测试隔离与热重载清理使用。"""
    _CLIENT_CACHE.clear()


async def close_model_clients() -> None:
    """关闭并清空全部缓存的模型底层 HTTP 客户端，供应用退出时释放连接池。"""
    clients = list(_CLIENT_CACHE.values())
    _CLIENT_CACHE.clear()
    for client in clients:
        root_async = getattr(client, "root_async_client", None)
        if root_async is not None:
            with contextlib.suppress(Exception):
                await root_async.close()
        root_sync = getattr(client, "root_client", None)
        if root_sync is not None:
            with contextlib.suppress(Exception):
                root_sync.close()


def configure_model_thinking(
    model: BaseChatModel,
    *,
    enable_thinking: bool,
) -> BaseChatModel:
    """为当前请求浅拷贝模型实例并原子切换思考开关，复用底层 HTTP 客户端连接池。"""
    if not isinstance(model, ReasoningChatOpenAI):
        return model
    return model.model_copy(update={"enable_thinking": enable_thinking})


def configure_model_spec(model: BaseChatModel, spec: ModelSpec) -> BaseChatModel:
    """把 ModelGate 规格写入模型画像，供框架多模态适配与上下文判断复用。"""
    if not isinstance(model, ReasoningChatOpenAI):
        return model
    profile = dict(model.profile or {})
    updated = {
        **profile,
        "image_inputs": spec.supports_vision,
        "context_window": spec.context_window,
    }
    updated.setdefault("image_tool_message", False)
    updates: dict[str, Any] = {}
    if updated != profile:
        updates["profile"] = updated
    if model.supports_thinking != spec.thinking_supported:
        updates["supports_thinking"] = spec.thinking_supported
    if not updates:
        return model
    # 最大输出 Token 由 ModelGate 统一改写请求，客户端不重复注入 max_tokens。
    return model.model_copy(update=updates)


def _build_endpoint_client(
    config: BaseModelEndpointSettings,
    *,
    connection: ModelSettings,
    retry_limit: int,
    streaming: bool,
    enable_thinking: bool,
) -> ReasoningChatOpenAI | None:
    """按端点全量参数与统一重试次数缓存并构建 ReasoningChatOpenAI 客户端。"""
    if not config.model:
        return None

    cache_id = (json.dumps([connection.base_url, connection.api_key, asdict(config)], sort_keys=True),
                streaming, enable_thinking, retry_limit)
    if (cached := _CLIENT_CACHE.get(cache_id)) is not None:
        return cached

    base_url = connection.base_url.rstrip("/")
    http_timeout = _build_http_timeout(config.timeout)
    http_async_client = _build_async_http_client(base_url, http_timeout)
    transport_manager = _AsyncTransportManager(
        base_url=base_url,
        timeout=http_timeout,
        client=http_async_client,
    )
    # 主模型流式调用关闭框架分片计时器（由 httpx 字节级 timeout 统一守卫，兼容 SSE 保活帧）；
    # 显式传入 http_async_client 与 http_socket_options=() 绕开 langchain_openai 全局 lru_cache
    # 及自定义 transport 对代理自动检测的遮蔽，由 transport_manager 统一管理代理变化与故障轮换。
    client = ReasoningChatOpenAI(
        model=config.model,
        api_key=connection.api_key,
        base_url=base_url,
        temperature=config.temperature,
        top_p=config.top_p,
        seed=config.seed,
        timeout=http_timeout,
        http_async_client=http_async_client,
        http_socket_options=(),
        stream_chunk_timeout=None,
        use_responses_api=False,
        streaming=streaming,
        # stream_options.include_usage 由 ModelGate 按模型协议统一注入，客户端不重复设置。
        model_source=connection.source_id,
        endpoint_config=config,
        transport_manager=transport_manager,
        enable_thinking=enable_thinking,
        retry_limit=retry_limit,
    )
    _CLIENT_CACHE[cache_id] = client
    return client


def build_chat_model(cfg: AppSettings) -> ReasoningChatOpenAI | None:
    """构造主对话与摘要共享的流式模型客户端（默认关闭思考，按轮次浅拷贝切换）。"""
    return _build_endpoint_client(
        cfg.agent.llm,
        connection=cfg.agent.llm,
        retry_limit=cfg.agent.llm.max_retries,
        streaming=True,
        enable_thinking=False,
    )


def build_chat_model_for(cfg: AppSettings, model: str) -> ReasoningChatOpenAI | None:
    """为 /api/v1/models/select 的当前模型构造独立客户端，不改变全局默认配置。"""
    endpoint = replace(cfg.agent.llm, model=model)
    return _build_endpoint_client(
        endpoint,
        connection=endpoint,
        retry_limit=endpoint.max_retries,
        streaming=True,
        enable_thinking=False,
    )


def build_vision_model(cfg: AppSettings) -> ReasoningChatOpenAI | None:
    """构造视觉审核共享的非流式模型客户端，沿用统一协议适配与 LLM 重试策略。"""
    vision = cfg.agent.vision
    return _build_endpoint_client(
        vision,
        connection=cfg.agent.llm,
        retry_limit=cfg.agent.llm.max_retries,
        streaming=False,
        enable_thinking=vision.enable_thinking,
    )
