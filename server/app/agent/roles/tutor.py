"""装配单主 Agent，组合标准 OpenAI 模型客户端、原生工具集与 4 层通用执行栈。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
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
from app.agent.execution.errors import format_tool_error
from app.agent.execution.history import build_history
from app.agent.execution.middleware import RunExecutionMiddleware
from app.agent.execution.stream import stream_graph
from app.agent.llm import (
    ModelCatalog,
    ModelError,
    ModelSpec,
    ReasoningInput,
    create_chat_model,
    fetch_model_catalog,
)
from app.agent.mcp.middleware import MCPToolsMiddleware
from app.agent.mcp.runtime import MCPRuntime, mcp_policy_for
from app.agent.prompts.loader import build_system_prompt
from app.agent.sandbox import ProcessTracker, build_backend
from app.agent.tools.attachments import list_attachments, read_document
from app.agent.tools.knowledge_search import search_knowledge
from app.agent.tools.vision import review
from app.agent.tools.web_fetch import webfetch
from app.agent.tools.web_search import web_search
from app.agent.tools.workspace import WORKSPACE_TOOLS
from app.chat_records import MessageHistory
from app.core.config import AppSettings, settings


def _has_vision_model(run_ctx: AgentRunContext) -> bool:
    """判断当前运行能否解析到视觉模型，用于条件暴露 review 工具。"""
    if run_ctx.model is None or run_ctx.catalog is None:
        return False
    try:
        run_ctx.catalog.resolve_review_model(run_ctx.model, run_ctx.cfg.agent.vision.model)
    except ModelError:
        return False
    return True


def build_tutor_prompt_and_tools(
    run_ctx: AgentRunContext,
) -> tuple[str, list[BaseTool]]:
    """装配单主 Agent 的单一纯字符串系统提示词与工具列表。"""
    cfg = run_ctx.cfg
    system_prompt = build_system_prompt(cfg.skills_dir)
    tools: list[BaseTool] = [*WORKSPACE_TOOLS, search_knowledge, webfetch]
    if _has_vision_model(run_ctx):
        tools.append(review)
    if cfg.search.api_key:
        tools.append(web_search)
    if run_ctx.history is not None and run_ctx.history.attachments:
        tools.extend([list_attachments, read_document])
    tools.extend(run_ctx.extra_tools)
    return system_prompt, tools


def build_tutor_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> CompiledStateGraph[Any, Any]:
    """使用本轮模型显式装配单主 Agent 及精简 4 层通用中间件栈。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    if run_ctx.backend is None:
        backend = build_backend(
            run_ctx.principal,
            skills_dir=cfg.skills_dir,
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
        RunExecutionMiddleware(run_ctx),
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
    """单轮已装配好的主 Agent：持有图与上下文消息，仅暴露流式输出。"""

    def __init__(
        self,
        *,
        graph: CompiledStateGraph[Any, Any],
        messages: list[BaseMessage],
        principal: ChatPrincipal,
        cfg: AppSettings,
        model_name: str,
        input_budget: int,
        context_window: int,
    ) -> None:
        """保存本轮已构建的图、历史消息、目录元数据与运行身份。"""
        self._graph = graph
        self._messages = messages
        self._principal = principal
        self._cfg = cfg
        self._model_name = model_name
        self._input_budget = input_budget
        self._context_window = context_window

    async def stream(self) -> AsyncIterator[AgentOutput]:
        """流式产出本轮实时事件、完成消息与唯一终态。"""
        async with aclosing(stream_graph(
            self._graph,
            self._messages,
            principal=self._principal,
            cfg=self._cfg,
            model_name=self._model_name,
            input_budget=self._input_budget,
            context_window=self._context_window,
        )) as outputs:
            async for output in outputs:
                yield output


class TutorAgent:
    """装配每轮主 Agent 图与进程级 MCP 运行时。"""

    def __init__(
        self,
        *,
        cfg: AppSettings | None = None,
        mcp: MCPRuntime | None = None,
        extra_tools: tuple[BaseTool, ...] = (),
        model_selector: Callable[[str], str | None] | None = None,
    ) -> None:
        """保存配置、MCP 运行时、额外工具与用户模型选择器。"""
        self.cfg = cfg or settings
        self.mcp = mcp
        self.extra_tools = tuple(extra_tools)
        self._model_selector = model_selector

    @property
    def enabled(self) -> bool:
        """判断 OpenAI 兼容模型地址与 API Key 是否已配置。"""
        return self.cfg.llm.enabled

    async def resolve_model(self, user_id: str) -> tuple[ModelSpec, ModelCatalog]:
        """读取模型目录并解析当前用户本轮应使用的模型规格。"""
        catalog = await fetch_model_catalog(self.cfg.llm)
        selected = self._model_selector(user_id) if self._model_selector is not None else None
        spec = catalog.resolve(selected, fallback_model=self.cfg.llm.model)
        return spec, catalog

    async def resolve_model_spec(self, user_id: str) -> ModelSpec:
        """仅返回当前用户的活动模型规格，供后台画像更新等轻量调用使用。"""
        spec, _ = await self.resolve_model(user_id)
        return spec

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
        """解析本轮模型、创建标准 ChatOpenAI 与历史消息并装配图，退出时回收子进程。"""
        spec, catalog = await self.resolve_model(principal.user_id)
        selected_model = create_chat_model(
            spec.id,
            streaming=True,
            reasoning=reasoning,
            spec=spec,
            run_id=run_id,
            cfg=self.cfg.llm,
        )
        process_tracker = ProcessTracker()
        backend = build_backend(
            principal,
            skills_dir=self.cfg.skills_dir,
            shell_timeout=self.cfg.agent.execution.shell_timeout,
            process_tracker=process_tracker,
        )
        try:
            async with AsyncExitStack() as stack:
                session = (
                    self.mcp.open_session(principal.workspace_dir)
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
                    catalog=catalog,
                    run_id=run_id,
                )
                messages = await build_history(
                    history,
                    workspace_dir=principal.workspace_dir,
                    text_budget=text_budget,
                    vision=spec.vision,
                )
                graph = build_tutor_agent(selected_model, run_ctx)
                yield TutorRun(
                    graph=graph,
                    messages=messages,
                    principal=principal,
                    cfg=self.cfg,
                    model_name=spec.id,
                    input_budget=spec.input_budget,
                    context_window=spec.context_window,
                )
        finally:
            await process_tracker.terminate_all()
