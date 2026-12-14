"""装配 Tutor 主智能体，复用模型与工具客户端并转发每轮执行输出。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Any

from deepagents.middleware._state import private_state_field_names
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.subagents import SubAgentMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
    TodoListMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph

from app.agent.harness.context.images import TURN_ATTACHMENT_STATE, TurnAttachmentState
from app.agent.harness.middleware.context import ToolHistoryMiddleware
from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.harness.middleware.media import ToolMediaMiddleware
from app.agent.harness.middleware.model_input import (
    ContextInputMiddleware,
    ModelInputMiddleware,
    ModelResponseMiddleware,
)
from app.agent.harness.middleware.summary import build_summary_middleware
from app.agent.harness.middleware.tool_guard import FileMutationMiddleware, ShellGuardMiddleware
from app.agent.harness.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.prompts.loader import build_workspace_prompt, join_blocks, load_prompt
from app.agent.roles.explorer import build_explorer_agent
from app.agent.roles.worker import build_worker_agent
from app.agent.runtime.backend import ProcessTracker, build_backend
from app.agent.runtime.contracts import (
    AgentOutput,
    AgentRunContext,
    AttachmentFinder,
    AttachmentResolver,
    ChatPrincipal,
    PersonalKnowledgeFinder,
)
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import RETRY_ERRORS, build_chat_model, configure_model_thinking
from app.agent.runtime.stream import stream_graph
from app.agent.tools.attachments import (
    build_find_attachments_tool,
    build_search_document_tool,
)
from app.agent.tools.mcp import DEFAULT_MCP_CONFIG
from app.agent.tools.search import build_search_knowledge_tool, web_search
from app.agent.tools.vision import build_review_tool
from app.core.config import CONFIG_FILE, AppSettings, settings


def build_tutor_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> CompiledStateGraph[Any, Any]:
    """使用同一本轮模型装配 Tutor、Explorer 与 Worker。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    context = cfg.agent.context
    budget = cfg.agent.input_budget
    backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout, role="tutor",
        process_tracker=run_ctx.process_tracker,
    )
    mcp_tools = run_ctx.mcp_tools

    prompt = load_prompt("agents/tutor")
    todo_prompt = load_prompt("middleware/todo")
    if todo_prompt.tool_description is None:
        raise ValueError("Todo 提示词缺少 tool_description")

    # MCP 默认只授予 Worker；若配置显式声明白名单则允许 Tutor 直接调用。
    tools: list[BaseTool] = [build_search_knowledge_tool(run_ctx.search_personal_knowledge)]
    if cfg.search.api_key:
        tools.append(web_search)
    if cfg.agent.vision.model:
        tools.append(build_review_tool(
            backend, agent_name="tutor", resolve_attachment=run_ctx.resolve_attachment,
        ))
    if run_ctx.find_attachments is not None:
        tools.append(build_find_attachments_tool(run_ctx.find_attachments))
        tools.append(build_search_document_tool(
            run_ctx.find_attachments, backend, agent_name="tutor",
        ))
    tools.extend(tool for tool in mcp_tools if tool.name in cfg.agent.tutor_mcp_tools)

    explorer = build_explorer_agent(model, run_ctx)
    worker = build_worker_agent(model, run_ctx)

    middleware: list[AgentMiddleware] = [
        TodoListMiddleware(
            system_prompt=todo_prompt.body,
            tool_description=todo_prompt.tool_description,
        ),
        SkillsMiddleware(
            backend=backend,
            sources=["/skills/"],
            system_prompt=load_prompt(
                "middleware/skills",
                variables=(
                    "skills_locations",
                    "skills_load_warnings",
                    "skills_list",
                ),
            ).body,
        ),
        ModelCallLimitMiddleware(
            run_limit=execution.max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware("tutor", principal=run_ctx.principal),
        ToolErrorMiddleware(on_error=format_tool_error),
        ToolMediaMiddleware(run_ctx.principal.workspace_dir),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            role="tutor",
            max_execute_timeout=execution.shell_timeout,
            tool_token_limit_before_evict=context.tool_result_tokens,
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        ContextInputMiddleware(
            allow_images=cfg.agent.llm.image_inputs,
            source_id=cfg.agent.llm.source_id,
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        ToolHistoryMiddleware(
            trigger=max(1, int(budget * context.tool_clear_ratio)),
            clear_at_least=max(1, int(budget * context.tool_clear_min_ratio)),
            keep=context.tool_results_keep,
        ),
        build_summary_middleware(model, name="tutor", backend=backend, cfg=cfg),
        ModelInputMiddleware("tutor", backend, resolve_attachment=run_ctx.resolve_attachment),
        ModelRetryMiddleware(
            max_retries=execution.model_retries,
            retry_on=RETRY_ERRORS,
            initial_delay=5.0,
            on_failure="error",
        ),
        ModelTraceMiddleware("tutor", principal=run_ctx.principal),
        ModelResponseMiddleware(
            agent_name="tutor",
            source_id=cfg.agent.llm.source_id,
            resolve_attachment=run_ctx.resolve_attachment,
            emit_response=True,
        ),
        ModelRefusalMiddleware(),
        # 黑名单护栏：仅拦截高危系统命令、工作区外 rm、服务端凭据配置与跨用户目录，其余指令放行。
        ShellGuardMiddleware(
            workspace_dir=run_ctx.principal.workspace_dir,
            protected_files=(CONFIG_FILE, DEFAULT_MCP_CONFIG),
            isolated_roots=(
                (cfg.chat_workspace_dir, run_ctx.principal.user_id),
                (cfg.memory_dir, run_ctx.principal.user_id),
                (cfg.personal_kb_dir, run_ctx.principal.user_id),
            ),
        ),
        FileMutationMiddleware(backend=backend),
    ]

    # 获取不应该传递给子智能体的私有状态字段。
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
                task_description=load_prompt(
                    "middleware/subagent",
                    variables=("available_agents",),
                ).body,
                private_state_keys=private_state_keys,
            ),
            *middleware,
        ],
        name=prompt.name,
        system_prompt=join_blocks(
            prompt.body,
            load_prompt("middleware/memory").body,
            build_workspace_prompt(run_ctx.principal, cfg, role="tutor"),
        ),
        context_schema=ChatPrincipal,
    )


