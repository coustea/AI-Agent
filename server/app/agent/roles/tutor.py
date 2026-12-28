"""装配单主 Agent，持有模型客户端与工具并转发每轮执行输出。"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from typing import Any

from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    TodoListMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph

from app.agent.compaction import MainContextMiddleware
from app.agent.execution.contracts import (
    AgentOutput,
    AgentRunContext,
    ChatPrincipal,
)
from app.agent.execution.errors import format_tool_error
from app.agent.execution.history import build_history
from app.agent.execution.middleware.observability import ObservabilityMiddleware
from app.agent.execution.middleware.skill_read import SkillReadMiddleware
from app.agent.execution.middleware.tool_scope import ToolScopeMiddleware
from app.agent.execution.stream import stream_graph
from app.agent.llm import (
    ModelGateError,
    ModelRuntime,
    create_model,
    load_model_runtime,
)
from app.agent.mcp.middleware import MCPToolsMiddleware
from app.agent.mcp.runtime import MCPRuntime, mcp_policy_for
from app.agent.prompts.loader import build_system_prompt, load_prompt
from app.agent.sandbox import ProcessTracker, build_backend
from app.agent.tools.attachments import list_attachments, read_document
from app.agent.tools.knowledge_search import search_knowledge
from app.agent.tools.vision import review
from app.agent.tools.web_fetch import webfetch
from app.agent.tools.web_search import web_search
from app.chat_records import MessageHistory
from app.core.config import AppSettings, settings


def build_tutor_prompt_and_tools(
    run_ctx: AgentRunContext,
) -> tuple[str, list[BaseTool]]:
    """装配单主 Agent 的系统提示词与业务工具列表。"""
    cfg = run_ctx.cfg
    system_prompt = build_system_prompt()
    # 知识库检索、网页抓取与图片分析直接挂载；联网搜索依赖配置密钥是否启用。
    tools: list[BaseTool] = [search_knowledge, webfetch, review]
    if cfg.search.api_key:
        tools.append(web_search)
    if run_ctx.history is not None:
        tools.extend([list_attachments, read_document])
    tools.extend(run_ctx.extra_tools)
    return system_prompt, tools


def build_tutor_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> CompiledStateGraph[Any, Any]:
    """使用本轮模型显式装配单主 Agent 及其完整中间件栈。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    backend = build_backend(
        run_ctx.principal,
        skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout,
        process_tracker=run_ctx.process_tracker,
    )
    todo_prompt = load_prompt("middleware/todo")
    if todo_prompt.tool_description is None:
        raise ValueError("Todo 提示词缺少 tool_description")

    system_prompt, tools = build_tutor_prompt_and_tools(run_ctx)

    middleware: list[AgentMiddleware] = [
        TodoListMiddleware(
            # 进度规则统一放在 system.md 中，中间件只提供 write_todos 工具及描述。
            system_prompt="",
            tool_description=todo_prompt.tool_description,
        ),
        SkillsMiddleware(
            backend=backend,
            sources=["/skills/"],
            system_prompt=load_prompt("middleware/skills").body,
        ),
        ModelCallLimitMiddleware(
            run_limit=execution.max_model_calls,
            exit_behavior="error",
        ),
        ObservabilityMiddleware(principal=run_ctx.principal),
        ToolScopeMiddleware(run_ctx),
        SkillReadMiddleware(),
        ToolErrorMiddleware(on_error=format_tool_error),
    ]
    if run_ctx.mcp_session is not None:
        mcp_policy = mcp_policy_for(cfg)
        if mcp_policy is not None:
            middleware.append(MCPToolsMiddleware(run_ctx.mcp_session, mcp_policy))
    middleware.append(
        FilesystemMiddleware(
            backend=backend,
            tools=["ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute"],
            max_execute_timeout=execution.shell_timeout,
            tool_token_limit_before_evict=16384,
            # 内联图片由框架自动卸载为内容寻址 Blob，调用模型前再恢复校验。
            offload_binary_content=True,
        ),
    )
    if run_ctx.runtime is not None:
        middleware.append(MainContextMiddleware(run_ctx.runtime, cfg.agent.context))
    middleware.extend([
        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),
        ModelRefusalMiddleware(),
    ])

    return create_agent(
        model=model,
        tools=tools,
        middleware=middleware,
        name="tutor",
        system_prompt=system_prompt,
        context_schema=ChatPrincipal,
    )


class TutorRun:
    """单轮已装配好的主 Agent：持有本轮 LLM、上下文消息与图，仅暴露流式输出。"""

    def __init__(
        self,
        *,
        graph: CompiledStateGraph[Any, Any],
        messages: list[BaseMessage],
        principal: ChatPrincipal,
        cfg: AppSettings,
    ) -> None:
        """保存本轮已构建的图、历史消息与运行身份。"""
        self._graph = graph
        self._messages = messages
        self._principal = principal
        self._cfg = cfg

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
    """装配每轮主 Agent 图与进程级 MCP 运行时；模型运行时在创建本轮 LLM 时解析。"""

    def __init__(
        self,
        *,
        cfg: AppSettings | None = None,
        mcp: MCPRuntime | None = None,
        extra_tools: tuple[BaseTool, ...] = (),
        api_key_for: Callable[[str], Awaitable[str]] | None = None,
    ) -> None:
        """保存配置、显式注入的 MCP 运行时、额外工具与用户凭据解析入口。"""
        self.cfg = cfg or settings
        self.mcp = mcp
        self.extra_tools = tuple(extra_tools)
        self._api_key_for = api_key_for

    @property
    def enabled(self) -> bool:
        """判断当前配置是否具备调用用户模型运行时的网关入口。"""
        return self.cfg.model_gate.enabled

    async def resolve_runtime(self, user_id: str) -> ModelRuntime:
        """取得用户凭据并读取一次模型目录快照，供本轮创建 LLM 与上下文使用。"""
        if self._api_key_for is None:
            raise ModelGateError("未配置用户模型凭据解析入口")
        api_key = await self._api_key_for(user_id)
        return await load_model_runtime(api_key)

    @asynccontextmanager
    async def create_run(
        self,
        history: MessageHistory,
        *,
        principal: ChatPrincipal,
        text_budget: int,
        reasoning: str,
        run_id: str,
    ) -> AsyncIterator[TutorRun]:
        """解析本轮模型、创建 LLM 与上下文消息并装配图，退出时释放本轮资源。"""
        runtime = await self.resolve_runtime(principal.user_id)
        selected_model = create_model(
            runtime, streaming=True, reasoning=reasoning, run_id=run_id,
        )
        process_tracker = ProcessTracker()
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
                    runtime=runtime,
                    run_id=run_id,
                )
                messages = await build_history(
                    history,
                    workspace_dir=principal.workspace_dir,
                    text_budget=text_budget,
                    vision=runtime.capabilities.vision,
                )
                graph = build_tutor_agent(selected_model, run_ctx)
                yield TutorRun(
                    graph=graph,
                    messages=messages,
                    principal=principal,
                    cfg=self.cfg,
                )
        finally:
            await process_tracker.terminate_all()
