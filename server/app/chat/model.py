"""模型客户端初始化与 OpenAI 兼容端点的必要协议适配。"""

from __future__ import annotations

import asyncio
import json
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx
import openai
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI, StreamChunkTimeoutError
from loguru import logger
from pydantic import Field

from app.chat.messages import REASONING_FIELDS, project_reasoning
from app.config import AppSettings, settings


@dataclass
class _ToolIndex:
    """记录单次物理请求内工具调用分片的归属，避免并行调用被错误合并。"""

    open: int | None = None
    by_id: dict[str, int] = field(default_factory=dict)
    ambiguous: bool = False


# 并发 Worker 各自持有独立序号状态，不能在模型实例上保存。
_TOOL_INDEX: ContextVar[_ToolIndex | None] = ContextVar("tool_index", default=None)

# Chat Completions 流的合法结束原因：缺少结束帧必须按残缺流处理。
_FINISH_REASONS = frozenset({"stop", "tool_calls", "length", "content_filter", "function_call"})


class ModelOutputTruncatedError(RuntimeError):
    """模型输出达到上限，响应未完整结束。"""


class ModelProtocolError(RuntimeError):
    """模型流或工具调用协议不完整。"""


# 模型调用与摘要调用共用的可重试异常，避免 SDK、Runnable 和中间件重复重试。
# 鉴权、权限、模型不存在、上下文溢出和取消都不在此列：重试无法改变结果。
RETRY_ERRORS = (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
    TimeoutError,
    StreamChunkTimeoutError,
)


_PROXY_ENV_KEYS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
)


def _normalize_proxy_environment() -> None:
    """规范化 HTTPX 可读取的代理环境变量。

    HTTPX 使用 `socks5://` 表示 SOCKS5 代理，不识别部分客户端写入的
    `socks://` 通用协议名。这里只修正协议名，不修改主机、端口、认证信息
    或 HTTP/HTTPS 代理配置。
    """
    normalized_keys: list[str] = []
    uses_socks5 = False

    for key in _PROXY_ENV_KEYS:
        value = os.environ.get(key)
        if not value:
            continue

        try:
            parsed = urlsplit(value.strip())
        except ValueError as exc:
            raise ValueError(f"代理环境变量 {key} 不是有效的 URL") from exc

        if parsed.scheme.lower() == "socks":
            value = urlunsplit(parsed._replace(scheme="socks5"))
            os.environ[key] = value
            parsed = urlsplit(value)
            normalized_keys.append(key)

        if parsed.scheme.lower() == "socks5":
            uses_socks5 = True

    if normalized_keys:
        # 只记录变量名，不输出代理 URL，避免泄露代理认证信息。
        logger.warning(
            "检测到非标准 socks:// 代理协议，已规范化为 socks5://；环境变量：{}",
            ", ".join(normalized_keys),
        )

    if uses_socks5:
        try:
            __import__("socksio")
        except ImportError as exc:
            raise RuntimeError(
                "当前配置使用 SOCKS5 代理，但项目环境缺少 socksio。"
                "请在 server 目录执行：uv add 'httpx[socks]'"
            ) from exc


def get_model_budget(cfg: AppSettings) -> tuple[int, int]:
    """计算 Tutor 与 Worker 共用的输入与输出 Token 预算。

    Args:
        cfg: 运行配置。

    Returns:
        输入预算与输出预算，单位 Token。

    Raises:
        ValueError: 配置无法为输出预留空间。
    """
    config = cfg.agent.llm
    output_budget = config.max_output_tokens
    input_budget = min(
        cfg.agent.context.working_tokens,
        int(config.context_window * 0.95) - output_budget,
    )
    if input_budget <= 0 or output_budget <= 0:
        raise ValueError("模型输入或输出预算配置无效：context_window 不足以容纳 max_output_tokens")
    return input_budget, output_budget


