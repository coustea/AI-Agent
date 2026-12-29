"""装配单主 Agent，组合标准 OpenAI 模型客户端、原生工具集与 4 层通用执行栈。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import replace
from typing import Any

from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph

from app.agent.execution.contracts import (
    AgentOutput,
    AgentRunContext,
    ChatPrincipal,
)
from app.agent.execution.errors import ContextCapacityError, format_tool_error
from app.agent.execution.history import build_history
from app.agent.execution.middleware import RunExecutionMiddleware
from app.agent.execution.stream import stream_graph
from app.agent.llm import (
    ModelSpec,
    ReasoningInput,
    create_chat_model,
    resolve_user_model,
)
from app.agent.mcp.middleware import MCPToolsMiddleware
from app.agent.mcp.runtime import MCPRuntime, mcp_policy_for
from app.agent.prompts.loader import build_system_prompt
from app.agent.sandbox import ProcessTracker, SandboxPolicy, build_backend
from app.agent.token import estimate_input
from app.agent.tools.attachments import list_attachments, read_document
from app.agent.tools.knowledge_search import search_knowledge
from app.agent.tools.vision import review
from app.agent.tools.web_fetch import webfetch
from app.agent.tools.web_search import web_search
from app.agent.tools.workspace import WORKSPACE_TOOLS
from app.chat_records import MessageHistory
from app.config import models
from app.config.config import AppSettings


def build_tutor_prompt_and_tools(
    run_ctx: AgentRunContext,
) -> tuple[str, list[BaseTool]]:
    """装配单主 Agent 的单一纯字符串系统提示词与工具列表。"""
    cfg = run_ctx.cfg
    system_prompt = build_system_prompt(cfg.skills_dir)
    tools: list[BaseTool] = [*WORKSPACE_TOOLS, search_knowledge, webfetch, review]
    if cfg.search.api_key:
        tools.append(web_search)
    if run_ctx.history is not None and run_ctx.history.attachments:
        tools.extend([list_attachments, read_document])
    tools.extend(run_ctx.extra_tools)
    return system_prompt, tools


def build_tutor_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
    *,
    token_breakdown: Sequence[dict[str, Any]] = (),
) -> CompiledStateGraph[Any, Any]:
    """使用本轮模型显式装配单主 Agent 及精简 4 层通用中间件栈。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    if run_ctx.backend is None:
        policy = SandboxPolicy.from_settings(run_ctx.principal, cfg)
        backend = build_backend(
            policy,
            shell_timeout=execution.shell_timeout,
            process_tracker=run_ctx.process_tracker,
        )
        run_ctx = replace(run_ctx, backend=backend)

    system_prompt, tools = build_tutor_prompt_and_tools(run_ctx)
    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(
            run_limit=execution.max_model_calls,
            exit_behavior="error",
        ),
        RunExecutionMiddleware(run_ctx, breakdown=token_breakdown),
        ToolErrorMiddleware(on_error=format_tool_error),
    ]
    if run_ctx.mcp_session is not None:
        mcp_policy = mcp_policy_for(cfg)
        if mcp_policy is not None:
            middleware.append(MCPToolsMiddleware(run_ctx.mcp_session, mcp_policy))

    return create_agent(
        model=model,
        tools=tools,
        middleware=middleware,
        name="tutor",
        system_prompt=system_prompt,
        context_schema=ChatPrincipal,
    )


class TutorRun:
    """单轮已装配好的主 Agent：持有图、上下文消息与初始上下文估算快照。"""

    def __init__(
        self,
        *,
        graph: CompiledStateGraph[Any, Any],
        messages: list[BaseMessage],
        principal: ChatPrincipal,
        cfg: AppSettings,
        context_snapshot: dict[str, Any],
    ) -> None:
        """保存本轮已构建的图、历史消息与运行开始时的输入估算快照。"""
        self._graph = graph
        self._messages = messages
        self._principal = principal
        self._cfg = cfg
        self._context_snapshot = context_snapshot

    @property
    def context_snapshot(self) -> dict[str, Any]:
        """返回运行开始时一次性估算的上下文快照。"""
        return dict(self._context_snapshot)

    async def stream(self) -> AsyncIterator[AgentOutput]:
        """流式产出本轮实时事件、完成消息与唯一终态。"""
        async with aclosing(stream_graph(
            self._graph,
            self._messages,
            principal=self._principal,
            cfg=self._cfg,
        )) as outputs:
            async for output in outputs:
                yield output


