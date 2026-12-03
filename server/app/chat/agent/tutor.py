"""装配 Tutor 主智能体，复用模型与工具客户端并转发每轮执行事件。"""

from __future__ import annotations

from collections.abc import AsyncIterator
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
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph

from app.chat.agent import AgentRunContext
from app.chat.agent.explorer import build_explorer_agent
from app.chat.agent.worker import build_worker_agent
from app.chat.context import PreparedTurn
from app.chat.messages import REASONING_CONTEXT
from app.chat.middleware.context import RequestContextEditingMiddleware, ToolHistoryEdit
from app.chat.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.chat.middleware.multimodal import MultimodalInputMiddleware
from app.chat.middleware.summary import build_summary_middleware
from app.chat.middleware.tool_guard import guard_tool_call
from app.chat.middleware.tool_result import build_tool_error_middleware
from app.chat.middleware.trace import (
    ModelProtocolMiddleware,
    ModelTraceMiddleware,
    ToolTraceMiddleware,
)
from app.chat.model import RETRY_ERRORS, build_chat_model, configure_model_thinking
from app.chat.prompt import build_execution_paths, join_blocks, load_prompt
from app.chat.schemas import AgentEvent, RunResult
from app.chat.stream import stream_graph
from app.chat.tools.search import build_web_search
from app.chat.tools.vision import review
from app.chat.workspace import ChatPrincipal, WorkspaceBackend
from app.config import AppSettings, settings


def build_tutor_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
    *,
    web_search: BaseTool | None = None,
    review_tool: BaseTool | None = None,
    mcp_tools: list[BaseTool] | None = None,
) -> CompiledStateGraph[Any, Any]:
    """使用同一本轮模型装配 Tutor、Explorer 与 Worker。"""
    cfg = run_ctx.cfg
    budget = cfg.agent.input_budget
    mcp_tools = mcp_tools or []

    # 子智能体与主智能体共享环境目录；只有 Tutor 额外获得长期记忆路径。
    subagent_paths = build_execution_paths(run_ctx.principal, cfg)
    tutor_paths = build_execution_paths(
        run_ctx.principal,
        cfg,
        include_memory=True,
    )

    prompt = load_prompt("agents/tutor")
    todo_prompt = load_prompt("middleware/todo")
    if todo_prompt.tool_description is None:
        raise ValueError("Todo 提示词缺少 tool_description")

    # MCP 默认只授予 Worker；若配置显式声明白名单则允许 Tutor 直接调用。
    tutor_mcp_allowlist = set(cfg.agent.tutor_mcp_tools)
    tutor_mcp = (
        [tool for tool in mcp_tools if tool.name in tutor_mcp_allowlist]
        if tutor_mcp_allowlist
        else []
    )
    tools: list[BaseTool] = [
        tool
        for tool in (web_search, review_tool, *tutor_mcp)
        if tool is not None
    ]

    explorer = build_explorer_agent(
        model,
        run_ctx,
        web_search=web_search,
        paths=subagent_paths,
    )
    worker = build_worker_agent(
        model,
        run_ctx,
        review_tool=review_tool,
        mcp_tools=mcp_tools,
        paths=subagent_paths,
    )

    middleware: list[AgentMiddleware] = [
        TodoListMiddleware(
            system_prompt=todo_prompt.body,
            tool_description=todo_prompt.tool_description,
        ),
        SkillsMiddleware(
            backend=run_ctx.backend,
            sources=[str(cfg.skills_dir.resolve()) + "/"],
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
            run_limit=cfg.agent.execution.max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware(
            "tutor",
            result=run_ctx.result,
            principal=run_ctx.principal,
        ),
        build_tool_error_middleware(),
        WorkspaceFilesystemMiddleware(
            backend=run_ctx.backend,
            max_execute_timeout=cfg.agent.execution.shell_timeout,
            tool_token_limit_before_evict=cfg.agent.context.tool_result_tokens,
        ),
        # 先成批清理工具历史（保护提示缓存），再执行滚动摘要。
        RequestContextEditingMiddleware(
            edits=[
                ToolHistoryEdit(
                    trigger=max(1, int(budget * cfg.agent.context.tool_clear_ratio)),
                    clear_at_least=max(
                        2048,
                        int(budget * cfg.agent.context.tool_clear_min_ratio),
                    ),
                    keep=cfg.agent.context.tool_results_keep,
                    clear_tool_inputs=True,
                )
            ],
        ),
        build_summary_middleware(
            model,
            name="tutor",
            backend=run_ctx.backend,
            cfg=cfg,
        ),
        ModelRetryMiddleware(
            max_retries=cfg.agent.execution.model_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),
        MultimodalInputMiddleware(
            workspace_root=run_ctx.principal.workspace_dir,
            max_image_bytes=cfg.chat.max_attachment_bytes,
            enabled=cfg.agent.llm.supports_images,
        ),
        ModelTraceMiddleware(
            "tutor",
            result=run_ctx.result,
            principal=run_ctx.principal,
        ),
        ModelProtocolMiddleware(),
        ModelRefusalMiddleware(),
        guard_tool_call,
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
                backend=run_ctx.backend,
                subagents=[explorer, worker],
                task_description=(
                    "委派独立子任务，提供目标、必要背景、文件范围和验收条件。"
                    "可用角色：\n{available_agents}"
                ),
                private_state_keys=private_state_keys,
            ),
            *middleware,
        ],
        name=prompt.name,
        system_prompt=join_blocks(
            prompt.body,
            load_prompt("middleware/memory").body,
            load_prompt("workspace").body,
            tutor_paths,
        ),
        context_schema=ChatPrincipal,
    )


class TutorAgent:
    """管理共享模型客户端、工具实例与启动期 MCP 工具。"""

    def __init__(
        self,
        *,
        model: BaseChatModel | None = None,
        cfg: AppSettings | None = None,
    ) -> None:
        """初始化共享模型客户端及可复用的联网搜索、视觉审核工具。"""
        self.cfg = cfg or settings
        self.model = model if model is not None else build_chat_model(self.cfg)
        self.web_search = build_web_search(self.cfg)
        self.review_tool = review if self.cfg.agent.vision.model else None

        # 由应用启动阶段填充，避免每轮重复启动 MCP Server。
        self.mcp_tools: list[BaseTool] = []

    @property
    def enabled(self) -> bool:
        """判断对话模型是否已配置。"""
        return self.model is not None

    async def stream_run(
        self,
        prepared: PreparedTurn,
        result: RunResult,
        backend: WorkspaceBackend,
    ) -> AsyncIterator[AgentEvent]:
        """创建当前会话的独立 Graph，并转发执行事件。"""
        cfg = self.cfg
        token = REASONING_CONTEXT.set(cfg.agent.llm.source_id)

        try:
            if self.model is None:
                raise RuntimeError("对话能力未启用")

            # 按当前请求切换思考模式，不重新创建底层模型客户端。
            model = configure_model_thinking(
                self.model,
                cfg,
                enable_thinking=prepared.enable_thinking,
            )
            run_ctx = AgentRunContext(
                principal=prepared.principal,
                backend=backend,
                result=result,
                cfg=cfg,
            )
            graph = build_tutor_agent(
                model,
                run_ctx,
                web_search=self.web_search,
                review_tool=self.review_tool,
                mcp_tools=self.mcp_tools,
            )

            async for event in stream_graph(
                graph,
                prepared.messages,
                result,
                principal=prepared.principal,
                cfg=cfg,
            ):
                yield event

        finally:
            REASONING_CONTEXT.reset(token)