def get_explorer_budget(cfg: AppSettings) -> tuple[int, int]:
    """计算 Explorer 独立的小输入与输出预算。

    Args:
        cfg: 运行配置。

    Returns:
        输入预算与输出预算，单位 Token。

    Raises:
        ValueError: 配置无法为输出预留空间。
    """
    config = cfg.agent.llm
    output_budget = min(cfg.agent.context.explorer_max_output_tokens, config.max_output_tokens)
    input_budget = min(
        cfg.agent.context.explorer_working_tokens,
        cfg.agent.context.working_tokens,
        int(config.context_window * 0.95) - output_budget,
    )
    if input_budget <= 0 or output_budget <= 0:
        raise ValueError("Explorer 预算配置无效：context_window 不足以容纳输出预算")
    return input_budget, output_budget


def validate_model_response(message: AIMessage) -> None:
    """在提交工具结果或摘要前校验模型响应是否完整结束。

    参数无法解析的调用必须在此终止：框架只有在存在合法 `tool_calls` 时才会回到模型，
    只有 `invalid_tool_calls` 的响应会直接结束图并留下一段空回答。这里抛出明确协议
    错误，让用户看到真实原因并按可重试任务处理。参数格式合法但字段不符的调用不在此
    终止，由工具参数校验返回错误回执，模型可以在同一轮修正。

    Args:
        message: 已完整聚合的模型响应。

    Raises:
        ModelOutputTruncatedError: 响应达到输出上限，内容被截断。
        ModelProtocolError: 工具调用参数无法解析。
    """
    if message.response_metadata.get("finish_reason") == "length":
        raise ModelOutputTruncatedError(
            "模型输出达到最大长度，响应未完整结束；请缩小本次输出规模后继续"
        )
    if message.invalid_tool_calls:
        raise ModelProtocolError("模型返回了无法解析的工具调用")


