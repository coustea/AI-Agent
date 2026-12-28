"""测试专用模型运行时替身：保存目录能力快照与测试凭据，不发起外部网络请求。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.execution.contracts import (
    AgentOutput,
    ChatPrincipal,
)
from app.agent.llm import ModelCapabilities, ModelRuntime
from app.chat_records import MessageHistory, MessageRow, text_blocks

_default_runtime: ModelRuntime | None = None


def set_default_model_runtime(runtime: ModelRuntime | None) -> None:
    """测试夹具专用：注册默认运行时，生产代码不得调用。"""
    global _default_runtime
    _default_runtime = runtime


def get_default_model_runtime() -> ModelRuntime:
    """测试夹具专用：读取默认运行时替身；生产路径不会调用。"""
    if _default_runtime is None:
        raise RuntimeError("测试默认模型运行时尚未安装")
    return _default_runtime


def clear_default_model_runtime() -> None:
    """测试夹具专用：清空默认运行时以隔离用例。"""
    global _default_runtime
    _default_runtime = None


def make_capabilities(
    *,
    vision: bool = True,
    context_window: int = 204800,
    max_output_tokens: int = 32768,
    input_budget: int | None = None,
) -> ModelCapabilities:
    """构造默认或指定视觉能力、窗口与预算上限，供运行时与上下文测试使用。"""
    resolved_budget = (
        input_budget
        if input_budget is not None
        else max(1, int(context_window * 0.95) - max_output_tokens)
    )
    return ModelCapabilities(
        vision=vision,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_budget=resolved_budget,
    )


def make_runtime(
    *,
    model: str = "test/model",
    api_key: str = "test-only",
    base_url: str = "http://test.local/v1",
    capabilities: ModelCapabilities | None = None,
) -> ModelRuntime:
    """构造单模型测试运行时；目录能力默认包含视觉输入，可按用例覆盖。"""
    resolved = capabilities or make_capabilities()
    return ModelRuntime(model, api_key=api_key, base_url=base_url, catalog={model: resolved})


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
    return MessageHistory(
        messages=tuple(items),
        attachments={},
        turn_id=turn_id,
    )


@asynccontextmanager
async def open_tutor_run(
    agent: Any,
    messages: list[Any],
    *,
    principal: ChatPrincipal,
    runtime: ModelRuntime | None = None,
    reasoning: str = "off",
    run_id: str = "test-run",
    text_budget: int = 20000,
):
    """临时注入测试运行时并打开一轮 TutorAgent 执行上下文。"""
    from dataclasses import replace

    from app.agent.roles import tutor as tutor_module

    selected = runtime or get_default_model_runtime()
    original_builder = tutor_module.build_model_runtime
    original_cfg = agent.cfg

    def fake_build_runtime(_cfg: Any = None, *, selected_model: str | None = None) -> ModelRuntime:
        """返回测试预置的模型运行时。"""
        return selected

    tutor_module.build_model_runtime = fake_build_runtime
    agent.cfg = replace(
        agent.cfg,
        llm=replace(
            agent.cfg.llm,
            base_url=selected.base_url or agent.cfg.llm.base_url or "http://test.local/v1",
            api_key=selected.api_key or "test-only",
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
        tutor_module.build_model_runtime = original_builder
        agent.cfg = original_cfg


async def stream_tutor(
    agent: Any,
    messages: list[Any],
    *,
    principal: ChatPrincipal,
    runtime: ModelRuntime | None = None,
    reasoning: str = "off",
    run_id: str = "test-run",
    text_budget: int = 20000,
) -> AsyncIterator[AgentOutput]:
    """用测试运行时打开一轮 Agent 并直接流式产出输出。"""
    async with open_tutor_run(
        agent,
        messages,
        principal=principal,
        runtime=runtime,
        reasoning=reasoning,
        run_id=run_id,
        text_budget=text_budget,
    ) as run:
        async for output in run.stream():
            yield output