class TutorAgent:
    """装配每轮主 Agent 图与进程级 MCP 运行时。"""

    def __init__(
        self,
        *,
        cfg: AppSettings,
        mcp: MCPRuntime | None = None,
        extra_tools: tuple[BaseTool, ...] = (),
        model_selector: Callable[[str], Awaitable[str | None]] | None = None,
    ) -> None:
        """保存配置、MCP 运行时、额外工具与用户模型选择器。"""
        self.cfg = cfg
        self.mcp = mcp
        self.extra_tools = tuple(extra_tools)
        self._model_selector = model_selector

    @property
    def enabled(self) -> bool:
        """判断 models.json 中是否存在可用模型。"""
        return bool(models.REGISTRY.models)

    async def resolve_model(self, user_id: str) -> ModelSpec:
        """读取模型选择并解析当前用户本轮应使用的模型规格。"""
        selected = await self._model_selector(user_id) if self._model_selector is not None else None
        return resolve_user_model(selected, self.cfg.agent.model)

    async def resolve_model_spec(self, user_id: str) -> ModelSpec:
        """仅返回当前用户的活动模型规格，供后台画像更新等轻量调用使用。"""
        return await self.resolve_model(user_id)

    @asynccontextmanager
    async def create_run(
        self,
        history: MessageHistory,
        *,
        principal: ChatPrincipal,
        text_budget: int,
        reasoning: ReasoningInput,
        run_id: str,
    ) -> AsyncIterator[TutorRun]:
        """解析本轮模型、估算一次输入 Token 并装配图，退出时回收子进程。"""
        spec = await self.resolve_model(principal.user_id)
        selected_model = create_chat_model(
            spec,
            streaming=True,
            reasoning=reasoning,
            run_id=run_id,
        )
        process_tracker = ProcessTracker()
        policy = SandboxPolicy.from_settings(principal, self.cfg)
        backend = build_backend(
            policy,
            shell_timeout=self.cfg.agent.execution.shell_timeout,
            process_tracker=process_tracker,
        )
        try:
            async with AsyncExitStack() as stack:
                session = (
                    self.mcp.open_session(principal.workspace_dir, sandbox_policy=policy)
                    if self.mcp is not None and self.mcp.enabled else None
                )
                if session is not None:
                    stack.push_async_callback(session.aclose)
                run_ctx = AgentRunContext(
                    principal=principal,
                    cfg=self.cfg,
                    mcp_session=session,
                    extra_tools=self.extra_tools,
                    history=history,
                    process_tracker=process_tracker,
                    backend=backend,
                    model=spec,
                    run_id=run_id,
                )
                messages = await build_history(
                    history,
                    workspace_dir=principal.workspace_dir,
                    text_budget=text_budget,
                    vision=spec.vision,
                )
                system_prompt, tools = build_tutor_prompt_and_tools(run_ctx)
                input_tokens, breakdown = estimate_input(system_prompt, tools, messages)
                if spec.input_budget > 0 and input_tokens > spec.input_budget:
                    raise ContextCapacityError()
                context_snapshot = {
                    "model": spec.id,
                    "phase": "estimate",
                    "estimated": True,
                    "input_tokens": input_tokens,
                    "output_tokens": 0,
                    "input_budget": spec.input_budget,
                    "context_window": spec.context_window,
                    "overflow": False,
                    "breakdown": breakdown,
                }
                graph = build_tutor_agent(selected_model, run_ctx, token_breakdown=breakdown)
                yield TutorRun(
                    graph=graph,
                    messages=messages,
                    principal=principal,
                    cfg=self.cfg,
                    context_snapshot=context_snapshot,
                )
        finally:
            await process_tracker.terminate_all()
