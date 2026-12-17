"""ModelGate HTTP 客户端与模型规格/上下文计量运行时。

ModelGate 是模型规格、Tokenizer、输入预算与 Usage 的唯一所有者；
本模块只负责协议序列化、批量 RPC、结果映射与调用标识（X-Run-ID/X-Call-ID）。
上下文计量结果是“网关计量快照”，不是模型调用的 Usage 统计。
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool
from langchain_core.utils.function_calling import convert_to_openai_tool

from app.core.config import AppSettings
from app.core.logger import redact_log

# 单次批量 Usage 查询的最大 run_id 数量，与 ModelGate /v1/usage/query 契约一致。
USAGE_QUERY_BATCH_SIZE = 100

# 当前 Chat Run 的稳定标识，透传到每个物理模型请求的 X-Run-ID 请求头。
ACTIVE_RUN_ID: ContextVar[str | None] = ContextVar("modelgate_run_id", default=None)
# 当前物理模型请求的唯一标识，透传到 X-Call-ID 并随响应元数据关联 Usage 事件。
ACTIVE_MODEL_CALL_ID: ContextVar[str | None] = ContextVar("modelgate_call_id", default=None)


class ModelGateError(RuntimeError):
    """ModelGate 不可用或返回能力不足时的显式错误。"""


@dataclass(frozen=True)
class ModelSpec:
    """ModelGate 提供的模型客观能力规格与统一输入预算。"""

    model: str
    context_window: int
    max_output_tokens: int
    tokenizer: str
    supports_vision: bool
    supports_tools: bool
    input_budget: int
    # /v1/models/spec 的可选 thinking.supported 能力；旧测试/旧网关响应缺省为支持。
    thinking_supported: bool = True


@dataclass(frozen=True)
class ModelOption:
    """ModelGate 模型目录中的一个可切换模型及厂商显示信息。"""

    model: str
    provider: str
    context_window: int
    max_output_tokens: int
    input_budget: int
    supports_vision: bool
    supports_tools: bool
    supports_thinking: bool


@dataclass(frozen=True)
class TokenizeResponse:
    """ModelGate /v1/tokenize 的标准化响应（上下文计量快照，不是 Usage）。"""

    model: str
    input_tokens: int
    context_window: int
    max_output_tokens: int
    tokenizer: str
    input_budget: int
    estimated: bool
    estimation_method: str
    message_tokens: tuple[int, ...]
    tool_tokens: int
    breakdown: dict[str, int]
    media_images: int = 0
    media_tokens: int = 0
    media_exact: bool = False


@dataclass(frozen=True)
class ContextTokenCount:
    """上下文计量快照与 UI 分类构成；由 ModelGate /v1/tokenize 唯一产生。"""

    total: int
    breakdown: dict[str, int]
    message_tokens: tuple[int, ...]
    tool_tokens: int
    media_images: int
    media_tokens: int
    estimated: bool
    estimation_method: str


class ModelGateApi(Protocol):
    """ModelGate HTTP 能力契约，便于测试注入同构客户端。"""

    async def run_usage(self, run_id: str) -> dict[str, Any]:
        """获取网关已记录的本轮累计 Usage 聚合。"""

    async def usage_for_runs(self, run_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """批量获取多个 Run 的累计 Usage 聚合。"""

    async def spec(self, model: str) -> ModelSpec:
        """查询模型规格与输入预算。"""

    async def list_models(self) -> tuple[ModelOption, ...]:
        """获取当前可切换的 ModelGate 模型目录。"""

    async def tokenize(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> TokenizeResponse:
        """计量消息与工具定义输入 Token（上下文快照口径）。"""


class ModelGateClient:
    """调用 ModelGate 的模型规格、上下文计量与 Usage 查询接口。"""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        timeout: float = 30.0,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """保存网关基础地址与凭据，并创建不启用重试的独立 HTTP 连接池。"""
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._client = httpx.AsyncClient(
            timeout=timeout,
            transport=transport,
            headers=self._headers(),
        )

    def _headers(self) -> dict[str, str]:
        """构造网关 RPC 共用的 JSON 请求头与可选鉴权头。"""
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def aclose(self) -> None:
        """关闭底层 HTTP 连接池。"""
        await self._client.aclose()

    async def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        """发送一次网关 HTTP 请求并把网络/协议错误统一收敛为 ModelGateError。"""
        if not self.base_url:
            raise ModelGateError("ModelGate base_url 未配置")
        try:
            response = await self._client.request(method, f"{self.base_url}{path}", **kwargs)
        except Exception as exc:  # noqa: BLE001 - 网络故障统一转为能力/可用性错误
            raise ModelGateError(f"ModelGate 不可用：{redact_log(str(exc))}") from exc
        if response.status_code != 200:
            detail = response.text.strip().replace("\n", " ")
            if len(detail) > 200:
                detail = detail[:200]
            raise ModelGateError(
                f"ModelGate 请求失败（HTTP {response.status_code}）：{redact_log(detail)}"
            )
        try:
            payload = response.json()
        except ValueError as exc:
            raise ModelGateError("ModelGate 返回了无法解析的 JSON") from exc
        if not isinstance(payload, dict):
            raise ModelGateError("ModelGate 返回结构不合法")
        return payload

    async def run_usage(self, run_id: str) -> dict[str, Any]:
        """按当前 API Key 查询单个 Run 的累计 Usage 聚合。"""
        return await self._request("GET", f"/usage/runs/{run_id}")

    async def usage_for_runs(self, run_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """批量查询多个 Run 的累计 Usage；客户端自动按 100 个 run_id 分批。"""
        unique = list(dict.fromkeys(run_id for run_id in run_ids if run_id))
        if not unique:
            return {}
        merged: dict[str, dict[str, Any]] = {}
        for start in range(0, len(unique), USAGE_QUERY_BATCH_SIZE):
            batch = unique[start : start + USAGE_QUERY_BATCH_SIZE]
            payload = await self._request("POST", "/usage/query", json={"run_ids": batch})
            runs = payload.get("runs")
            if not isinstance(runs, dict):
                raise ModelGateError("ModelGate 批量 Usage 响应缺少 runs 字段")
            for run_id, usage in runs.items():
                if isinstance(run_id, str) and isinstance(usage, dict):
                    merged[run_id] = usage
        return merged

    async def spec(self, model: str) -> ModelSpec:
        """查询模型规格；input_budget 缺失或非正数时显式失败。"""
        payload = await self._request("GET", "/models/spec", params={"model": model})
        try:
            thinking = payload.get("thinking")
            thinking_supported = True
            if thinking is not None:
                if not isinstance(thinking, dict) or not isinstance(thinking.get("supported"), bool):
                    raise TypeError("thinking.supported must be boolean")
                thinking_supported = thinking["supported"]
            return ModelSpec(
                model=str(payload["model"]),
                context_window=_positive_int(payload["context_window"], "context_window"),
                max_output_tokens=_positive_int(payload["max_output_tokens"], "max_output_tokens"),
                tokenizer=str(payload["tokenizer"]),
                supports_vision=bool(payload["supports_vision"]),
                supports_tools=bool(payload["supports_tools"]),
                input_budget=_positive_int(payload["input_budget"], "input_budget"),
                thinking_supported=thinking_supported,
            )
        except (KeyError, TypeError) as exc:
            raise ModelGateError("ModelGate 模型规格响应缺少必要字段") from exc

    async def list_models(self) -> tuple[ModelOption, ...]:
        """读取 /v1/models 目录并校验模型、Provider 与能力字段的运行时结构。"""
        payload = await self._request("GET", "/models")
        raw_models = payload.get("models")
        if not isinstance(raw_models, list):
            raise ModelGateError("ModelGate 模型列表响应缺少 models 字段")
        options: list[ModelOption] = []
        seen: set[str] = set()
        for raw in raw_models:
            if not isinstance(raw, dict):
                raise ModelGateError("ModelGate 模型列表条目必须为对象")
            try:
                model = raw["model"]
                provider = raw["provider"]
                if not isinstance(model, str) or not model.strip():
                    raise TypeError("model must be a non-empty string")
                if not isinstance(provider, str) or not provider.strip():
                    raise TypeError("provider must be a non-empty string")
                for key in ("supports_vision", "supports_tools", "supports_thinking"):
                    if not isinstance(raw[key], bool):
                        raise TypeError(f"{key} must be boolean")
                option = ModelOption(
                    model=model.strip(),
                    provider=provider.strip(),
                    context_window=_positive_int(raw["context_window"], "context_window"),
                    max_output_tokens=_positive_int(raw["max_output_tokens"], "max_output_tokens"),
                    input_budget=_positive_int(raw["input_budget"], "input_budget"),
                    supports_vision=raw["supports_vision"],
                    supports_tools=raw["supports_tools"],
                    supports_thinking=raw["supports_thinking"],
                )
            except (KeyError, TypeError) as exc:
                raise ModelGateError("ModelGate 模型列表响应缺少必要字段") from exc
            if option.model in seen:
                raise ModelGateError("ModelGate 模型列表包含重复模型")
            seen.add(option.model)
            options.append(option)
        return tuple(options)

    async def tokenize(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> TokenizeResponse:
        """调用 /v1/tokenize 获取上下文计量快照，并校验 input_budget 等必要字段。"""
        body: dict[str, Any] = {"model": model, "messages": messages}
        if tools:
            body["tools"] = tools
        payload = await self._request("POST", "/tokenize", json=body)
        try:
            raw_message_tokens = payload.get("message_tokens") or []
            if not isinstance(raw_message_tokens, list):
                raise TypeError("message_tokens must be a list")
            message_tokens = tuple(int(value) for value in raw_message_tokens)
            media = payload.get("media") if isinstance(payload.get("media"), dict) else {}
            input_tokens = int(payload["input_tokens"])
            return TokenizeResponse(
                model=str(payload["model"]),
                input_tokens=input_tokens,
                context_window=int(payload["context_window"]),
                max_output_tokens=int(payload["max_output_tokens"]),
                tokenizer=str(payload.get("tokenizer") or ""),
                input_budget=_positive_int(payload["input_budget"], "input_budget"),
                estimated=bool(payload.get("estimated", True)),
                estimation_method=str(payload.get("estimation_method") or ""),
                message_tokens=message_tokens,
                tool_tokens=int(payload.get("tool_tokens") or 0),
                breakdown=_parse_breakdown(payload.get("breakdown"), input_tokens),
                media_images=int(media.get("images") or 0),
                media_tokens=int(media.get("tokens") or 0),
                media_exact=bool(media.get("exact", False)),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ModelGateError("ModelGate Token 估算响应缺少必要字段") from exc


# 上下文构成固定六桶，由 ModelGate 唯一产出；键集合与求和都必须与网关契约一致。
_BREAKDOWN_KEYS = ("system", "tools", "summary", "user", "assistant", "tool_results")


def _parse_breakdown(value: Any, input_tokens: int) -> dict[str, int]:
    """校验 ModelGate 返回的 Token 构成：六键齐全、值为非负整数且总和等于 input_tokens。"""
    if not isinstance(value, dict) or set(value) != set(_BREAKDOWN_KEYS):
        raise TypeError("breakdown must contain exactly the six fixed keys")
    breakdown: dict[str, int] = {}
    for key in _BREAKDOWN_KEYS:
        tokens = value[key]
        if isinstance(tokens, bool) or not isinstance(tokens, int) or tokens < 0:
            raise TypeError(f"breakdown.{key} must be a non-negative integer")
        breakdown[key] = tokens
    if sum(breakdown.values()) != input_tokens:
        raise ValueError("breakdown sum must equal input_tokens")
    return breakdown


def _positive_int(value: Any, name: str) -> int:
    """校验字段为非布尔的正整数，否则抛出类型错误。"""
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise TypeError(f"{name} must be positive")
    return value


def _json_safe(value: Any) -> Any:
    """将不可 JSON 序列化的值转换为稳定字符串，避免序列化失败。"""
    try:
        json.dumps(value, ensure_ascii=False)
        return value
    except (TypeError, ValueError):
        return str(value)


def _content_for_tokenize(content: Any) -> Any:
    """把 LangChain 消息内容转换为 tokenize 协议块，剥离内联 Base64 与内部元数据。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return _json_safe(content)
    blocks: list[Any] = []
    for item in content:
        if isinstance(item, str):
            blocks.append({"type": "text", "text": item})
        elif isinstance(item, dict):
            kind = str(item.get("type") or "")
            if kind in {"text", "input_text", "output_text"}:
                blocks.append({"type": "text", "text": str(item.get("text") or "")})
            elif kind in {"image", "image_url", "input_image"}:
                # 不向 ModelGate 传输内联 Base64，仅保留多模态块类型用于固定口径估算。
                blocks.append({"type": "image_url"})
            elif kind in {"audio", "input_audio", "video", "file"}:
                blocks.append({"type": kind})
            else:
                cleaned = {key: _json_safe(value) for key, value in item.items() if key != "extras"}
                blocks.append(cleaned)
        else:
            blocks.append({"type": "text", "text": str(item)})
    return blocks


