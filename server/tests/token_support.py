"""测试专用模型注册表与规格替身：离线提供模型目录快照，不发起外部网络请求。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.execution.contracts import AgentOutput, ChatPrincipal
from app.chat_records import MessageHistory, MessageRow, text_blocks
from app.config import models as model_config
from app.config.models import ModelRegistry, ModelSpec

DEFAULT_REASONING: dict[str, dict[str, Any]] = {
    "off": {"reasoning_effort": "none"},
    "low": {"reasoning_effort": "low"},
    "high": {"reasoning_effort": "high"},
    "max": {"reasoning_effort": "xhigh"},
}

_default_registry: ModelRegistry | None = None


def make_model_spec(
    *,
    model: str = "test/model",
    provider: str = "test",
    vision: bool = True,
    context_window: int = 204800,
    max_output_tokens: int = 32768,
    reasoning: Mapping[str, dict[str, Any]] | None = None,
) -> ModelSpec:
    """构造测试用模型规格，默认支持视觉与四个规范思考档位。"""
    return ModelSpec(
        id=model,
        provider=provider,
        upstream_model=model,
        base_url="http://test.local/v1",
        api_key="test-only",
        vision=vision,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        output_limit_field="",
        stream_usage=True,
        reasoning=DEFAULT_REASONING if reasoning is None else reasoning,
        timeout_seconds=300.0,
        max_retries=3,
    )


def make_registry(*specs: ModelSpec) -> ModelRegistry:
    """构造测试用模型注册表。"""
    items = specs or (make_model_spec(),)
    return ModelRegistry(models=tuple(items))


def set_default_model_registry(registry: ModelRegistry | None) -> None:
    """测试夹具专用：注册默认测试模型注册表。"""
    global _default_registry
    _default_registry = registry


def get_default_model_registry() -> ModelRegistry:
    """测试夹具专用：读取默认测试模型注册表。"""
    if _default_registry is None:
        raise RuntimeError("测试默认模型注册表尚未安装")
    return _default_registry


def clear_default_model_registry() -> None:
    """测试夹具专用：清空默认测试模型注册表。"""
    global _default_registry
    _default_registry = None


def history_from_messages(messages: list[Any]) -> MessageHistory:
    """把测试直接构造的 LangChain 消息列表转为消息历史快照。"""
    items: list[MessageRow] = []
    turn_id = 0
    for index, message in enumerate(messages, start=1):
        if isinstance(message, HumanMessage):
            role = "user"
            turn_id += 1
        elif isinstance(message, AIMessage):
            role = "assistant"
        elif isinstance(message, ToolMessage):
            role = "tool"
        else:
            role = str(getattr(message, "type", "user"))
        items.append(MessageRow(
            id=index,
            turn_id=turn_id,
            role=role,
            content_blocks=text_blocks(str(message.text)),
            tool_calls=tuple(getattr(message, "tool_calls", ()) or ()),
            tool_call_id=str(getattr(message, "tool_call_id", "") or ""),
            tool_name=str(getattr(message, "name", "") or ""),
            status="completed",
        ))
    return MessageHistory(messages=tuple(items), attachments={}, turn_id=turn_id)


@asynccontextmanager
async def open_tutor_run(
    agent: Any,
    messages: list[Any],
    *,
    principal: ChatPrincipal,
    registry: ModelRegistry | None = None,
    reasoning: str = "off",
    run_id: str = "test-run",
    text_budget: int = 20000,
):
    """临时注入测试模型注册表与配置模型 ID 并打开一轮 TutorAgent 执行上下文。"""
    selected_registry = registry or get_default_model_registry()
    main_spec = selected_registry.models[0]
    vision_spec = next((spec for spec in selected_registry.models if spec.vision), main_spec)
    original_registry = model_config.REGISTRY
    original_cfg = agent.cfg
    model_config.REGISTRY = selected_registry
    agent.cfg = replace(
        original_cfg,
        agent=replace(
            original_cfg.agent,
            model=main_spec.id,
            vision=replace(original_cfg.agent.vision, model=vision_spec.id),
        ),
    )
    try:
        async with agent.create_run(
            history_from_messages(messages),
            principal=principal,
            text_budget=text_budget,
            reasoning=reasoning,
            run_id=run_id,
        ) as run:
            yield run
    finally:
        agent.cfg = original_cfg
        model_config.REGISTRY = original_registry


async def stream_tutor(
    agent: Any,
    messages: list[Any],
    *,
    principal: ChatPrincipal,
    registry: ModelRegistry | None = None,
    reasoning: str = "off",
    run_id: str = "test-run",
    text_budget: int = 20000,
) -> AsyncIterator[AgentOutput]:
    """用测试注册表打开一轮 Agent 并直接流式产出输出。"""
    async with open_tutor_run(
        agent,
        messages,
        principal=principal,
        registry=registry,
        reasoning=reasoning,
        run_id=run_id,
        text_budget=text_budget,
    ) as run:
        async for output in run.stream():
            yield output
