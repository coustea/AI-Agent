"""测试专用 ModelGate 客户端与同步计量替身：仅在测试中模拟远程 Token/Usage RPC，不进入生产代码。"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from typing import Any

from langchain_core.messages import BaseMessage, convert_to_messages

from app.agent.runtime.model_gate import (
    ModelGateError,
    ModelOption,
    ModelRuntime,
    ModelSpec,
    TokenizeResponse,
    set_default_model_runtime,
)


def _text_tokens(text: str) -> int:
    """按简单启发式估算文本 Token，仅供测试替身构造可控计量结果。"""
    non_ascii = sum(not ch.isascii() for ch in text)
    return math.ceil((len(text) - non_ascii) / 4 + non_ascii * 1.5)


def _count_content(content: Any, supports_vision: bool) -> tuple[int, int, int]:
    """模拟网关对文本/图片内容块的计量口径，返回 (总 Token, 图片数, 媒体 Token)。"""
    if content is None:
        return 0, 0, 0
    if isinstance(content, str):
        return _text_tokens(content), 0, 0
    if not isinstance(content, list):
        return _text_tokens(json.dumps(content, ensure_ascii=False, sort_keys=True, default=str)), 0, 0
    total = images = media_tokens = 0
    for block in content:
        if isinstance(block, str):
            total += _text_tokens(block)
        elif isinstance(block, dict):
            kind = str(block.get("type") or "")
            if kind in {"image", "image_url", "input_image"}:
                if supports_vision:
                    images += 1
                    media_tokens += 1024
                    total += 1024
            elif kind in {"text", "input_text", "output_text"}:
                total += _text_tokens(str(block.get("text") or ""))
            elif kind in {"audio", "input_audio", "video"}:
                continue
            else:
                cleaned = {k: v for k, v in block.items() if k != "extras"}
                total += _text_tokens(json.dumps(cleaned, ensure_ascii=False, sort_keys=True, default=str))
        else:
            total += _text_tokens(str(block))
    return total, images, media_tokens


def capture_correlation_headers(headers: dict[str, str]) -> dict[str, str | None]:
    """从请求头映射中提取 X-Run-ID/X-Call-ID，供测试断言物理调用关联。"""
    lowered = {key.lower(): value for key, value in headers.items()}
    return {"x-run-id": lowered.get("x-run-id"), "x-call-id": lowered.get("x-call-id")}


def _empty_usage() -> dict[str, Any]:
    """构造尚未登记任何模型调用时的 RunUsage 空聚合。"""
    return {
        "model_calls": 0,
        "pending_calls": 0,
        "unknown_calls": 0,
        "input_tokens": None,
        "output_tokens": None,
        "total_tokens": None,
        "cached_tokens": 0,
        "complete": False,
        "usage_source": "unknown",
    }


class FakeTokenClient:
    """实现 ModelGateApi 协议的测试替身，模拟模型规格、Token 计量与 Usage 查询。"""

    def __init__(self, spec: ModelSpec) -> None:
        """保存测试模型规格并准备调用记录与可注入的 RunUsage 映射。"""
        self.spec = spec
        # 旧 tokenize 调用记录保持 (model, messages, tools) 形态，便于既有断言复用。
        self.calls: list[tuple[str, list[dict[str, Any]], list[dict[str, Any]]]] = []
        # 统一的 RPC 调用记录，包含方法、参数与可选 headers，供 call_id/run_id 关联断言使用。
        self.requests: list[dict[str, Any]] = []
        # 按 run_id 返回的 RunUsage；default_usage 非空时对任意 run_id 返回同一聚合。
        self.usage_by_run: dict[str, dict[str, Any]] = {}
        self.default_usage: dict[str, Any] | None = None
        self.usage_error: ModelGateError | None = None
        self.tokenize_error: ModelGateError | None = None
        # 模型目录替身：默认仅包含自身规格所属模型，测试可覆盖以模拟多模型切换。
        self.model_options: tuple[ModelOption, ...] = (
            ModelOption(
                model=spec.model,
                provider="test",
                context_window=spec.context_window,
                max_output_tokens=spec.max_output_tokens,
                input_budget=spec.input_budget,
                supports_vision=spec.supports_vision,
                supports_tools=spec.supports_tools,
                supports_thinking=spec.thinking_supported,
            ),
        )

    def _record(self, method: str, **params: Any) -> None:
        """记录一次测试替身调用，允许断言请求参数与关联头。"""
        self.requests.append({"method": method, **params})

    async def run_usage(self, run_id: str) -> dict[str, Any]:
        """按 run_id 返回测试预设的 RunUsage 聚合，或显式注入的网关故障。"""
        self._record("run_usage", run_id=run_id)
        if self.usage_error is not None:
            raise self.usage_error
        if run_id in self.usage_by_run:
            return dict(self.usage_by_run[run_id])
        if self.default_usage is not None:
            return dict(self.default_usage)
        return _empty_usage()

    async def usage_for_runs(self, run_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
        """批量返回测试预设的 RunUsage，仅包含有记录的 run_id。"""
        self._record("usage_for_runs", run_ids=list(run_ids))
        if self.usage_error is not None:
            raise self.usage_error
        if self.default_usage is not None:
            return {run_id: dict(self.default_usage) for run_id in run_ids}
        return {
            run_id: dict(self.usage_by_run[run_id])
            for run_id in run_ids
            if run_id in self.usage_by_run
        }

    async def spec(self, model: str) -> ModelSpec:
        """返回初始化时绑定的测试模型规格。"""
        self._record("spec", model=model)
        return self.spec

    async def list_models(self) -> tuple[ModelOption, ...]:
        """返回测试预置的模型目录；生产实现从 ModelGate /v1/models 解析。"""
        self._record("list_models")
        return self.model_options

    async def tokenize(
        self,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> TokenizeResponse:
        """模拟 ModelGate /v1/tokenize 的消息与工具计量响应。"""
        self._record("tokenize", model=model, messages=messages, tools=tools)
        if self.tokenize_error is not None:
            raise self.tokenize_error
        self.calls.append((model, messages, tools))
        message_tokens: list[int] = []
        breakdown = {"system": 0, "tools": 0, "summary": 0, "user": 0, "assistant": 0, "tool_results": 0}
        images = media_tokens = 0
        for message in messages:
            total = 12 + _text_tokens(f"{message.get('role', '')} {message.get('name', '')}")
            content_tokens, count_images, media = _count_content(
                message.get("content"), self.spec.supports_vision,
            )
            total += content_tokens
            images += count_images
            media_tokens += media
            for key in (
                "tool_calls",
                "reasoning_content",
                "reasoning",
                "function_call",
                "refusal",
                "tool_call_id",
            ):
                value = message.get(key)
                if value is None:
                    continue
                if isinstance(value, str):
                    total += _text_tokens(value)
                else:
                    total += _text_tokens(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))
            message_tokens.append(total)
            breakdown[_fake_breakdown_category(message)] += total
        tool_tokens = sum(
            _text_tokens(json.dumps(tool, ensure_ascii=False, sort_keys=True, default=str))
            for tool in tools
        )
        breakdown["tools"] = tool_tokens
        return TokenizeResponse(
            model=self.spec.model,
            input_tokens=sum(message_tokens) + tool_tokens,
            context_window=self.spec.context_window,
            max_output_tokens=self.spec.max_output_tokens,
            tokenizer=self.spec.tokenizer,
            input_budget=self.spec.input_budget,
            estimated=True,
            estimation_method=self.spec.tokenizer + ("+fixed_media" if media_tokens else ""),
            message_tokens=tuple(message_tokens),
            tool_tokens=tool_tokens,
            media_images=images,
            media_tokens=media_tokens,
            media_exact=False,
            breakdown=breakdown,
        )


def _fake_breakdown_category(payload: dict[str, Any]) -> str:
    """测试侧复刻 ModelGate 的归类规则：显式 summary 优先，其余按 role 归类。"""
    if payload.get("category") == "summary":
        return "summary"
    role = str(payload.get("role") or "").strip()
    if role == "system":
        return "system"
    if role == "assistant":
        return "assistant"
    if role == "tool":
        return "tool_results"
    return "user"


def make_runtime(
    *,
    model: str = "test/model",
    context_window: int = 204800,
    max_output_tokens: int = 32768,
    supports_vision: bool = True,
    supports_tools: bool = True,
    tokenizer: str = "heuristic",
    input_budget: int | None = None,
    thinking_supported: bool = True,
) -> ModelRuntime:
    """构造测试运行时；输入预算默认取窗口减输出上限，模拟网关给定的正数预算。"""
    budget = input_budget if input_budget is not None else max(1, context_window - max_output_tokens)
    spec = ModelSpec(
        model=model,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        tokenizer=tokenizer,
        supports_vision=supports_vision,
        supports_tools=supports_tools,
        input_budget=budget,
        thinking_supported=thinking_supported,
    )
    return ModelRuntime(spec, FakeTokenClient(spec))


def install_runtime(
    *,
    context_window: int = 204800,
    max_output_tokens: int = 32768,
    supports_vision: bool = True,
    supports_tools: bool = True,
    input_budget: int | None = None,
) -> ModelRuntime:
    """为当前测试设置自定义上下文预算与视觉能力的 ModelGate 运行时。"""
    runtime = make_runtime(
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        supports_vision=supports_vision,
        supports_tools=supports_tools,
        input_budget=input_budget,
    )
    set_default_model_runtime(runtime)
    return runtime


def _message_token_count(message: dict[str, Any], supports_vision: bool) -> tuple[int, int, int]:
    """按与 FakeTokenClient 相同口径计算单条序列化消息 Token。"""
    total = 12 + _text_tokens(f"{message.get('role', '')} {message.get('name', '')}")
    content_tokens, images, media_tokens = _count_content(message.get("content"), supports_vision)
    total += content_tokens
    for key in (
        "tool_calls",
        "reasoning_content",
        "reasoning",
        "function_call",
        "refusal",
        "tool_call_id",
    ):
        value = message.get(key)
        if value is None:
            continue
        if isinstance(value, str):
            total += _text_tokens(value)
        else:
            total += _text_tokens(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str))
    return total, images, media_tokens


def fake_tokenize_breakdown(
    messages: Any,
    *,
    system_message: Any = None,
    tools: Any = (),
    image_inputs: bool = True,
    image_capable: bool | None = None,
) -> dict[str, int]:
    """测试侧同步分类计数：按序列化后的 role/category 模拟 ModelGate 的构成拆分，不进入生产代码。"""
    from app.agent.runtime.model_gate import serialize_message, serialize_tool

    capable = image_inputs if image_capable is None else image_capable
    items = convert_to_messages(list(messages))
    serialized: list[dict[str, Any]] = []
    if system_message is not None:
        sys_messages = convert_to_messages([system_message])
        serialized.append(serialize_message(sys_messages[0]))
    for message in items:
        serialized.append(serialize_message(message))
    breakdown = {
        "system": 0,
        "tools": 0,
        "summary": 0,
        "user": 0,
        "assistant": 0,
        "tool_results": 0,
    }
    for payload in serialized:
        tokens, _, _ = _message_token_count(payload, capable)
        breakdown[_fake_breakdown_category(payload)] += tokens
    for tool in tools or ():
        tool_payload = serialize_tool(tool)
        breakdown["tools"] += _text_tokens(
            json.dumps(tool_payload, ensure_ascii=False, sort_keys=True, default=str)
        )
    return breakdown


def fake_tokenize_total(
    messages: Any,
    *,
    system_message: Any = None,
    tools: Any = (),
    image_inputs: bool = True,
) -> int:
    """测试侧同步总 Token 计数。"""
    return sum(fake_tokenize_breakdown(
        messages,
        system_message=system_message,
        tools=tools,
        image_inputs=image_inputs,
    ).values())
