"""标准 OpenAI 协议模型客户端：支持任意 OpenAI 兼容端点（含 ModelGate）与通用思考字段透传。"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Literal

import openai
from langchain_core.messages import AIMessage, AIMessageChunk, BaseMessage
from langchain_openai import ChatOpenAI
from loguru import logger

from app.core.config import LLMSettings, settings
from app.core.logger import error_reason

ReasoningInput = Literal["off", "low", "high", "max"]
_REASONING_EFFORTS: dict[str, str] = {
    "off": "none",
    "low": "low",
    "high": "high",
    "max": "xhigh",
}
_ENABLED_EFFORT_ORDER = ("minimal", "low", "medium", "high", "xhigh")
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})
_CATALOG_TTL_SECONDS = 30.0
_CATALOG_CACHE: tuple[str, str, float, "ModelCatalog"] | None = None


class ModelError(RuntimeError):
    """模型配置缺失、服务端不可用或目标模型不存在。"""


@dataclass(frozen=True)
class ModelSpec:
    """模型基础信息与可选目录能力元数据（未提供时使用安全默认值）。"""

    id: str
    owned_by: str = "openai"
    vision: bool = True
    context_window: int = 0
    max_output_tokens: int = 0
    input_budget: int = 0
    reasoning_modes: tuple[str, ...] | None = None

    def to_dict(self) -> dict[str, Any]:
        """转换为 `/api/v1/models` 响应项。"""
        data: dict[str, Any] = {
            "id": self.id,
            "object": "model",
            "owned_by": self.owned_by,
            "image_inputs": self.vision,
            "max_input_tokens": self.context_window,
            "max_output_tokens": self.max_output_tokens,
            "input_budget": self.input_budget,
        }
        if self.reasoning_modes is not None:
            data["reasoning_modes"] = list(self.reasoning_modes)
        return data


@dataclass(frozen=True)
class ModelCatalog:
    """来自标准 `/v1/models` 或配置的只读模型目录快照。"""

    models: tuple[ModelSpec, ...]
    default_model: str

    def get(self, model_id: str) -> ModelSpec | None:
        """按模型 ID 查找模型信息。"""
        target = model_id.strip()
        for item in self.models:
            if item.id == target:
                return item
        return None

    def resolve(self, selected: str | None = None, *, fallback_model: str = "") -> ModelSpec:
        """按用户选择 -> 配置默认模型 -> 服务端默认模型 -> 首项的顺序确定目标模型。"""
        for candidate in (selected or "", fallback_model, self.default_model):
            if candidate and (spec := self.get(candidate)) is not None:
                return spec
        if self.models:
            return self.models[0]
        raise ModelError("模型目录为空")

    def resolve_review_model(self, current: ModelSpec, override: str = "") -> str:
        """解析图片分析模型：显式覆盖优先，其次当前视觉模型，再回退目录首个视觉模型。"""
        target = override.strip()
        if target:
            spec = self.get(target)
            if spec is not None and not spec.vision:
                raise ModelError(f"模型 {target} 未开启图像输入能力")
            return target
        if current.vision:
            return current.id
        for item in self.models:
            if item.vision:
                return item.id
        raise ModelError("模型目录中没有开启图像输入能力的模型")


def invalidate_model_cache() -> None:
    """清除进程内模型目录缓存。"""
    global _CATALOG_CACHE
    _CATALOG_CACHE = None


def _positive_int(value: Any) -> int:
    """读取正整数元数据，非正数或布尔值返回 0。"""
    return value if type(value) is int and value > 0 else 0


def _parse_model_item(item: Any) -> ModelSpec | None:
    """解析标准 OpenAI Model 对象或字典，并可选读取扩展能力字段。"""
    is_dict = isinstance(item, dict)
    raw_id = item.get("id") if is_dict else getattr(item, "id", None)
    if not isinstance(raw_id, str) or not raw_id.strip():
        return None
    owned_by = str((item.get("owned_by") if is_dict else getattr(item, "owned_by", None)) or "openai")
    extra = item if is_dict else (getattr(item, "model_extra", None) or {})
    raw_vision = extra.get("image_inputs")
    raw_modes = extra.get("reasoning_modes")
    modes = (
        tuple(str(m).strip() for m in raw_modes if isinstance(m, str) and m.strip())
        if isinstance(raw_modes, list)
        else None
    )
    return ModelSpec(
        id=raw_id.strip(),
        owned_by=owned_by,
        vision=raw_vision if isinstance(raw_vision, bool) else True,
        context_window=_positive_int(extra.get("max_input_tokens")),
        max_output_tokens=_positive_int(extra.get("max_output_tokens")),
        input_budget=_positive_int(extra.get("input_budget")),
        reasoning_modes=modes,
    )


async def fetch_model_catalog(cfg: LLMSettings | None = None) -> ModelCatalog:
    """通过标准 OpenAI SDK 读取 `/v1/models`，失败时仅在显式配置默认模型时临时回退。"""
    global _CATALOG_CACHE
    target = cfg or settings.llm
    if not target.enabled:
        raise ModelError("未配置模型接口地址或 API Key")
    now = time.monotonic()
    if (
        _CATALOG_CACHE is not None
        and _CATALOG_CACHE[:2] == (target.base_url, target.api_key)
        and now < _CATALOG_CACHE[2]
    ):
        return _CATALOG_CACHE[3]

    client = openai.AsyncOpenAI(
        base_url=target.base_url,
        api_key=target.api_key,
        timeout=min(10.0, target.timeout_seconds),
        max_retries=0,
    )
    try:
        page = await client.models.list()
    except Exception as exc:
        logger.bind(phase="model").warning("读取 /v1/models 失败；原因：{}", error_reason(exc))
        if target.model:
            return ModelCatalog(models=(ModelSpec(id=target.model),), default_model=target.model)
        raise ModelError("模型服务连接失败，请稍后重试") from exc
    finally:
        await client.close()

    specs: list[ModelSpec] = []
    seen: set[str] = set()
    for item in page.data or ():
        spec = _parse_model_item(item)
        if spec is not None and spec.id not in seen:
            seen.add(spec.id)
            specs.append(spec)
    if not specs and target.model:
        specs.append(ModelSpec(id=target.model))
    if not specs:
        raise ModelError("模型目录为空")

    page_extra = getattr(page, "model_extra", None) or {}
    remote_current = str(page_extra.get("current") or "").strip()
    default_model = (
        target.model
        if target.model and target.model in seen
        else (remote_current if remote_current in seen else specs[0].id)
    )
    catalog = ModelCatalog(models=tuple(specs), default_model=default_model)
    _CATALOG_CACHE = (target.base_url, target.api_key, now + _CATALOG_TTL_SECONDS, catalog)
    return catalog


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


def _resolve_reasoning_effort(reasoning: str, spec: ModelSpec | None) -> str | None:
    """将思考模式转为标准 OpenAI reasoning_effort；未启用且目录无显式 none 时省略该字段。"""
    try:
        effort = _REASONING_EFFORTS[reasoning]
    except KeyError:
        raise ModelError(f"不支持的 reasoning 模式：{reasoning}") from None

    modes = spec.reasoning_modes if spec is not None else None
    if effort == "none":
        return "none" if (modes is not None and "none" in modes) else None
    if not modes:
        return effort
    if effort in modes:
        return effort
    target_idx = _ENABLED_EFFORT_ORDER.index(effort)
    candidates = [
        (abs(_ENABLED_EFFORT_ORDER.index(mode) - target_idx), -_ENABLED_EFFORT_ORDER.index(mode), mode)
        for mode in modes
        if mode in _ENABLED_EFFORT_ORDER
    ]
    if candidates:
        candidates.sort()
        return candidates[0][2]
    return "none" if "none" in modes else None


def create_chat_model(
    model: str,
    *,
    streaming: bool,
    reasoning: ReasoningInput = "off",
    spec: ModelSpec | None = None,
    run_id: str = "",
    cfg: LLMSettings | None = None,
) -> ChatOpenAI:
    """使用标准 OpenAI 参数构造 ChatOpenAI 实例，可无缝对接 ModelGate 或任意 OpenAI 兼容厂商。"""
    target_cfg = cfg or settings.llm
    if not target_cfg.enabled:
        raise ModelError("未配置模型接口地址或 API Key")
    target_model = model.strip()
    if not target_model:
        raise ModelError("未指定目标模型")
    effort = _resolve_reasoning_effort(reasoning, spec)
    headers = {"X-Run-ID": run_id} if run_id else None
    return ReasoningChatOpenAI(
        model=target_model,
        api_key=target_cfg.api_key,
        base_url=target_cfg.base_url,
        timeout=target_cfg.timeout_seconds,
        max_retries=target_cfg.max_retries,
        streaming=streaming,
        stream_usage=True,
        use_responses_api=False,
        reasoning_effort=effort,
        default_headers=headers,
    )
