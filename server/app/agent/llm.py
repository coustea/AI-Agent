"""ModelGate 模型访问：目录能力快照、会话模型客户端、上下文估算与网关协议适配。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import dataclass, field
from typing import Any, Literal
from urllib.parse import urlsplit
from uuid import uuid4

import httpx
import httpx2
import openai
from langchain_core.callbacks import AsyncCallbackManagerForLLMRun
from langchain_core.exceptions import (
    ContextOverflowError,
    ModelConnectionError,
    ModelTimeoutError,
)
from langchain_core.language_models import BaseChatModel, LanguageModelInput
from langchain_core.messages import AIMessage, BaseMessage, HumanMessage, SystemMessage
from langchain_core.outputs import ChatGenerationChunk, ChatResult
from langchain_core.utils.function_calling import convert_to_openai_tool
from langchain_openai import ChatOpenAI
from langchain_openai.chat_models.base import _convert_message_to_dict
from pydantic import Field

from app.core.config import settings
from app.core.logger import error_reason, logger, redact_log

_CONTEXT_HEADER = "x-modelgate-context"
_TRUNCATED_MESSAGE = "模型输出达到最大长度，响应未完整结束；请缩小本次输出规模后继续"
_BREAKDOWN_KEYS = ("system", "tools", "summary", "user", "assistant", "tool_results")
# 供应商在 OpenAI 兼容响应中把思考放在扩展字段或内容块里，这里统一提取供流式事件使用。
_REASONING_FIELDS = ("reasoning_content",)
_REASONING_BLOCK_TYPES = frozenset({"thinking", "reasoning", "reasoning_content"})
# Chat Completions 流的合法结束原因：缺少结束帧必须按残缺流处理。
_FINISH_REASONS = frozenset({"stop", "tool_calls", "length", "content_filter", "function_call"})
# 建连与 TLS 握手上限：避免死链或黑洞路由按 300s 读超时卡死整次重试。
_CONNECT_TIMEOUT = 15.0


class ModelGateError(RuntimeError):
    """ModelGate 不可用、拒绝请求或模型运行时配置不合法。"""


class ModelOutputTruncatedError(RuntimeError):
    """模型输出达到上限，响应未完整结束。"""


class ModelProtocolError(RuntimeError):
    """模型流或工具调用协议不完整。"""


@dataclass(frozen=True)
class ModelCapabilities:
    """网关模型目录声明的单个模型能力，是多模态分流与 profile 的唯一来源。"""

    vision: bool
    context_window: int
    max_output_tokens: int
    input_budget: int = 0


def _source_id(base_url: str, model: str) -> str:
    """按网关根地址与模型计算推理历史归属标识，避免地址表示变化改变历史来源语义。"""
    root = base_url.rstrip("/")
    if urlsplit(root).path.rstrip("/").endswith("/v1"):
        root = root.removesuffix("/v1").rstrip("/")
    return hashlib.sha256(f"{root}:{model}".encode()).hexdigest()


@dataclass(frozen=True)
class ModelRuntime:
    """单次运行的目标模型、用户 API Key 与网关目录能力快照；会话由网关内部处理。"""

    model: str
    api_key: str
    catalog: Mapping[str, ModelCapabilities] = field(repr=False)

    def __post_init__(self) -> None:
        """规范化目标模型名称，保证快照键和请求模型名一致。"""
        object.__setattr__(self, "model", self.model.strip())

    @property
    def source_id(self) -> str:
        """当前模型与网关地址派生的历史推理归属标识，不包含用户密钥。"""
        return _source_id(settings.model_gate.base_url, self.model)

    def capabilities_for(self, model: str | None = None) -> ModelCapabilities:
        """按目标模型查询本轮目录快照；未知模型视为外部协议不一致。"""
        target = (model or self.model).strip()
        try:
            return self.catalog[target]
        except KeyError:
            raise ModelGateError(f"ModelGate 模型目录中不存在模型：{target}") from None

    @property
    def capabilities(self) -> ModelCapabilities:
        """返回本轮当前模型的能力。"""
        return self.capabilities_for(self.model)

    def resolve_review_model(self, override: str) -> str:
        """为 review 解析视觉模型：显式覆盖优先，否则当前视觉模型，再回退目录首个视觉模型。"""
        target = override.strip()
        if target:
            capabilities = self.capabilities_for(target)
            # 显式覆盖模型也必须由网关开启图像输入，避免把图片发往纯文本模型。
            if not capabilities.vision:
                raise ModelGateError(f"模型 {target} 未开启图像输入能力")
            return target
        # 当前模型具备视觉能力时直接复用，避免额外模型切换。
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
    """返回绑定当前事件循环的 ModelGate 共享长连接 HTTP 客户端。"""
    loop = asyncio.get_running_loop()
    client = _GATEWAY_HTTP_CLIENTS.get(loop)
    if client is None or client.is_closed:
        client = httpx.AsyncClient(
            limits=httpx.Limits(max_connections=32, max_keepalive_connections=16),
        )
        _GATEWAY_HTTP_CLIENTS[loop] = client
    return client


async def close_gateway_http_clients() -> None:
    """关闭并移除当前事件循环绑定的 ModelGate 共享 HTTP 客户端。"""
    loop = asyncio.get_running_loop()
    client = _GATEWAY_HTTP_CLIENTS.pop(loop, None)
    if client is not None and not client.is_closed:
        await client.aclose()


def _parse_capability(entry: Any) -> tuple[str, ModelCapabilities]:
    """解析外部模型目录项的视觉能力、窗口与预算上限，拒绝结构不合法的网关响应。"""
    if not isinstance(entry, dict):
        raise ModelGateError("ModelGate 模型目录项结构不合法")
    model = entry.get("id")
    vision = entry.get("vision")
    context_window = entry.get("context_window")
    max_output_tokens = entry.get("max_output_tokens")
    input_budget = entry.get("input_budget")
    if (
        not isinstance(model, str)
        or not model.strip()
        or not isinstance(vision, bool)
        or not isinstance(context_window, int)
        or isinstance(context_window, bool)
        or not isinstance(max_output_tokens, int)
        or isinstance(max_output_tokens, bool)
        or not isinstance(input_budget, int)
        or isinstance(input_budget, bool)
        or input_budget <= 0
    ):
        raise ModelGateError("ModelGate 模型目录项结构不合法")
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
    """用显式用户 API Key 读取一次模型目录快照，固定当前模型与全部能力。"""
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
    if not isinstance(body, dict) or body.get("code") != 0:
        logger.bind(phase="model").warning(
            "ModelGate 目录响应信封异常 code={}",
            body.get("code") if isinstance(body, dict) else type(body).__name__,
        )
        raise ModelGateError("模型服务返回异常，请稍后重试")
    catalog = body.get("data")
    if not isinstance(catalog, dict):
        logger.bind(phase="model").warning("ModelGate 目录响应 data 字段异常 type={}", type(catalog).__name__)
        raise ModelGateError("模型服务返回异常，请稍后重试")
    current = catalog.get("current")
    entries = catalog.get("data")
    if not isinstance(current, str) or not current.strip() or not isinstance(entries, list):
        raise ModelGateError("ModelGate 返回结构不合法")
    capabilities = dict(_parse_capability(entry) for entry in entries)
    selected = current.strip()
    if selected not in capabilities:
        raise ModelGateError(f"ModelGate 模型目录中不存在当前模型：{selected}")
    return ModelRuntime(model=selected, api_key=api_key, catalog=capabilities)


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


def _parse_context_facts(raw: Mapping[str, Any]) -> dict[str, Any] | None:
    """校验网关上下文事实的三项基础指标，并附上可选的合法分桶。"""
    tokens = raw.get("input_tokens")
    budget = raw.get("input_budget")
    window = raw.get("context_window")
    # 三项指标决定预算、窗口与前端水位，任一类型或范围不合法就整体忽略该事实。
    if any(isinstance(value, bool) or not isinstance(value, int) for value in (tokens, budget, window)):
        return None
    if tokens < 0 or budget <= 0 or window <= 0:
        return None
    facts: dict[str, Any] = {
        "input_tokens": tokens,
        "input_budget": budget,
        "context_window": window,
    }
    if (breakdown := _parse_breakdown(raw.get("breakdown"))) is not None:
        facts["breakdown"] = breakdown
    return facts


def _parse_gateway_context(raw: str) -> dict[str, Any] | None:
    """解析 ModelGate 响应头中的上下文事实；格式错误时忽略而不是破坏模型调用。"""
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        logger.bind(phase="model").warning("ModelGate 上下文响应头无法解析，已忽略")
        return None
    if not isinstance(payload, dict):
        logger.bind(phase="model").warning("ModelGate 上下文响应头字段类型不合法，已忽略")
        return None
    if (facts := _parse_context_facts(payload)) is None:
        logger.bind(phase="model").warning("ModelGate 上下文响应头字段类型不合法，已忽略")
    return facts


async def estimate_context(
    runtime: ModelRuntime,
    payload: dict[str, Any],
    *,
    timeout: float = 3.0,
) -> dict[str, Any] | None:
    """调用 ModelGate 无状态估算接口取得实时上下文水位；异常时返回 None 供上层降级。"""
    url = f"{settings.model_gate.base_url.rstrip('/')}/context/estimate"
    try:
        response = await gateway_http_client().post(
            url,
            headers={"Authorization": f"Bearer {runtime.api_key}", "Accept": "application/json"},
            json=payload,
            timeout=timeout,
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
    if (facts := _parse_context_facts(data)) is None:
        return None
    facts["model"] = str(data.get("model") or runtime.model)
    facts["exceeds"] = bool(data.get("exceeds", facts["input_tokens"] > facts["input_budget"]))
    return facts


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
        serialized.append({
            key: value for key, value in _convert_message_to_dict(system_prompt).items()
            if value is not None
        })
    elif isinstance(system_prompt, str) and system_prompt:
        serialized.append({"role": "system", "content": system_prompt})
    for message in messages:
        entry = {
            key: value for key, value in _convert_message_to_dict(message).items()
            if value is not None
        }
        # SDK 可能把部分系统消息改写为 developer，统一契约始终按标准 system 角色估算。
        if entry.get("role") == "developer":
            entry["role"] = "system"
        if message.additional_kwargs.get("lc_source") == "summarization":
            entry["category"] = "summary"
        serialized.append(entry)
    payload: dict[str, Any] = {"messages": serialized}
    if model:
        payload["model"] = model
    if tools:
        payload["tools"] = [
            tool if isinstance(tool, dict) else convert_to_openai_tool(tool)
            for tool in tools
        ]
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
    return payload


def validate_model_response(message: AIMessage, *, finish_reason: str | None = None) -> None:
    """在提交非流式结果前校验完整结束原因与工具调用结构。"""
    reason = finish_reason or message.response_metadata.get("finish_reason")
    if reason == "length":
        raise ModelOutputTruncatedError(_TRUNCATED_MESSAGE)
    if message.invalid_tool_calls:
        raise ModelProtocolError("模型返回了无法解析的工具调用")
    ids = [call.get("id") for call in message.tool_calls]
    # 缺少标识或参数不是对象的工具调用无法与后续回执配对，必须在提交执行前拒绝。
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


def _normalize_model_error(exc: Exception, model_name: str) -> Exception:
    """把超时、上下文溢出与网关目录错误归一为模型层可识别异常。"""
    if isinstance(exc, TimeoutError):
        return ModelTimeoutError(str(exc))
    # 网关以 BadRequest 的稳定错误码报告上下文溢出，需转为 LangChain 溢出异常停止重试。
    if isinstance(exc, openai.BadRequestError) and _gate_error_code(exc) == "context_length_exceeded":
        return ContextOverflowError(str(exc))
    # 目录 404 表示模型已被网关移除，提示用户重新选择而不是重试同一模型。
    if _gateway_model_missing(exc):
        return ModelGateError(f"模型 {model_name} 已不在 ModelGate 可用目录中，请重新选择模型")
    return exc


def _exception_call_id(exc: BaseException) -> str | None:
    """从模型异常携带的 HTTP 请求提取物理 call_id，供错误日志关联。"""
    if call_id := getattr(exc, "call_id", None):
        return str(call_id)
    request = getattr(getattr(exc, "response", None), "request", None) or getattr(exc, "request", None)
    headers = getattr(request, "headers", None)
    if headers is not None and (call_id := headers.get("X-Call-ID")):
        return str(call_id)
    return None


def _response_protocol_error(response: httpx2.Response, message: str) -> ModelProtocolError:
    """构造携带响应关联 call_id 的协议错误，便于日志追溯物理请求。"""
    error = ModelProtocolError(message)
    attach_call_id(error, response.request.headers.get("X-Call-ID"))
    return error


def _model_gate_request_hook(run_id: str | None) -> Callable[[httpx2.Request], Awaitable[None]]:
    """构造绑定本轮 Run 标识的请求钩子，每次物理尝试写入新 X-Call-ID 与 X-Run-ID。"""
    async def assign(request: httpx2.Request) -> None:
        """为每次物理请求分配新的 X-Call-ID，并从模型客户端绑定值透传 X-Run-ID。"""
        # 工具内审核与摘要等不记账调用不关联 Run，保持只携带 X-Usage-Mode: off。
        if request.headers.get("X-Usage-Mode") == "off":
            return
        request.headers["X-Call-ID"] = uuid4().hex
        if run_id:
            request.headers["X-Run-ID"] = run_id

    return assign


async def _verify_model_gate_response_headers(response: httpx2.Response) -> None:
    """校验成功响应回显的 ModelGate 关联头，失败响应保持网关原始错误。"""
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
            raise _response_protocol_error(response, f"ModelGate 响应头 {header} 未在请求中携带")
        if echoed is None:
            raise _response_protocol_error(response, f"ModelGate 响应缺少 {header}")
        raise _response_protocol_error(response, f"ModelGate 响应头 {header} 与请求不一致")


def _build_http_timeout(timeout: float) -> httpx2.Timeout:
    """构造分段 HTTP 超时：保留流式读写长超时，同时让建连与 TLS 握手快速失败。"""
    return httpx2.Timeout(timeout, connect=min(timeout, _CONNECT_TIMEOUT))


def _build_async_http_client(
    base_url: str,
    timeout: httpx2.Timeout,
    *,
    run_id: str | None = None,
) -> httpx2.AsyncClient:
    """构造 openai SDK 使用的异步客户端，并挂载 ModelGate 关联头与响应校验钩子。"""
    return httpx2.AsyncClient(
        base_url=base_url,
        timeout=timeout,
        limits=openai.DEFAULT_CONNECTION_LIMITS,
        follow_redirects=True,
        trust_env=True,
        event_hooks={
            "request": [_model_gate_request_hook(run_id)],
            "response": [_verify_model_gate_response_headers],
        },
    )


def _take_response_headers(generation_info: dict[str, Any] | None) -> dict[str, str]:
    """取出并移除响应头，避免供应商原始头进入消息元数据或落库历史。"""
    if not generation_info:
        return {}
    raw = generation_info.pop("headers", None)
    if not isinstance(raw, Mapping):
        return {}
    return {str(key).lower(): str(value) for key, value in raw.items()}


def _context_from_headers(headers: Mapping[str, str]) -> dict[str, Any] | None:
    """从响应头读取并解析 ModelGate 上下文事实。"""
    raw = headers.get(_CONTEXT_HEADER)
    return _parse_gateway_context(raw) if raw else None


class ReasoningChatOpenAI(ChatOpenAI):
    """统一执行 ModelGate 协议请求编译、同轮思考字段保留与流式完整性校验。"""

    model_source: str = Field(default="", exclude=True)
    # 公开统一请求仅携带显式思考模式与调用元数据，模型能力由网关裁决。
    reasoning_mode: Literal["off", "low", "high", "max"] = Field(exclude=True)
    record_usage: bool = Field(default=True, exclude=True)
    # 响应头承载上下文水位与关联信息，子类统一捕获后在元数据中只保留解析结果。
    include_response_headers: bool = True

    async def aclose_owned_transport(self) -> None:
        """关闭由 build_model 显式创建的连接池；多个模型浅拷贝共享同一连接池。"""
        client = self.http_async_client
        if isinstance(client, httpx2.AsyncClient) and not client.is_closed:
            await client.aclose()

    async def _agenerate(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> ChatResult:
        """以 OpenAI SDK 重试执行非流式请求，并附加网关上下文与调用关联元数据。"""
        try:
            result = await super()._agenerate(
                messages, stop=stop, run_manager=run_manager, **kwargs,
            )
            for generation in result.generations:
                headers = _take_response_headers(generation.generation_info)
                message = generation.message
                if isinstance(message, AIMessage):
                    validate_model_response(
                        message,
                        finish_reason=(generation.generation_info or {}).get("finish_reason"),
                    )
                if call_id := headers.get("x-call-id"):
                    message.response_metadata["call_id"] = call_id
                if (context := _context_from_headers(headers)) is not None:
                    message.response_metadata["model_gate_context"] = dict(context)
            return result
        except Exception as exc:
            error_call_id = _exception_call_id(exc)
            error = _normalize_model_error(exc, self.model_name)
            attach_call_id(error, error_call_id)
            if error is exc:
                raise
            raise error from exc

    async def _astream(
        self,
        messages: list[BaseMessage],
        stop: list[str] | None = None,
        run_manager: AsyncCallbackManagerForLLMRun | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[ChatGenerationChunk]:
        """执行单次流式请求并以合法结束帧和完整工具参数作为完成边界。"""
        finished = False
        chunks_received = 0
        call_id: str | None = None
        arguments: dict[int, list[str]] = {}
        context: dict[str, Any] | None = None
        try:
            async with aclosing(
                super()._astream(
                    messages, stop=stop, run_manager=run_manager, **kwargs
                )
            ) as stream:
                async for chunk in stream:
                    chunks_received += 1
                    message = chunk.message
                    if headers := _take_response_headers(chunk.generation_info):
                        if call_id is None and (header_call_id := headers.get("x-call-id")):
                            call_id = header_call_id
                        if context is None and (parsed := _context_from_headers(headers)) is not None:
                            context = parsed
                    # 工具参数是增量 JSON 字符串，按调用序号分桶，等结束帧后再整体解析校验。
                    for call in message.tool_call_chunks:
                        index = call.get("index")
                        if index is not None:
                            arguments.setdefault(index, []).append(call.get("args") or "")
                    finish_reason = (chunk.generation_info or {}).get("finish_reason")
                    if finish_reason in _FINISH_REASONS:
                        # 仅在结束分片标注元数据，避免分片合并时字符串重复拼接。
                        if call_id is not None:
                            message.response_metadata["call_id"] = call_id
                        if context is not None:
                            message.response_metadata["model_gate_context"] = dict(context)
                        if finish_reason == "length":
                            raise ModelOutputTruncatedError(_TRUNCATED_MESSAGE)
                        # 结束帧到达意味着参数流已闭合，此时逐组拼接并确认是可解析的 JSON 对象。
                        for fragments in arguments.values():
                            raw_args = "".join(fragments)
                            if not raw_args.strip():
                                continue
                            try:
                                parsed_args = json.loads(raw_args)
                            except json.JSONDecodeError as exc:
                                raise ModelProtocolError("模型工具参数不是完整 JSON") from exc
                            if not isinstance(parsed_args, dict):
                                raise ModelProtocolError("模型工具参数必须是 JSON 对象")
                        finished = True
                    # 分片先原样交给上层，保证思考与正文的实时性；完整性校验只影响是否提交工具调用。
                    yield chunk
            if not finished:
                raise ModelConnectionError(f"模型流未收到结束标记: {self.model_name}")
        except Exception as exc:
            exc.add_note(
                f"模型流状态：chunks_received={chunks_received} "
                f"finish_received={finished}"
            )
            # 结束帧和工具参数已完整，收尾连接中断不应丢失已接收响应；SDK 不会在流开始后重试。
            if finished and isinstance(
                exc, (ModelConnectionError, ModelTimeoutError, TimeoutError)
            ):
                logger.bind(phase="model").warning(
                    "模型响应已完整，收尾连接中断；保留已接收响应：{}",
                    error_reason(exc),
                )
                return
            error_call_id = call_id or _exception_call_id(exc)
            error = _normalize_model_error(exc, self.model_name)
            attach_call_id(error, error_call_id)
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
        for key in ("tools", "tool_choice"):
            if payload.get(key) is not None:
                request[key] = payload[key]
        # 统一字段通过 SDK 的 extra_body 进入 JSON 请求体，不依赖 Chat Completions 类型声明。
        # reasoning_mode 必填且已由调用方校验，每轮始终发送前端选择的思考模式，不做本地默认省略。
        request["extra_body"] = {"reasoning": self.reasoning_mode}
        # 关联头由请求钩子按每次物理尝试写入，重试不复用同一个 X-Call-ID。
        request["extra_headers"] = {} if self.record_usage else {"X-Usage-Mode": "off"}
        return request


def build_model(
    runtime: ModelRuntime,
    *,
    streaming: bool,
    reasoning: Literal["off", "low", "high", "max"],
    model: str | None = None,
    record_usage: bool = True,
    run_id: str | None = None,
) -> ReasoningChatOpenAI:
    """构造持有独立连接池的模型客户端；思考模式显式传入，仅主 Agent 记用量。"""
    target_model = (model or runtime.model).strip()
    capabilities = runtime.capabilities_for(target_model)
    base_url = settings.model_gate.base_url
    http_timeout = _build_http_timeout(settings.model_gate.timeout_seconds)
    http_async_client = _build_async_http_client(base_url, http_timeout, run_id=run_id)
    return ReasoningChatOpenAI(
        model=target_model,
        api_key=runtime.api_key,
        base_url=base_url,
        timeout=http_timeout,
        http_async_client=http_async_client,
        http_socket_options=(),
        stream_chunk_timeout=None,
        use_responses_api=False,
        streaming=streaming,
        model_source=runtime.source_id,
        profile={
            # profile 来自本轮网关目录快照：多模态模型直读用户图片与 read_file 图片，文本模型由框架过滤图片块。
            "image_inputs": capabilities.vision,
            "max_input_tokens": capabilities.context_window,
            "max_output_tokens": capabilities.max_output_tokens,
            "image_tool_message": capabilities.vision,
            "audio_inputs": False,
            "video_inputs": False,
            "pdf_inputs": False,
        },
        reasoning_mode=reasoning,
        record_usage=record_usage,
        # 重试由 OpenAI SDK 统一执行，每次物理请求经请求钩子获得新的 X-Call-ID。
        max_retries=settings.model_gate.max_retries,
    )


async def close_model_client(model: BaseChatModel) -> None:
    """关闭由本轮构建器显式创建的模型连接池，测试替身没有自有连接时保持无操作。"""
    if isinstance(model, ReasoningChatOpenAI):
        await model.aclose_owned_transport()