def serialize_message(message: BaseMessage) -> dict[str, Any]:
    """把 LangChain 消息转换为 ModelGate tokenize 接受的 OpenAI 风格结构。"""
    if isinstance(message, SystemMessage):
        role = "system"
    elif isinstance(message, HumanMessage):
        role = "user"
    elif isinstance(message, ToolMessage):
        role = "tool"
    elif isinstance(message, AIMessage):
        role = "assistant"
    else:
        role = "user"
    payload: dict[str, Any] = {"role": role}
    content = _content_for_tokenize(message.content)
    if content not in ("", None, []):
        payload["content"] = content
    name = getattr(message, "name", None)
    if name:
        payload["name"] = str(name)
    if isinstance(message, AIMessage):
        if message.tool_calls:
            payload["tool_calls"] = [
                {
                    "id": str(call.get("id") or ""),
                    "type": "function",
                    "function": {
                        "name": str(call.get("name") or ""),
                        "arguments": json.dumps(
                            call.get("args") or {}, ensure_ascii=False, default=str,
                        ),
                    },
                }
                for call in message.tool_calls
            ]
        for key in ("reasoning_content", "reasoning", "function_call", "refusal"):
            value = message.additional_kwargs.get(key)
            if value is not None:
                payload[key] = _json_safe(value)
    if isinstance(message, ToolMessage) and message.tool_call_id:
        payload["tool_call_id"] = message.tool_call_id
    # 摘要消息按角色仍是 user，只有显式 category 才能让网关把它计入 summary 桶。
    if isinstance(message, HumanMessage) and message.additional_kwargs.get("lc_source") == "summarization":
        payload["category"] = "summary"
    return payload


