"""标准 OpenAI 协议模型客户端：按 models.json 注册表构造模型客户端。"""

from __future__ import annotations

from typing import Any, Literal

from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_openai import ChatOpenAI

from app.config import models
from app.config.config import AppSettings
from app.config.models import ModelSpec

ReasoningInput = Literal["off", "low", "high", "max"]
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})


class ModelError(RuntimeError):
    """模型配置缺失、服务端不可用或目标模型不存在。"""


def resolve_model(model_id: str) -> ModelSpec:
    """按模型 ID 从注册表取模型规格，缺失时抛出 ModelError。"""
    spec = models.REGISTRY.get(model_id)
    # 配置引用了不存在的模型时直接报错，不做猜测性回退。
    if spec is None:
        raise ModelError(f"模型目录中不存在模型：{model_id}")
    return spec


def resolve_user_model(selected: str | None, default_model: str) -> ModelSpec:
    """解析用户当前使用的模型：有效的用户选择优先，否则使用配置主模型。"""
    spec = models.REGISTRY.get(selected or "")
    # 已保存的选择可能被移出目录，此时回落到 config.yaml 指定的主模型。
    return spec if spec is not None else resolve_model(default_model)


def validate_model_config(cfg: AppSettings) -> None:
    """启动时校验配置的主模型与视觉模型均存在，且视觉模型支持图片输入。"""
    resolve_model(cfg.agent.model)
    vision = resolve_model(cfg.agent.vision.model)
    # 视觉模型必须声明 image 输入，否则 review 工具在运行期才失败。
    if not vision.vision:
        raise ModelError(f"视觉模型 {vision.id} 未开启图像输入能力")


def extract_reasoning_text(message: BaseMessage) -> str:
    """从消息扩展字段或思考内容块中提取思考文本。"""
    value = message.additional_kwargs.get("reasoning_content")
    if isinstance(value, str) and value:
        return value
    if isinstance(message.content, list):
        parts = [
            text
            for block in message.content
            if isinstance(block, dict)
            and block.get("type") in _REASONING_BLOCK_TYPES
            and isinstance((text := block.get("thinking") or block.get("reasoning") or block.get("text")), str)
            and text
        ]
        return "".join(parts)
    return ""


def _response_reasoning(message: dict[str, Any]) -> str:
    """读取上游 Chat Completions 响应中的思考字段。"""
    for key in ("reasoning_content", "reasoning"):
        value = message.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def _normalize_content(content: Any, *, allow_multimodal: bool) -> Any:
    """把纯文本块数组归一化为纯字符串，并剔除多模态块中的 LangChain 私有 id。"""
    if not isinstance(content, list):
        return content
    has_media = allow_multimodal and any(
        isinstance(part, dict) and part.get("type") != "text" for part in content
    )
    if not has_media:
        return "".join(
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        )
    return [
        {k: v for k, v in part.items() if k != "id"}
        for part in content
        if isinstance(part, dict)
    ]


