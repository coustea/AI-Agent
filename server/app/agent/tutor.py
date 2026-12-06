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
    ToolErrorMiddleware,
    TodoListMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool
from langgraph.graph.state import CompiledStateGraph

from app.agent.backend import build_backend
from app.agent.contracts import AgentEvent, AgentRunContext, ChatPrincipal, RunResult
from app.agent.explorer import build_explorer_agent
from app.agent.messages import TURN_IMAGE_STATE, TurnImageState
from app.agent.middleware.context import ToolHistoryMiddleware
from app.agent.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.middleware.model_input import ContextInputMiddleware, ModelInputMiddleware, ModelResponseMiddleware
from app.agent.middleware.summary import build_summary_middleware
from app.agent.middleware.tool_guard import FileMutationMiddleware, ShellGuardMiddleware
from app.agent.middleware.tool_result import ToolMediaMiddleware, format_tool_error
from app.agent.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.model import RETRY_ERRORS, build_chat_model, configure_model_thinking
from app.agent.prompt import build_execution_paths, join_blocks, load_prompt
from app.agent.stream import stream_graph
from app.agent.tools.search import web_search
from app.agent.tools.vision import review
from app.agent.worker import build_worker_agent
from app.config import AppSettings, settings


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
        shell_timeout=cfg.agent.execution.shell_timeout, role="tutor",
    )
    mcp_tools = run_ctx.mcp_tools

    # 子智能体与主智能体共享环境目录；只有 Tutor 额外获得长期记忆路径。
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
    tools: list[BaseTool] = []
    if cfg.search.api_key:
        tools.append(web_search)
    if cfg.agent.vision.model:
        tools.append(review)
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
        ToolMediaMiddleware(run_ctx.principal.workspace_dir),
        ToolErrorMiddleware(on_error=format_tool_error),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            role="tutor",
            max_execute_timeout=execution.shell_timeout,
            tool_token_limit_before_evict=context.tool_result_tokens,
        ),
        ContextInputMiddleware(allow_images=cfg.agent.llm.image_inputs, source_id=cfg.agent.llm.source_id),
        ToolHistoryMiddleware(
            trigger=max(1, int(budget * context.tool_clear_ratio)),
            clear_at_least=max(1, int(budget * context.tool_clear_min_ratio)),
            keep=context.tool_results_keep,
        ),
        build_summary_middleware(model, name="tutor", backend=backend, cfg=cfg),
        ModelInputMiddleware("tutor", principal=run_ctx.principal, cfg=cfg),
        ModelRetryMiddleware(
            max_retries=execution.model_retries,
            retry_on=RETRY_ERRORS,
            initial_delay=5.0,
            on_failure="error",
        ),
        ModelTraceMiddleware("tutor", principal=run_ctx.principal),
        ModelResponseMiddleware(source_id=cfg.agent.llm.source_id),
        ModelRefusalMiddleware(),
        ShellGuardMiddleware(),
        FileMutationMiddleware(backend=backend, file_locks=run_ctx.file_locks),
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
        cfg: AppSettings | None = None,
    ) -> None:
        """初始化共享模型客户端及可复用的联网搜索、视觉审核工具。"""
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
        result: RunResult,
        *,
        principal: ChatPrincipal,
        enable_thinking: bool = False,
    ) -> AsyncIterator[AgentEvent]:
        """创建当前会话的独立 Graph，并转发执行事件。"""
        cfg = self.cfg
        if self.model is None:
            raise RuntimeError("对话能力未启用")

        # 按当前请求切换思考模式，不重新创建底层模型客户端。
        model = configure_model_thinking(
            self.model,
            cfg,
            enable_thinking=enable_thinking,
        )
        current_content = messages[-1].content if messages else []
        turn_state = TurnImageState(workspace_dir=principal.workspace_dir.resolve())
        if (isinstance(current_content, list) and cfg.agent.llm.image_inputs
                and (model.profile or {}).get("image_inputs") is not False):
            turn_state.input_images = [
                block for block in current_content
                if isinstance(block, dict) and block.get("type") == "image"
            ]
        image_token = TURN_IMAGE_STATE.set(turn_state)

        try:
            run_ctx = AgentRunContext(
                principal=principal,
                cfg=cfg,
                mcp_tools=tuple(self.mcp_tools),
            )
            graph = build_tutor_agent(model, run_ctx)

            async for event in stream_graph(
                graph,
                messages,
                result,
                principal=principal,
                cfg=cfg,
            ):
                yield event

        finally:
            turn_state.encoded.clear()
            TURN_IMAGE_STATE.reset(image_token)
