"""标准 OpenAI 协议 LLM 运行时与 ChatOpenAI 工厂：完全由 server/config.yaml 的 llm 段驱动。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from langchain_core.messages import BaseMessage
from langchain_openai import ChatOpenAI

from app.core.config import LLMSettings, settings

_REASONING_EFFORTS: dict[str, str | None] = {
    "off": None,
    "low": "low",
    "high": "high",
    "max": "xhigh",
}
_REASONING_FIELDS = ("reasoning_content",)
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})


class ModelError(RuntimeError):
    """模型配置缺失、目标模型不可用或参数不合法。"""


@dataclass(frozen=True)
class ModelCapabilities:
    """单个模型的能力与可选连接覆盖，字段对应 ChatOpenAI profile 语义。"""

    vision: bool
    context_window: int
    max_output_tokens: int
    input_budget: int = 0
    base_url: str = ""
    api_key: str = field(default="", repr=False)
    provider: str = "openai"

    @property
    def effective_input_budget(self) -> int:
        """返回可用输入预算：优先采用显式 input_budget，缺失时按窗口扣减输出回退。"""
        if self.input_budget > 0:
            return self.input_budget
        return max(1, self.context_window - self.max_output_tokens)


@dataclass(frozen=True)
class ModelRuntime:
    """单次运行的目标模型、默认连接凭据与可用模型目录快照。"""

    model: str
    api_key: str = field(repr=False)
    catalog: Mapping[str, ModelCapabilities] = field(repr=False)
    base_url: str = ""

    def __post_init__(self) -> None:
        """规范化模型标识与默认连接地址。"""
        object.__setattr__(self, "model", self.model.strip())
        object.__setattr__(self, "base_url", self.base_url.strip())

    def capabilities_for(self, model: str | None = None) -> ModelCapabilities:
        """读取指定模型（或当前模型）的能力声明，不存在时抛出 ModelError。"""
        target = (model or self.model).strip()
        try:
            return self.catalog[target]
        except KeyError:
            raise ModelError(f"模型目录中不存在模型：{target}") from None

    def connection_for(self, model: str | None = None) -> tuple[str, str]:
        """解析指定模型生效的 (base_url, api_key)，单模型覆盖优先于运行时默认值。"""
        caps = self.capabilities_for(model)
        base_url = (caps.base_url or self.base_url or settings.llm.base_url).strip()
        api_key = (caps.api_key or self.api_key).strip()
        if not base_url or not api_key:
            raise ModelError(
                "未配置模型接口地址或 API Key，请在 server/config.yaml 的 llm 段配置或设置 MENTORLY_LLM_API_KEY"
            )
        return base_url, api_key

    @property
    def capabilities(self) -> ModelCapabilities:
        """返回当前固定模型的能力声明。"""
        return self.capabilities_for(self.model)

    def resolve_review_model(self, override: str) -> str:
        """显式覆盖优先，否则当前视觉模型，再回退目录首个视觉模型。"""
        target = override.strip()
        if target:
            if not self.capabilities_for(target).vision:
                raise ModelError(f"模型 {target} 未开启图像输入能力")
            return target
        if self.capabilities.vision:
            return self.model
        candidates = sorted(name for name, caps in self.catalog.items() if caps.vision)
        if not candidates:
            raise ModelError("模型目录中没有开启图像输入能力的模型")
        return candidates[0]


def build_model_runtime(
    cfg: LLMSettings | None = None,
    *,
    selected_model: str | None = None,
) -> ModelRuntime:
    """按配置构建本轮不可变 ModelRuntime 快照，零外部控制面依赖。"""
    target_cfg = cfg or settings.llm
    if not target_cfg.models:
        raise ModelError("未在 server/config.yaml 的 llm 段配置任何可用模型")

    catalog = {
        spec.id: ModelCapabilities(
            vision=spec.vision,
            context_window=spec.context_window,
            max_output_tokens=spec.max_output_tokens,
            input_budget=spec.effective_input_budget,
            base_url=spec.base_url or target_cfg.base_url,
            api_key=spec.api_key or target_cfg.api_key,
            provider=spec.provider,
        )
        for spec in target_cfg.models
    }
    target = (selected_model or target_cfg.default).strip()
    if target not in catalog:
        raise ModelError(f"模型目录中不存在模型：{target}")
    caps = catalog[target]
    if not caps.base_url or not caps.api_key:
        raise ModelError(
            "未配置模型接口地址或 API Key，请在 server/config.yaml 的 llm 段配置或设置 MENTORLY_LLM_API_KEY"
        )
    return ModelRuntime(
        model=target,
        api_key=caps.api_key,
        base_url=caps.base_url,
        catalog=catalog,
    )


def extract_reasoning_text(message: BaseMessage) -> str:
    """从消息扩展字段或内容块中提取思考文本。"""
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


def create_model(
    runtime: ModelRuntime,
    *,
    streaming: bool,
    reasoning: Literal["off", "low", "high", "max"],
    model: str | None = None,
    run_id: str = "",
) -> ChatOpenAI:
    """用标准 langchain-openai 参数创建 ChatOpenAI，适配任意 OpenAI 兼容服务端。"""
    if reasoning not in _REASONING_EFFORTS:
        raise ModelError(f"不支持的 reasoning 模式：{reasoning}")
    effort = _REASONING_EFFORTS[reasoning]
    target = (model or runtime.model).strip()
    capabilities = runtime.capabilities_for(target)
    base_url, api_key = runtime.connection_for(target)
    headers = {"X-Run-ID": run_id} if run_id else None
    return ChatOpenAI(
        model=target,
        api_key=api_key,
        base_url=base_url,
        timeout=settings.llm.timeout_seconds,
        max_retries=settings.llm.max_retries,
        streaming=streaming,
        stream_usage=True,
        use_responses_api=False,
        reasoning_effort=effort,
        default_headers=headers,
        profile={
            "image_inputs": capabilities.vision,
            "max_input_tokens": capabilities.context_window,
            "max_output_tokens": capabilities.max_output_tokens,
            "image_tool_message": capabilities.vision,
            "audio_inputs": False,
            "video_inputs": False,
            "pdf_inputs": False,
        },
    )