class ReasoningChatOpenAI(ChatOpenAI):
    """通用 OpenAI 协议适配器：在原生 ChatOpenAI 上补充 reasoning_content 读写与标准消息归一化。"""

    def _create_chat_result(self, response: Any, generation_info: dict[str, Any] | None = None) -> Any:
        """保留非流式响应中的 reasoning_content 字段。"""
        result = super()._create_chat_result(response, generation_info)
        data = response if isinstance(response, dict) else response.model_dump()
        choices = data.get("choices") if isinstance(data, dict) else None
        if not isinstance(choices, list):
            return result
        for choice, gen in zip(choices, result.generations):
            message = choice.get("message") if isinstance(choice, dict) else None
            reasoning = _response_reasoning(message) if isinstance(message, dict) else ""
            if reasoning and isinstance(gen.message, AIMessage):
                gen.message.additional_kwargs["reasoning_content"] = reasoning
        return result

    def _convert_chunk_to_generation_chunk(
        self,
        chunk: dict[str, Any],
        default_chunk_class: type,
        base_generation_info: dict[str, Any] | None,
    ) -> Any:
        """保留流式 delta 中的 reasoning_content 字段。"""
        generation = super()._convert_chunk_to_generation_chunk(chunk, default_chunk_class, base_generation_info)
        if generation is None or not isinstance(generation.message, AIMessageChunk):
            return generation
        choices = chunk.get("choices") or chunk.get("chunk", {}).get("choices") or ()
        delta = choices[0].get("delta") if isinstance(choices, list) and choices and isinstance(choices[0], dict) else None
        reasoning = _response_reasoning(delta) if isinstance(delta, dict) else ""
        if reasoning:
            prev = generation.message.additional_kwargs.get("reasoning_content")
            generation.message.additional_kwargs["reasoning_content"] = (prev if isinstance(prev, str) else "") + reasoning
        return generation

    def _get_request_payload(self, input_: Any, *, stop: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        """归一化消息为标准 OpenAI 纯字符串/多模态结构，并仅在当前活动轮回传 reasoning_content。"""
        payload = super()._get_request_payload(input_, stop=stop, **kwargs)
        messages = self._convert_input(input_).to_messages()
        raw_messages = payload.get("messages")
        if not isinstance(raw_messages, list):
            return payload

        last_user_idx = max(
            (i for i, raw in enumerate(raw_messages) if isinstance(raw, dict) and raw.get("role") == "user"),
            default=-1,
        )
        for index, raw in enumerate(raw_messages):
            if not isinstance(raw, dict):
                continue
            role = raw.get("role")
            if "content" in raw:
                raw["content"] = _normalize_content(raw["content"], allow_multimodal=(role == "user"))
            if (
                index < len(messages)
                and role == "assistant"
                and index > last_user_idx
                and self.reasoning_effort != "none"
                and isinstance(messages[index], AIMessage)
            ):
                reasoning = extract_reasoning_text(messages[index])
                if reasoning:
                    raw["reasoning_content"] = reasoning
        return payload


def _reasoning_kwargs(spec: ModelSpec, reasoning: ReasoningInput) -> tuple[str | None, dict[str, Any]]:
    """按模型注册的思考档位映射拆分 reasoning_effort 与其余请求参数。"""
    if not spec.reasoning:
        return None, {}
    params = spec.reasoning.get(reasoning)
    if params is None:
        raise ModelError(f"模型 {spec.id} 不支持思考模式：{reasoning}")
    effort: str | None = None
    extra: dict[str, Any] = {}
    for key, value in params.items():
        if key == "reasoning_effort":
            effort = str(value) if value is not None else None
        else:
            extra[key] = value
    return effort, extra


def create_chat_model(
    spec: ModelSpec,
    *,
    streaming: bool,
    reasoning: ReasoningInput = "off",
    run_id: str = "",
) -> ChatOpenAI:
    """按模型规格与所属厂商连接参数构造标准 ChatOpenAI 客户端。"""
    effort, extra_body = _reasoning_kwargs(spec, reasoning)
    limit_kwargs: dict[str, Any] = {}
    if spec.output_limit_field and spec.max_output_tokens > 0:
        if spec.output_limit_field == "max_tokens":
            extra_body.setdefault("max_tokens", spec.max_output_tokens)
        else:
            limit_kwargs["max_completion_tokens"] = spec.max_output_tokens
    headers = {"X-Run-ID": run_id} if run_id else None
    return ReasoningChatOpenAI(
        model=spec.upstream_model,
        api_key=spec.api_key,
        base_url=spec.base_url,
        timeout=spec.timeout_seconds,
        max_retries=spec.max_retries,
        streaming=streaming,
        stream_usage=spec.stream_usage,
        use_responses_api=False,
        reasoning_effort=effort,
        default_headers=headers,
        extra_body=extra_body or None,
        **limit_kwargs,
    )
