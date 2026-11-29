"""模型客户端初始化与 OpenAI 兼容端点的必要协议适配。"""

from __future__ import annotations

from typing import Any

import openai
from langchain_core.exceptions import (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
)
from langchain_core.language_models import LanguageModelInput
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_openai import ChatOpenAI

from app.chat.messages import extract_reasoning_text
from app.config import AppSettings, settings

# 模型调用与摘要调用共用的可重试异常，避免 SDK、Runnable 和中间件重复重试。
RETRY_ERRORS = (
    ModelAPIError,
    ModelConnectionError,
    ModelRateLimitError,
    ModelTimeoutError,
    TimeoutError,
)


class ReasoningChatOpenAI(ChatOpenAI):
    """补齐 OpenAI 兼容端点思考流提取与同轮 `reasoning_content` 回传的 `ChatOpenAI` 子类。"""

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type[Any],
        base_generation_info: dict[str, Any] | None,
    ) -> ChatGenerationChunk | None:
        """在流式分片解析中保留 `delta.reasoning_content` / `delta.reasoning`。"""
        gen = super()._convert_chunk_to_generation_chunk(
            chunk, default_chunk_class, base_generation_info
        )
        if gen is None:
            return None
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or []
        if choices:
            delta = choices[0].get("delta") or {}
            # 将供应商扩展字段放回消息附加信息，后续仍由原有消息流统一提取和展示。
            rc = delta.get("reasoning_content") or delta.get("reasoning")
            if isinstance(rc, str) and rc:
                gen.message.additional_kwargs["reasoning_content"] = rc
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
            rc = msg.get("reasoning_content") or msg.get("reasoning")
            if isinstance(rc, str) and rc:
                gen.message.additional_kwargs["reasoning_content"] = rc
        return result

    def _get_request_payload(
        self,
        input_: LanguageModelInput,
        *,
        stop: list[str] | None = None,
        **kwargs: Any,
    ) -> dict[str, Any]:
        """为本轮最后一条 `HumanMessage` 之后的 `AIMessage` 回传 `reasoning_content`，兼容 DeepSeek/Spark 同轮工具调用。"""
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        raw_msgs = payload.get("messages")
        if not isinstance(raw_msgs, list):
            raise TypeError("模型请求缺少 messages 数组")
        lc_msgs = self._convert_input(input_).to_messages()
        if len(raw_msgs) != len(lc_msgs):
            raise ValueError("模型请求消息与原生消息数量不一致")
        last_human = max(
            (
                i
                for i, m in enumerate(lc_msgs)
                if isinstance(m, HumanMessage)
                and m.additional_kwargs.get("lc_source") != "summarization"
            ),
            default=-1,
        )
        # 只回传当前问题之后的推理内容，满足同轮工具协议，同时避免重新发送历史思考。
        for idx in range(last_human + 1, len(lc_msgs)):
            msg = lc_msgs[idx]
            if isinstance(msg, AIMessage):
                rc = extract_reasoning_text(msg)
                if rc:
                    raw_msgs[idx]["reasoning_content"] = rc
        return payload


def build_chat_model(
    cfg: AppSettings | None = None,
    *,
    enable_thinking: bool = False,
) -> ReasoningChatOpenAI | None:
    """按配置与供应商协议构造固定思考开关的模型客户端。

    Args:
        cfg: 应用配置，省略时使用全局配置。
        enable_thinking: 是否开启模型思考。

    Returns:
        模型客户端；凭据或模型地址未配置时返回 None。
    """
    config = (cfg or settings).text_model
    configured = (bool(config.api_key), bool(config.base_url), bool(config.model_name))
    if not any(configured):
        return None
    if not all(configured):
        raise ValueError("models.text 必须完整配置 api_key、base_url 和 model_name")
    extra_body: dict[str, Any] | None = None
    reasoning_effort: str | None = None
    provider = config.provider.strip().lower()
    # 各供应商开关协议不同，直接填写对应请求参数，不额外构建模型适配层。
    if provider in {"spark", "deepseek"}:
        extra_body = {"thinking": {"type": "enabled" if enable_thinking else "disabled"}}
    elif provider == "llamacpp":
        extra_body = {"chat_template_kwargs": {"enable_thinking": enable_thinking}}
        if not enable_thinking:
            reasoning_effort = "none"
    return ReasoningChatOpenAI(
        model=config.model_name,
        api_key=config.api_key,
        base_url=config.base_url.rstrip("/"),
        max_tokens=config.max_output_tokens,
        timeout=config.timeout,
        max_retries=0,
        streaming=True,
        stream_usage=True,
        stream_chunk_timeout=min(config.timeout, 120.0),
        extra_body=extra_body,
        reasoning_effort=reasoning_effort,
        profile={"max_input_tokens": config.context_window},
    )