class ReasoningChatOpenAI(ChatOpenAI):
    """保留同一轮工具续写所需的原始思考字段的 OpenAI 兼容客户端。"""

    total_timeout: float = Field(default=300.0, gt=0, allow_inf_nan=False, exclude=True)
    use_max_tokens: bool = Field(default=False, exclude=True)
    model_source: str = Field(default="", exclude=True)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """限制每次流式请求总时长，并校验响应是否真正完整结束。

        Args:
            messages: 已准备好的模型输入。
            stop: 提供给模型的停止序列。
            run_manager: 框架传入的异步回调管理器。
            **kwargs: 原样传递的模型请求参数。

        Yields:
            原始模型分片，不执行未完成的工具参数。

        Raises:
            ModelTimeoutError: 本次请求达到总时限。
            ModelConnectionError: 流未收到合法 finish_reason。
            ModelProtocolError: 工具参数残缺或分片无法归属到唯一调用。
        """
        deadline = asyncio.timeout(self.total_timeout)
        chunks_received = 0
        finished = False
        known_usage: dict[str, Any] | None = None
        tool_arguments: dict[int, str] = {}
        tool_names: dict[int, str] = {}
        # 每次物理请求独占工具调用序号状态，并发 Worker 之间不共享。
        index_state = _ToolIndex()
        token = _TOOL_INDEX.set(index_state)
        try:
            async with deadline, aclosing(
                super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)
            ) as stream:
                async for chunk in stream:
                    chunks_received += 1
                    for call in chunk.message.tool_call_chunks:
                        index = call.get("index")
                        if index is None:
                            # 无归属的分片已由转换层标记为协议歧义，不并入其他调用。
                            continue
                        if call.get("name"):
                            tool_names[index] = call["name"]
                        fragment = call.get("args") or ""
                        tool_arguments[index] = tool_arguments.get(index, "") + fragment
                    if chunk.message.usage_metadata is not None:
                        known_usage = dict(chunk.message.usage_metadata)
                    # LangChain 官方适配器把 finish_reason 写入 generation_info。
                    finish = (chunk.generation_info or {}).get("finish_reason")
                    if finish in _FINISH_REASONS:
                        finished = True
                    yield chunk
            if not finished:
                error = ModelConnectionError(
                    f"模型流未收到合法结束标记（model={self.model_name}, chunks_received={chunks_received}）"
                )
                error.chunks_received = chunks_received
                if known_usage is not None:
                    error.usage_metadata = known_usage
                raise error
            # 调试模式下只记录协议元数据，便于定位空参数与分片丢失，不输出参数正文。
            streamed_tools = {
                index: (tool_names.get(index, "?"), len(text))
                for index, text in tool_arguments.items()
            }
            logger.debug(
                "模型流结束 model={} chunks={} tools={}",
                self.model_name, chunks_received, streamed_tools,
            )
            if index_state.ambiguous:
                # 多个并行调用同时缺少 index 与 id 时无法判断分片归属，
                # 静默合并会把参数写到错误的工具调用上并产生副作用。
                raise ModelProtocolError(
                    f"模型工具调用分片无法归属到唯一调用（model={self.model_name}, "
                    f"calls={sorted(index_state.by_id.values())}）"
                )
            for arguments in tool_arguments.values():
                # LangChain 流式解析会闭合残缺 JSON；执行前必须检查供应商原始参数。
                try:
                    parsed = json.loads(arguments)
                except json.JSONDecodeError as exc:
                    raise ModelProtocolError(
                        f"模型工具参数不是完整 JSON（{exc.msg}）"
                    ) from exc
                if not isinstance(parsed, dict):
                    raise ModelProtocolError("模型工具参数必须是完整 JSON 对象")
        except TimeoutError as exc:
            if not deadline.expired():
                raise
            error = ModelTimeoutError(
                f"模型请求达到总时限 {self.total_timeout:g}s "
                f"(model={self.model_name}, chunks_received={chunks_received})"
            )
            error.chunks_received = chunks_received
            if known_usage is not None:
                error.usage_metadata = known_usage
            raise error from exc
        except Exception as exc:
            if known_usage is not None:
                exc.usage_metadata = known_usage
            raise
        finally:
            _TOOL_INDEX.reset(token)

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type[Any],
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        """保留 `delta.reasoning_content`，并按 id 或唯一在途调用补齐缺失的工具序号。

        部分供应商只在首帧给出 index，后续参数分片不带 index。缺失序号的分片若被整帧
        丢弃会聚合出空参数，因此按以下顺序归属：调用 id → 唯一在途调用 → 标记歧义。
        """
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
        if choices:
            delta = choices[0].get("delta") or {}
            current = _TOOL_INDEX.get(None)
            for raw_call in delta.get("tool_calls") or ():
                # SDK 的 model_dump 会显式带上 `index: None`，必须按缺失处理。
                index = raw_call.get("index")
                call_id = raw_call.get("id")
                if current is None:
                    continue
                if index is not None:
                    current.open = index
                    if call_id:
                        current.by_id[call_id] = index
                    continue
                if call_id and call_id in current.by_id:
                    raw_call["index"] = current.by_id[call_id]
                elif call_id:
                    # 首帧只带新 id：沿用最近序号并登记，后续分片按 id 归属。
                    raw_call["index"] = current.open if current.open is not None else 0
                    current.by_id[call_id] = raw_call["index"]
                elif len(current.by_id) <= 1 and current.open is not None:
                    raw_call["index"] = current.open
                else:
                    # 多个调用并行且分片既无 index 也无 id，不能猜归属。
                    current.ambiguous = True
        gen = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if gen is None:
            return None
        if choices:
            delta = choices[0].get("delta") or {}
            for key in REASONING_FIELDS:
                if delta.get(key) is not None:
                    gen.message.additional_kwargs[key] = delta[key]
            if choices[0].get("finish_reason"):
                gen.message.response_metadata["model_source"] = self.model_source
        return gen

    def _create_chat_result(
        self,
        response: dict[str, Any] | openai.BaseModel,
        generation_info: dict[str, Any] | None = None,
    ) -> ChatResult:
        """在非流式响应解析中保留 `message.reasoning_content` / `message.reasoning`。"""
        result = super()._create_chat_result(response, generation_info)
        raw = response if isinstance(response, dict) else response.model_dump(warnings=False)
        for choice, gen in zip(raw.get("choices") or [], result.generations, strict=True):
            msg = choice.get("message") or {}
            for key in REASONING_FIELDS:
                if msg.get(key) is not None:
                    gen.message.additional_kwargs[key] = msg[key]
            gen.message.response_metadata["model_source"] = self.model_source
        return result

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """仅回传同轮工具思考，并使用配置中选定的输出字段。"""
        messages = project_reasoning(self._convert_input(input_).to_messages(), self.model_source)
        # 先剥离历史思考，再让 SDK 转换图片、工具结果及正文块，以保留其标准编码。
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        # SDK 会重命名输出参数；最终请求按端点配置统一纠正，只保留一个预算字段。
        limit = payload.pop("max_completion_tokens", payload.pop("max_tokens", None))
        if limit is not None:
            payload["max_tokens" if self.use_max_tokens else "max_completion_tokens"] = limit
        for raw, msg in zip(payload["messages"], messages, strict=True):
            if isinstance(msg, AIMessage):
                for key in REASONING_FIELDS:
                    if key in msg.additional_kwargs:
                        raw[key] = msg.additional_kwargs[key]
        return payload