def serialize_tool(tool: BaseTool | dict[str, Any]) -> dict[str, Any]:
    """把工具对象转换为 OpenAI tools 定义，仅用于上下文计量序列化。"""
    if isinstance(tool, dict):
        return _json_safe(tool)
    try:
        return convert_to_openai_tool(tool)
    except Exception:  # noqa: BLE001 - 无法转换 Schema 时仍给出最小结构
        return {
            "type": "function",
            "function": {"name": str(getattr(tool, "name", "tool")), "parameters": {}},
        }


class ModelRuntime:
    """持有 ModelGate 模型规格与计量客户端，提供仅缓存 RPC 结果的上下文计量入口。"""

    def __init__(self, spec: ModelSpec, client: ModelGateApi) -> None:
        """绑定模型规格与网关客户端，并校验网关已提供正数输入预算。"""
        self.spec = spec
        self.client = client
        # 仅缓存 /v1/tokenize RPC 结果，减少同一上下文的重复计量请求，不缓存或累计 Usage。
        self._cache: dict[str, TokenizeResponse] = {}
        if spec.input_budget <= 0:
            raise ModelGateError(
                "ModelGate 模型规格缺少有效输入预算，请检查模型规格配置"
            )

    @property
    def input_budget(self) -> int:
        """当前模型可用输入预算，完全由 ModelGate 模型规格提供。"""
        return self.spec.input_budget

    async def _tokenize_cached(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> TokenizeResponse:
        """按规范化内容摘要缓存 ModelGate /v1/tokenize 结果，失败不写入缓存也不回退估算。"""
        canonical = json.dumps(
            {"model": self.spec.model, "messages": messages, "tools": tools},
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
        key = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        cached = self._cache.get(key)
        if cached is not None:
            return cached
        result = await self.client.tokenize(self.spec.model, messages, tools)
        if len(self._cache) >= 512:
            self._cache.clear()
        self._cache[key] = result
        return result

    async def tokenize_context(
        self,
        messages: Sequence[BaseMessage],
        *,
        system_message: SystemMessage | None = None,
        tools: Sequence[BaseTool | dict[str, Any]] = (),
    ) -> ContextTokenCount:
        """通过 ModelGate 计量当前消息、系统提示词与工具定义，直接采用网关返回的构成快照。"""
        serialized: list[dict[str, Any]] = []
        if system_message is not None:
            serialized.append(serialize_message(system_message))
        for message in messages:
            serialized.append(serialize_message(message))
        serialized_tools = [serialize_tool(tool) for tool in tools or ()]
        result = await self._tokenize_cached(serialized, serialized_tools)
        if len(result.message_tokens) != len(serialized):
            raise ModelGateError("ModelGate 返回的逐条消息 Token 数量与请求不一致")
        offset = 1 if system_message is not None else 0
        return ContextTokenCount(
            total=result.input_tokens,
            breakdown=dict(result.breakdown),
            message_tokens=result.message_tokens[offset:],
            tool_tokens=result.tool_tokens,
            media_images=result.media_images,
            media_tokens=result.media_tokens,
            estimated=result.estimated,
            estimation_method=result.estimation_method,
        )

    async def tokenize_messages(
        self,
        messages: Sequence[BaseMessage],
        *,
        tools: Sequence[BaseTool | dict[str, Any]] = (),
    ) -> tuple[int, tuple[int, ...]]:
        """只计量消息序列（可附带工具）并返回逐条消息 Token，供摘要切分复用。"""
        result = await self.tokenize_context(messages, tools=tools)
        return result.total, result.message_tokens

    async def tokenize_text(self, text: str) -> int:
        """计量一段纯文本（摘要输入收敛使用），复用同一条 ModelGate Token API。"""
        result = await self._tokenize_cached(
            [{"role": "user", "content": text}],
            [],
        )
        return result.input_tokens


_default_runtime: ModelRuntime | None = None


def set_default_model_runtime(runtime: ModelRuntime | None) -> None:
    """注册进程级当前模型运行时，供运行时策略与路由响应读取模型规格。"""
    global _default_runtime
    _default_runtime = runtime


def get_default_model_runtime() -> ModelRuntime:
    """读取已加载的模型运行时；未初始化时显式失败而不是回退到本地估算。"""
    if _default_runtime is None:
        raise ModelGateError("ModelGate 模型规格尚未加载")
    return _default_runtime


def clear_default_model_runtime() -> None:
    """清空默认运行时，供测试隔离与配置重载使用。"""
    global _default_runtime
    _default_runtime = None


async def close_model_runtime(runtime: ModelRuntime | None) -> None:
    """关闭运行时持有的 ModelGate HTTP 客户端连接池。"""
    if runtime is None:
        return
    close = getattr(runtime.client, "aclose", None)
    if close is not None:
        await close()


async def load_model_runtime(cfg: AppSettings) -> ModelRuntime:
    """按主模型端点配置向 ModelGate 查询模型规格并构建运行时。"""
    endpoint = cfg.agent.llm
    client = ModelGateClient(base_url=endpoint.base_url, api_key=endpoint.api_key)
    try:
        spec = await client.spec(endpoint.model)
    except Exception:
        await client.aclose()
        raise
    return ModelRuntime(spec, client)
