"""模型客户端初始化与 OpenAI 兼容端点的必要协议适配。"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

import httpx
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
from loguru import logger
from pydantic import Field

from app.chat.messages import REASONING_FIELDS, project_reasoning
from app.config import AppSettings, settings


@dataclass
class _ToolIndex:
    """记录单次物理请求内工具调用分片的归属，避免并行调用被错误合并。"""

    open: int | None = None
    by_id: dict[str, int] = field(default_factory=dict)
    indices: set[int] = field(default_factory=set)
    ambiguous: bool = False


# 并发 Worker 各自持有独立序号状态，不能在模型实例上保存。
_TOOL_INDEX: ContextVar[_ToolIndex | None] = ContextVar("tool_index", default=None)

# Chat Completions 流的合法结束原因：缺少结束帧必须按残缺流处理。
_FINISH_REASONS = frozenset({"stop", "tool_calls", "length", "content_filter", "function_call"})


# 模型调用和摘要共用的可重试异常；实际重试交给框架。
RETRY_ERRORS = (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
    TimeoutError,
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


class ReasoningChatOpenAI(ChatOpenAI):
    """保留同一轮工具续写所需的原始思考字段的 OpenAI 兼容客户端。"""

    total_timeout: float = Field(
        default_factory=lambda: settings.agent.llm.total_timeout,
        gt=0,
        allow_inf_nan=False,
        exclude=True,
    )
    model_source: str = Field(default="", exclude=True)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """限定单次流式请求总时长并校验结束标记与原始工具参数。"""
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
                    current.indices.add(index)
                    if call_id:
                        previous = current.by_id.get(call_id)
                        other_ids = {
                            known_id
                            for known_id, known_index in current.by_id.items()
                            if known_index == index and known_id != call_id
                        }
                        if (previous is not None and previous != index) or other_ids:
                            current.ambiguous = True
                        current.by_id[call_id] = index
                    continue

                if call_id and call_id in current.by_id:
                    raw_call["index"] = current.by_id[call_id]
                elif call_id:
                    # 缺少 index 时，只有唯一尚未绑定 ID 的显式序号才可安全归属。
                    unmatched = current.indices.difference(current.by_id.values())
                    if len(unmatched) == 1:
                        resolved = next(iter(unmatched))
                    elif not unmatched:
                        # 没有未绑定序号，说明这是一个新调用；分配未使用的序号。
                        resolved = max(current.indices, default=-1) + 1
                    else:
                        current.ambiguous = True
                        continue
                    raw_call["index"] = resolved
                    current.indices.add(resolved)
                    current.by_id[call_id] = resolved
                    current.open = resolved
                elif len(current.indices) == 1:
                    # 没有 id/index 的续片仅在本次请求只有一个调用时可安全归属。
                    resolved = next(iter(current.indices))
                    raw_call["index"] = resolved
                    current.open = resolved
                else:
                    # 多个调用可能在途，缺少 id/index 的分片无法可靠归属。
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
        """仅回传同轮工具思考，并统一使用供应商支持的 max_tokens 字段。"""
        messages = project_reasoning(self._convert_input(input_).to_messages(), self.model_source)
        # 先剥离历史思考，再让 SDK 转换图片、工具结果及正文块，以保留其标准编码。
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        # 当前支持的 Spark、DeepSeek 与 llama.cpp Chat Completions 均使用 max_tokens。
        # LangChain 新版本可能将其转换为 max_completion_tokens，这里统一恢复为供应商字段。
        limit = payload.pop("max_completion_tokens", None)
        if limit is not None:
            payload["max_tokens"] = limit
        for raw, msg in zip(payload["messages"], messages, strict=True):
            if isinstance(msg, AIMessage):
                for key in REASONING_FIELDS:
                    if key in msg.additional_kwargs:
                        raw[key] = msg.additional_kwargs[key]
        return payload


def thinking_parameters(
    provider: str,
    model_name: str,
    enable_thinking: bool,
) -> dict[str, Any]:
    """根据供应商和模型系列生成思考开关参数，不把供应商协议暴露给前端。"""
    if provider in {"spark", "deepseek"}:
        return {
            "thinking": {
                "type": "enabled" if enable_thinking else "disabled",
            }
        }

    if provider == "llamacpp":
        name = model_name.lower().replace("_", "-")
        if "qwen3" in name or "qwen-3" in name:
            # Qwen3 的 llama.cpp Jinja 模板通过 enable_thinking 控制思考模式。
            return {"chat_template_kwargs": {"enable_thinking": enable_thinking}}

        # 其他本地模板遵循 llama.cpp 的 reasoning_effort 约定；
        # none 关闭思考，其余值将思考强度交给模型模板决定。
        return {"reasoning_effort": "high" if enable_thinking else "none"}

    raise ValueError(f"不支持的模型供应商: {provider}")


def configure_model_thinking(
    model: BaseChatModel,
    cfg: AppSettings,
    *,
    enable_thinking: bool,
) -> BaseChatModel:
    """为当前请求浅拷贝模型配置，复用底层 HTTP 客户端而不修改共享实例。"""
    if not isinstance(model, ReasoningChatOpenAI):
        return model

    model_settings = cfg.agent.llm
    return model.model_copy(
        update={
            "extra_body": thinking_parameters(
                model_settings.provider,
                model_settings.model,
                enable_thinking,
            )
        }
    )


def build_chat_model(
    cfg: AppSettings | None = None,
) -> ReasoningChatOpenAI | None:
    """只按后端配置构造基础模型客户端；思考参数在每轮请求到达后再注入。"""
    config = (cfg or settings).agent.llm
    if not config.model:
        return None

    return ReasoningChatOpenAI(
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url.rstrip("/"),
        temperature=config.temperature,
        max_tokens=config.max_output_tokens,
        timeout=httpx.Timeout(config.request_timeout),
        total_timeout=config.total_timeout,
        max_retries=0,
        streaming=True,
        stream_usage=True,
        use_responses_api=False,
        stream_chunk_timeout=config.stream_chunk_timeout,
        # 基础客户端默认关闭思考，供附件规划等内部任务复用；
        # 每轮 Agent 与摘要共用 configure_model_thinking 按前端开关配置的模型。
        extra_body=thinking_parameters(config.provider, config.model, False),
        model_source=config.source_id,
    )
