"""ModelGate 标准 OpenAI 协议客户端：模型目录快照与薄 ChatOpenAI 工厂。"""

from __future__ import annotations

import asyncio
import weakref
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Literal

import httpx
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_openai import ChatOpenAI

from app.core.config import settings
from app.core.logger import error_reason, logger, redact_log

_REASONING_EFFORTS: dict[str, str] = {
    "off": "none",
    "low": "low",
    "high": "high",
    "max": "xhigh",
}
_REASONING_FIELDS = ("reasoning_content",)
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})


class ModelGateError(RuntimeError):
    """ModelGate 不可用、拒绝请求或模型运行时配置不合法。"""


class ModelOutputTruncatedError(RuntimeError):
    """模型输出达到上限，响应未完整结束。"""


class ModelProtocolError(RuntimeError):
    """模型流或工具调用协议不完整。"""


@dataclass(frozen=True)
class ModelCapabilities:
    """ModelGate 目录项中的模型能力，字段采用 ChatOpenAI profile 的语义。"""

    vision: bool
    context_window: int
    max_output_tokens: int
    input_budget: int = 0


@dataclass(frozen=True)
class ModelRuntime:
    """单次运行的目标模型、用户 API Key 与网关目录能力快照。"""

    model: str
    api_key: str
    catalog: Mapping[str, ModelCapabilities] = field(repr=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "model", self.model.strip())

    def capabilities_for(self, model: str | None = None) -> ModelCapabilities:
        target = (model or self.model).strip()
        try:
            return self.catalog[target]
        except KeyError:
            raise ModelGateError(f"ModelGate 模型目录中不存在模型：{target}") from None

    @property
    def capabilities(self) -> ModelCapabilities:
        return self.capabilities_for(self.model)

    def resolve_review_model(self, override: str) -> str:
        """显式覆盖优先，否则当前视觉模型，再回退目录首个视觉模型。"""
        target = override.strip()
        if target:
            if not self.capabilities_for(target).vision:
                raise ModelGateError(f"模型 {target} 未开启图像输入能力")
            return target
        if self.capabilities.vision:
            return self.model
        candidates = sorted(name for name, caps in self.catalog.items() if caps.vision)
        if not candidates:
            raise ModelGateError("ModelGate 模型目录中没有开启图像输入能力的模型")
        return candidates[0]


_GATEWAY_HTTP_CLIENTS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop, httpx.AsyncClient
] = weakref.WeakKeyDictionary()


def gateway_http_client() -> httpx.AsyncClient:
    """返回绑定当前事件循环的 ModelGate 共享 HTTP 客户端。"""
    loop = asyncio.get_running_loop()
    client = _GATEWAY_HTTP_CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        _GATEWAY_HTTP_CLIENTS[loop] = client
    return client


async def close_gateway_http_clients() -> None:
    """关闭并移除当前事件循环绑定的 ModelGate HTTP 客户端。"""
    loop = asyncio.get_running_loop()
    client = _GATEWAY_HTTP_CLIENTS.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


def _parse_capability(entry: Any) -> tuple[str, ModelCapabilities]:
    """解析标准模型目录项中的 ChatOpenAI profile 能力字段。"""
    if not isinstance(entry, dict):
        raise ModelGateError("ModelGate 模型目录项结构不合法")
    model = entry.get("id")
    vision = entry.get("image_inputs")
    context_window = entry.get("max_input_tokens")
    max_output_tokens = entry.get("max_output_tokens")
    input_budget = entry.get("input_budget", 0)
    if (
        not isinstance(model, str)
        or not model.strip()
        or not isinstance(vision, bool)
        or not isinstance(context_window, int)
        or isinstance(context_window, bool)
        or context_window <= 0
        or not isinstance(max_output_tokens, int)
        or isinstance(max_output_tokens, bool)
        or max_output_tokens <= 0
        or not isinstance(input_budget, int)
        or isinstance(input_budget, bool)
        or input_budget < 0
    ):
        raise ModelGateError("ModelGate 模型目录项结构不合法")
    if input_budget == 0:
        input_budget = max(1, context_window - max_output_tokens)
    return (
        model.strip(),
        ModelCapabilities(
            vision=vision,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            input_budget=input_budget,
        ),
    )


async def load_model_runtime(api_key: str) -> ModelRuntime:
    """读取标准 OpenAI `/models` 目录快照，固定当前模型与全部能力。"""
    url = f"{settings.model_gate.base_url.rstrip('/')}/models"
    timeout = min(10.0, settings.model_gate.timeout_seconds)
    try:
        response = await gateway_http_client().get(
            url,
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        logger.bind(phase="model").warning("ModelGate 目录请求连接失败；原因：{}", error_reason(exc))
        raise ModelGateError("模型服务连接失败，请稍后重试") from exc
    if response.status_code != 200:
        detail = response.text.strip().replace("\n", " ")[:200]
        logger.bind(phase="model").warning(
            "ModelGate 目录请求返回非 200 status_code={} detail={}",
            response.status_code, redact_log(detail),
        )
        raise ModelGateError("模型服务暂时不可用，请稍后重试")
    try:
        body = response.json()
    except ValueError as exc:
        logger.bind(phase="model").warning("ModelGate 目录响应 JSON 解析失败；原因：{}", error_reason(exc))
        raise ModelGateError("模型服务返回异常，请稍后重试") from exc
    if not isinstance(body, dict) or body.get("object") != "list" or not isinstance(body.get("data"), list):
        logger.bind(phase="model").warning("ModelGate 目录响应结构不合法")
        raise ModelGateError("模型服务返回异常，请稍后重试")
    current = body.get("current")
    if not isinstance(current, str) or not current.strip():
        raise ModelGateError("ModelGate 返回结构不合法")
    capabilities = dict(_parse_capability(entry) for entry in body["data"])
    selected = current.strip()
    if selected not in capabilities:
        raise ModelGateError(f"ModelGate 模型目录中不存在当前模型：{selected}")
    return ModelRuntime(model=selected, api_key=api_key, catalog=capabilities)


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
) -> ChatOpenAI:
    """用标准 ChatOpenAI 参数创建模型客户端；reasoning 只映射为标准 reasoning_effort。"""
    effort = _REASONING_EFFORTS.get(reasoning)
    if effort is None:
        raise ModelGateError(f"不支持的 reasoning 模式：{reasoning}")
    target = (model or runtime.model).strip()
    capabilities = runtime.capabilities_for(target)
    return ChatOpenAI(
        model=target,
        api_key=runtime.api_key,
        base_url=settings.model_gate.base_url,
        timeout=settings.model_gate.timeout_seconds,
        max_retries=settings.model_gate.max_retries,
        streaming=streaming,
        use_responses_api=False,
        reasoning_effort=effort,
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


async def close_model_client(model: BaseChatModel) -> None:
    """关闭本客户端持有的异步 SDK 连接池。"""
    client = getattr(model, "root_async_client", None)
    if client is not None:
        await client.close()