async def prepare_model_request(
    request: ModelRequest, handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    *, max_output_tokens: int,
) -> ModelResponse:
    """约束本次输出并在工具执行前校验响应协议完整性。

    Args:
        request: 即将发送的模型请求。
        handler: 下游模型调用入口。
        max_output_tokens: 当前 Agent 的输出上限。

    Returns:
        通过协议校验的模型响应。

    Raises:
        ModelOutputTruncatedError: 响应达到输出上限，内容被截断。
        ModelProtocolError: 工具调用参数无法解析。
    """
    response = await handler(request.override(model_settings={
        **request.model_settings,
        "max_tokens": min(max_output_tokens, request.model_settings.get("max_tokens", max_output_tokens)),
    }))
    for message in response.result:
        if isinstance(message, AIMessage):
            validate_model_response(message)
    return response


def build_chat_model(
    cfg: AppSettings | None = None,
    *,
    enable_thinking: bool = False,
) -> ReasoningChatOpenAI | None:
    """按 agent.llm 配置构造客户端，并合并本轮思考的额外参数。

    Args:
        cfg: 应用配置，省略时使用全局配置。
        enable_thinking: 是否开启模型思考。

    Returns:
        模型客户端；凭据或模型地址未配置时返回 None。
    """
    config = (cfg or settings).agent.llm
    if not config.model:
        return None

    # ChatOpenAI 初始化内部 HTTPX 客户端时会读取代理环境变量，必须先规范化。
    _normalize_proxy_environment()

    # 每次构造独立的参数字典，开启思考只覆盖同名顶层键。
    extra_body = {**config.extra_body, **(config.thinking_extra_body if enable_thinking else {})}
    return ReasoningChatOpenAI(
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url.rstrip("/"),
        max_tokens=config.max_output_tokens,
        timeout=httpx.Timeout(connect=config.connect_timeout, read=config.read_timeout,
                              write=config.read_timeout, pool=config.connect_timeout),
        total_timeout=config.timeout,
        max_retries=0,
        streaming=True,
        stream_usage=config.stream_usage,
        use_responses_api=False,
        stream_chunk_timeout=config.stream_chunk_timeout,
        extra_body=extra_body or None,
        use_max_tokens=config.max_tokens is not None,
        model_source=config.source_id,
        profile={"max_input_tokens": config.context_window},
    )