class TutorAgent:
    """管理共享模型客户端、工具实例与启动期 MCP 工具。"""

    def __init__(
        self,
        *,
        cfg: AppSettings | None = None,
    ) -> None:
        """初始化共享模型客户端并准备 MCP 工具槽位。"""
        self.cfg = cfg or settings
        self.model = build_chat_model(self.cfg)

        # 由应用启动阶段填充，避免每轮重复启动 MCP Server。
        self.mcp_tools: list[BaseTool] = []

    @property
    def enabled(self) -> bool:
        """判断对话模型是否已配置。"""
        return self.model is not None

    async def stream_run(
        self,
        messages: list[BaseMessage],
        *,
        principal: ChatPrincipal,
        enable_thinking: bool = False,
        find_attachments: AttachmentFinder | None = None,
        resolve_attachment: AttachmentResolver | None = None,
        search_personal_knowledge: PersonalKnowledgeFinder | None = None,
        checkpoint_interval: float | None = 0.0,
    ) -> AsyncIterator[AgentOutput]:
        """创建当前会话的独立 Graph，并通过单一输出流返回事件、检查点与终态。"""
        cfg = self.cfg
        if self.model is None:
            raise RuntimeError("对话能力未启用")

        # 按当前请求切换思考模式，不重新创建底层模型客户端。
        model = configure_model_thinking(
            self.model,
            cfg,
            enable_thinking=enable_thinking,
        )
        turn_state = TurnAttachmentState()
        process_tracker = ProcessTracker()
        state_token = TURN_ATTACHMENT_STATE.set(turn_state)

        try:
            run_ctx = AgentRunContext(
                principal=principal,
                cfg=cfg,
                mcp_tools=tuple(self.mcp_tools),
                find_attachments=find_attachments,
                resolve_attachment=resolve_attachment,
                search_personal_knowledge=search_personal_knowledge,
                process_tracker=process_tracker,
            )
            graph = build_tutor_agent(model, run_ctx)

            # 显式关闭内层 stream_graph，保证消费端中断时先停止图与工具，再回收本轮进程组。
            async with aclosing(stream_graph(
                graph,
                messages,
                principal=principal,
                cfg=cfg,
                checkpoint_interval=checkpoint_interval,
                root_agent=graph.name or "tutor",
            )) as outputs:
                async for output in outputs:
                    yield output

        finally:
            try:
                # 在返回给 RunService 释放会话占用前，确保本轮全部前台命令进程组已终止并回收。
                await process_tracker.terminate_all()
            finally:
                turn_state.clear()
                TURN_ATTACHMENT_STATE.reset(state_token)
