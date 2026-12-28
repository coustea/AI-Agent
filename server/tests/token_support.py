"""测试专用模型目录与规格替身：离线提供标准模型快照，不发起外部网络请求。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Any

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from app.agent.execution.contracts import AgentOutput, ChatPrincipal
from app.agent.llm import ModelCatalog, ModelSpec
from app.chat_records import MessageHistory, MessageRow, text_blocks

_default_catalog: ModelCatalog | None = None


def make_model_spec(
    *,
    model: str = "test/model",
    owned_by: str = "test",
    vision: bool = True,
    context_window: int = 204800,
    max_output_tokens: int = 32768,
    input_budget: int | None = None,
    reasoning_modes: tuple[str, ...] | None = ("none", "low", "high", "xhigh"),
) -> ModelSpec:
    """构造测试用模型规格，默认支持视觉与标准思考档位。"""
    resolved_budget = (
        input_budget
        if input_budget is not None
        else max(1, context_window - max_output_tokens)
    )
    return ModelSpec(
        id=model,
        owned_by=owned_by,
        vision=vision,
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        input_budget=resolved_budget,
        reasoning_modes=reasoning_modes,
    )


def make_catalog(
    *specs: ModelSpec,
    default_model: str = "",
) -> ModelCatalog:
    """构造测试用模型目录快照。"""
    items = specs or (make_model_spec(),)
    return ModelCatalog(models=tuple(items), default_model=default_model or items[0].id)


def set_default_model_catalog(catalog: ModelCatalog | None) -> None:
    """测试夹具专用：注册默认测试模型目录。"""
    global _default_catalog
    _default_catalog = catalog


def get_default_model_catalog() -> ModelCatalog:
    """测试夹具专用：读取默认测试模型目录。"""
    if _default_catalog is None:
        raise RuntimeError("测试默认模型目录尚未安装")
    return _default_catalog


def clear_default_model_catalog() -> None:
    """测试夹具专用：清空默认测试模型目录。"""
    global _default_catalog
    _default_catalog = None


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
    catalog: ModelCatalog | None = None,
    reasoning: str = "off",
    run_id: str = "test-run",
    text_budget: int = 20000,
):
    """临时注入测试模型目录并打开一轮 TutorAgent 执行上下文。"""
    from app.agent.roles import tutor as tutor_module

    selected_catalog = catalog or get_default_model_catalog()
    original_fetcher = tutor_module.fetch_model_catalog
    original_cfg = agent.cfg

    async def fake_fetch_catalog(_cfg: Any = None) -> ModelCatalog:
        """返回测试预置的模型目录。"""
        return selected_catalog

    tutor_module.fetch_model_catalog = fake_fetch_catalog
    agent.cfg = replace(
        agent.cfg,
        llm=replace(
            agent.cfg.llm,
            base_url=agent.cfg.llm.base_url or "http://test.local/v1",
            api_key=agent.cfg.llm.api_key or "test-only",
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
        tutor_module.fetch_model_catalog = original_fetcher
        agent.cfg = original_cfg


async def stream_tutor(
    agent: Any,
    messages: list[Any],
    *,
    principal: ChatPrincipal,
    catalog: ModelCatalog | None = None,
    reasoning: str = "off",
    run_id: str = "test-run",
    text_budget: int = 20000,
) -> AsyncIterator[AgentOutput]:
    """用测试目录打开一轮 Agent 并直接流式产出输出。"""
    async with open_tutor_run(
        agent,
        messages,
        principal=principal,
        catalog=catalog,
        reasoning=reasoning,
        run_id=run_id,
        text_budget=text_budget,
    ) as run:
        async for output in run.stream():
            yield output
