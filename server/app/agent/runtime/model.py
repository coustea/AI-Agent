"""模型客户端初始化与 OpenAI 兼容端点的必要协议适配。"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import aclosing
from functools import cache
from typing import Any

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
from pydantic import Field

from app.agent.harness.context.images import image_source
from app.agent.harness.context.messages import REASONING_FIELDS
from app.core.config import AppSettings, ModelSettings
from app.core.logger import error_reason, logger


# Chat Completions 流的合法结束原因：缺少结束帧必须按残缺流处理。
_FINISH_REASONS = frozenset({"stop", "tool_calls", "length", "content_filter", "function_call"})


# 模型调用和摘要共用的可重试异常；实际重试交给框架。
RETRY_ERRORS = (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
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


def _attach_usage(exc: Exception, usage: dict[str, Any] | None) -> None:
    """安全附加已收到的用量统计到异常对象，避免 __slots__ 异常掩盖原错。"""
    if usage is None:
        return
    try:
        exc.usage_metadata = usage
    except (AttributeError, TypeError):
        pass


class ReasoningChatOpenAI(ChatOpenAI):
    """保留同一轮工具续写所需的原始思考字段的 OpenAI 兼容客户端。"""

    model_source: str = Field(default="", exclude=True)

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """以结束帧提交完整响应，统计帧到齐后主动关闭流。

        Args:
            messages: 本次请求的完整消息。
            stop: 传给供应商的停止词。
            run_manager: 框架的流式回调管理器。
            **kwargs: 框架传入的模型调用参数。

        Yields:
            保留思考字段的模型分片；残缺响应通过异常终止，不提交工具调用。
        """
        finished = False
        chunks_received = 0
        usage = None
        arguments: dict[int, list[str]] = {}
        try:
            async with aclosing(super()._astream(messages, stop=stop, run_manager=run_manager, **kwargs)) as stream:
                async for chunk in stream:
                    chunks_received += 1
                    for call in chunk.message.tool_call_chunks:
                        index = call.get("index")
                        if index is not None:
                            arguments.setdefault(index, []).append(call.get("args") or "")
                    if chunk.message.usage_metadata is not None:
                        usage = dict(chunk.message.usage_metadata)
                    finish_reason = (chunk.generation_info or {}).get("finish_reason")
                    if finish_reason in _FINISH_REASONS:
                        # 输出因 length 截断时交由上层识别为 ModelOutputTruncatedError，不误判为协议错误。
                        if finish_reason != "length":
                            for fragments in arguments.values():
                                raw_args = "".join(fragments)
                                if not raw_args.strip():
                                    continue
                                try:
                                    parsed = json.loads(raw_args)
                                except json.JSONDecodeError as exc:
                                    raise ModelProtocolError("模型工具参数不是完整 JSON") from exc
                                if not isinstance(parsed, dict):
                                    raise ModelProtocolError("模型工具参数必须是 JSON 对象")
                        finished = True
                    yield chunk
                    # usage 通常在 finish_reason 之后单独发送；两者到齐即完成，
                    # 不再等待 SDK 为复用 HTTP/1.1 连接而排空剩余响应体。
                    if finished and usage is not None:
                        break
            if not finished:
                raise ModelConnectionError(f"模型流未收到结束标记: {self.model_name}")
        except Exception as exc:
            exc.add_note(
                f"模型流状态：chunks_received={chunks_received} finish_received={finished}"
            )
            # 结束帧和工具参数已完整，缺失可选的用量帧不应触发模型重放。
            if finished and isinstance(exc, (ModelConnectionError, ModelTimeoutError, TimeoutError)):
                logger.bind(phase="model").warning(
                    "模型响应已完整，收尾连接中断；保留响应，用量按实际收到的统计记录：{}",
                    error_reason(exc),
                )
                return
            # SDK 异常已由 ChatOpenAI 分类；仅补足框架分片计时器的标准库超时。
            if isinstance(exc, TimeoutError):
                error = ModelTimeoutError(str(exc))
                _attach_usage(error, usage)
                raise error from exc
            _attach_usage(exc, usage)
            raise

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type[Any],
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        """保留同轮思考字段并标记模型来源标识。"""
        gen = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if gen is None:
            return None
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
        if choices:
            delta = choices[0].get("delta") or {}
            for key in REASONING_FIELDS:
                if delta.get(key) is not None:
                    gen.message.additional_kwargs[key] = delta[key]
            if self.model_source:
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
        """序列化已准备的消息并保留供应商推理协议字段，不再修改消息语义。"""
        messages = self._convert_input(input_).to_messages()
        # 推理范围由输入层确定，SDK 只负责图片、工具结果和正文的标准编码。
        payload = super()._get_request_payload(messages, stop=stop, **kwargs)
        for raw, msg in zip(payload["messages"], messages, strict=True):
            if isinstance(msg, AIMessage):
                for key in REASONING_FIELDS:
                    if key in msg.additional_kwargs:
                        raw[key] = msg.additional_kwargs[key]
        return payload


def thinking_parameters(
    config: ModelSettings,
    enable_thinking: bool,
) -> dict[str, Any]:
    """生成供应商的思考开关参数。"""
    provider = config.provider
    if provider == "nvidia":
        return {"chat_template_kwargs": {"enable_thinking": enable_thinking}}

    if provider == "deepseek":
        return {
            "thinking": {
                "type": "enabled" if enable_thinking else "disabled",
            }
        }

    if provider == "minimax":
        template = {"thinking_mode": "enabled" if enable_thinking else "disabled"}
        if enable_thinking:
            template["reasoning_effort"] = config.reasoning_effort
        return {"chat_template_kwargs": template}

    if provider == "llamacpp":
        name = config.model.lower().replace("_", "-")
        if "qwen3" in name or "qwen-3" in name:
            # Qwen3 的 llama.cpp Jinja 模板通过 enable_thinking 控制思考模式。
            return {"chat_template_kwargs": {"enable_thinking": enable_thinking}}

        # 其他本地模板遵循 llama.cpp 的 reasoning_effort 约定；
        # none 关闭思考，其余值将思考强度交给模型模板决定。
        return {"reasoning_effort": config.reasoning_effort if enable_thinking else "none"}

    if provider == "openai":
        return {}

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
    return model.model_copy(update={"extra_body": thinking_parameters(model_settings, enable_thinking)})


def build_chat_model(cfg: AppSettings) -> ReasoningChatOpenAI | None:
    """提取模型配置并委托 `_build_model` 获取按模型配置缓存的共享客户端。"""
    return _build_model(cfg.agent.llm)


@cache
def _build_model(config: ModelSettings) -> ReasoningChatOpenAI | None:
    """按同一等待阈值配置 HTTP 与流式分片超时，复用底层客户端。"""
    if not config.model:
        return None

    return ReasoningChatOpenAI(
        model=config.model,
        api_key=config.api_key,
        base_url=config.base_url.rstrip("/"),
        temperature=config.temperature,
        top_p=config.top_p,
        timeout=config.timeout,
        stream_chunk_timeout=config.timeout,
        max_retries=0,
        use_responses_api=False,
        max_tokens=config.max_output_tokens,
        streaming=True,
        stream_usage=True,
        # 缓存实例保持中性配置，各调用场景通过浅拷贝应用自己的思考开关。
        extra_body=thinking_parameters(config, False),
        model_source=config.source_id,
    )
