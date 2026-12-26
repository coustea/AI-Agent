"""装配 Tutor 主智能体，复用模型与工具客户端并转发每轮执行输出。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, aclosing
from typing import Any

from deepagents.middleware._state import private_state_field_names
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.subagents import SubAgentMiddleware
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

from app.agent.execution.middleware.context import MainContextMiddleware
from app.agent.execution.middleware.observability import ObservabilityMiddleware
from app.agent.execution.middleware.tool_scope import ToolScopeMiddleware
from app.agent.mcp.middleware import MCPToolsMiddleware
from app.agent.prompts.loader import build_system_prompt, load_prompt
from app.agent.roles.explorer import build_explorer_agent
from app.agent.roles.worker import build_worker_agent
from app.agent.sandbox import ProcessTracker, build_backend
from app.agent.execution.contracts import (
    AgentOutput,
    AgentRunContext,
    AgentToolBridge,
    ChatPrincipal,
)
from app.agent.execution.errors import format_tool_error
from app.agent.mcp.runtime import MCPRuntime, mcp_policy_for
from app.agent.llm import (
    ModelGateError,
    ModelRuntime,
    ReasoningChatOpenAI,
    build_model,
    close_model_client,
    estimate_context,
    serialize_context_payload,
)
from app.agent.execution.stream import stream_graph
from app.agent.tools.attachments import list_attachments, read_document
from app.agent.tools.knowledge_search import search_knowledge
from app.agent.tools.vision import review
from app.agent.tools.web_fetch import webfetch
from app.agent.tools.web_search import web_search
from app.core.config import AppSettings, settings
from app.storage.workspace import PublicPathFilter


def build_tutor_prompt_and_tools(
    run_ctx: AgentRunContext,
) -> tuple[str, list[BaseTool], str]:
    """统一装配 Tutor 系统提示词、业务工具列表与角色名，供建图与静息估算共用。"""
    cfg = run_ctx.cfg
    prompt = build_system_prompt(role="tutor")
    # 知识库检索、网页抓取与图片分析直接挂载；联网搜索依赖配置密钥是否启用。
    tools: list[BaseTool] = [search_knowledge, webfetch, review]
    if cfg.search.api_key:
        tools.append(web_search)
    if run_ctx.tools is not None:
        tools.extend([list_attachments, read_document])
    tools.extend(run_ctx.extra_tools)
    system_prompt = prompt.body
    return system_prompt, tools, prompt.name


def build_tutor_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> CompiledStateGraph[Any, Any]:
    """使用同一本轮模型显式装配 Tutor、Explorer 与 Worker；仅主 Agent 计用量与管上下文。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout, role="tutor",
        process_tracker=run_ctx.process_tracker,
    )
    todo_prompt = load_prompt("middleware/todo")
    if todo_prompt.tool_description is None:
        raise ValueError("Todo 提示词缺少 tool_description")

    system_prompt, tools, agent_name = build_tutor_prompt_and_tools(run_ctx)

    # 子 Agent 显式关闭 Usage 记账与上下文追踪，但共享同一底层连接池（仅由主模型关闭）。
    subagent_model = (
        model.model_copy(update={"record_usage": False})
        if isinstance(model, ReasoningChatOpenAI)
        else model
    )
    explorer = build_explorer_agent(subagent_model, run_ctx)
    worker = build_worker_agent(subagent_model, run_ctx)

    middleware: list[AgentMiddleware] = [
        TodoListMiddleware(
            # 进度规则统一放在 system.md 的 Tutor 段，中间件只提供 write_todos 工具及描述。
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
        ObservabilityMiddleware(
            "tutor",
            principal=run_ctx.principal,
            paths=PublicPathFilter(
                workspace_dir=run_ctx.principal.workspace_dir,
                memory_dir=run_ctx.principal.memory_dir,
                skills_dir=cfg.skills_dir,
            ),
        ),
        ToolScopeMiddleware("tutor", run_ctx),
        ToolErrorMiddleware(on_error=format_tool_error),
    ]
    if run_ctx.mcp_session is not None:
        mcp_policy = mcp_policy_for(cfg, "tutor")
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

    private_state_keys = private_state_field_names(
        *(item.state_schema for item in middleware)
    )

    return create_agent(
        model=model,
        tools=tools,
        middleware=[
            SubAgentMiddleware(
                backend=backend,
                subagents=[explorer, worker],
                task_description=load_prompt("middleware/subagent").body,
                private_state_keys=private_state_keys,
            ),
            *middleware,
        ],
        name=agent_name,
        system_prompt=system_prompt,
        context_schema=ChatPrincipal,
    )


class TutorAgent:
    """装配每轮 Agent 图与进程级 MCP 运行时；模型运行时由服务层显式传入。"""

    def __init__(
        self,
        *,
        cfg: AppSettings | None = None,
        mcp: MCPRuntime | None = None,
        extra_tools: tuple[BaseTool, ...] = (),
    ) -> None:
        """保存配置与显式注入的 MCP 运行时、额外工具，不持有任何模型凭据。"""
        self.cfg = cfg or settings
        self.mcp = mcp
        self.extra_tools = tuple(extra_tools)

    @property
    def enabled(self) -> bool:
        """判断当前配置是否具备调用用户模型运行时的网关入口。"""
        return self.cfg.model_gate.enabled

    async def estimate_conversation_context(
        self,
        messages: list[BaseMessage],
        *,
        principal: ChatPrincipal,
        runtime: ModelRuntime,
        tools: AgentToolBridge | None = None,
    ) -> dict[str, Any] | None:
        """按主 Agent（Tutor）提示词与工具口径向 ModelGate 请求会话上下文估算。"""
        run_ctx = AgentRunContext(
            principal=principal,
            cfg=self.cfg,
            extra_tools=self.extra_tools,
            tools=tools,
            runtime=runtime,
        )
        system_prompt, tutor_tools, _ = build_tutor_prompt_and_tools(run_ctx)
        payload = serialize_context_payload(
            messages,
            system_prompt=system_prompt,
            tools=tutor_tools,
            model=runtime.model,
        )
        return await estimate_context(runtime, payload)

    async def stream_run(
        self,
        messages: list[BaseMessage],
        *,
        principal: ChatPrincipal,
        runtime: ModelRuntime | None = None,
        reasoning: str,
        tools: AgentToolBridge | None = None,
    ) -> AsyncIterator[AgentOutput]:
        """创建当前会话的独立 Graph，并流式产出实时事件、完成消息与终态。"""
        # 服务层必须显式提供本轮用户模型运行时，缺失时直接失败而不回退到静态配置。
        if runtime is None:
            raise ModelGateError("模型运行时必须由服务层显式解析")
        active_runtime = runtime
        selected_model = build_model(
            active_runtime, streaming=True, reasoning=reasoning,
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
                    tools=tools,
                    process_tracker=process_tracker,
                    runtime=active_runtime,
                )
                graph = build_tutor_agent(selected_model, run_ctx)
                async with aclosing(stream_graph(
                    graph,
                    messages,
                    principal=principal,
                    cfg=self.cfg,
                )) as outputs:
                    async for output in outputs:
                        yield output
        finally:
            try:
                await process_tracker.terminate_all()
            finally:
                await close_model_client(selected_model)
