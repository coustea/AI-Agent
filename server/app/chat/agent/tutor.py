
"""装配 Tutor 主智能体，复用模型客户端并转发每轮执行事件。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from deepagents.middleware._state import private_state_field_names
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.subagents import SubAgentMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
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

from app.chat.agent.explorer import build_explorer_agent
from app.chat.agent.worker import build_worker_agent
from app.chat.context import PreparedTurn
from app.chat.messages import REASONING_CONTEXT
from app.chat.middleware.context import RequestContextEditingMiddleware, ToolHistoryEdit
from app.chat.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.chat.middleware.multimodal import MultimodalInputMiddleware
from app.chat.middleware.summary import build_summary_middleware, get_context_budget
from app.chat.middleware.tokens import TokenMiddleware
from app.chat.middleware.tool_guard import guard_tool_call
from app.chat.middleware.tool_result import ToolResultMiddleware
from app.chat.middleware.trace import TraceMiddleware
from app.chat.model import RETRY_ERRORS, build_chat_model, configure_model_thinking
from app.chat.prompt import build_execution_paths, join_blocks, load_prompt
from app.chat.schemas import AgentEvent, RunResult
from app.chat.stream import stream_graph
from app.chat.tools.search import build_web_search
from app.chat.tools.vision import build_vision_review
from app.chat.workspace import ChatPrincipal, WorkspaceBackend
from app.config import AppSettings, settings

def build_tutor_agent(
    model: BaseChatModel,
    summary_model: BaseChatModel,
    *,
    backend: WorkspaceBackend,
    principal: ChatPrincipal,
    result: RunResult,
    cfg: AppSettings,
    mcp_tools: list[BaseTool] | None = None,
) -> CompiledStateGraph[Any, Any]:
    """显式装配 Tutor 工具、子智能体与中间件。"""

    budget = get_context_budget(cfg)
    mcp_tools = mcp_tools or []

    # 子 Agent 不获得长期记忆路径。
    subagent_paths = build_execution_paths(principal, cfg)

    # 只有 Tutor 获得长期记忆路径。
    tutor_paths = build_execution_paths(
        principal,
        cfg,
        include_memory=True,
    )

    prompt = load_prompt("agents/tutor")
    todo_prompt = load_prompt("middleware/todo")

    if todo_prompt.tool_description is None:
        raise ValueError("Todo 提示词缺少 tool_description")

    # 项目工具与 MCP 工具在这里显式注册。
    # 文件工具、Todo 等由对应中间件提供，不重复注册。
    tools: list[BaseTool] = [
        tool
        for tool in (
            build_web_search(cfg),
            build_vision_review(cfg),
            *mcp_tools,
        )
        if tool is not None
    ]

    explorer = build_explorer_agent(
        model,
        summary_model,
        backend=backend,
        principal=principal,
        result=result,
        cfg=cfg,
        paths=subagent_paths,
    )

    worker = build_worker_agent(
        model,
        summary_model,
        backend=backend,
        principal=principal,
        result=result,
        cfg=cfg,
        mcp_tools=mcp_tools,
        paths=subagent_paths,
    )

    middleware: list[AgentMiddleware] = [
        TodoListMiddleware(
            system_prompt=todo_prompt.body,
            tool_description=todo_prompt.tool_description,
        ),

        SkillsMiddleware(
            backend=backend,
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

        WorkspaceFilesystemMiddleware(
            backend=backend,
            max_execute_timeout=cfg.agent.execution.shell_timeout,
        ),

        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),

        # 先清理工具历史，再执行滚动摘要。
        RequestContextEditingMiddleware(
            edits=[
                ToolHistoryEdit(
                    trigger=max(
                        1,
                        int(budget * cfg.agent.context.tool_clear_ratio),
                    ),
                    keep=cfg.agent.context.tool_results_keep,
                    clear_tool_inputs=True,
                )
            ],
        ),

        build_summary_middleware(
            summary_model,
            name="tutor",
            backend=backend,
            cfg=cfg,
        ),

        ModelRetryMiddleware(
            max_retries=cfg.agent.execution.model_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),

        TraceMiddleware(
            "tutor",
            result=result,
            principal=principal,
        ),

        ModelRefusalMiddleware(),

        # 多模态处理放在模型调用链内部。
        MultimodalInputMiddleware(
            workspace_root=principal.workspace_dir,
            max_image_bytes=cfg.chat.max_attachment_bytes,
            enabled=cfg.agent.llm.supports_images,
        ),

        TokenMiddleware("tutor"),
        ToolResultMiddleware(),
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
    """管理共享模型客户端与启动期 MCP 工具。"""

    def __init__(
        self,
        *,
        model: BaseChatModel | None = None,
        cfg: AppSettings | None = None,
    ) -> None:
        """初始化共享模型客户端。"""

        self.cfg = cfg or settings
        self.model = model if model is not None else build_chat_model(self.cfg)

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

            # 摘要复用基础模型，不跟随本轮思考模式切换。
            summary_model = self.model

            graph = build_tutor_agent(
                model,
                summary_model,
                backend=backend,
                principal=prepared.principal,
                result=result,
                cfg=cfg,
                mcp_tools=self.mcp_tools,
            )

            async for event in stream_graph(
                graph,
                prepared.messages,
                result,
                max_model_calls=cfg.agent.execution.max_model_calls,
                context_window=cfg.agent.context.context_window,
                principal=prepared.principal,
                max_concurrency=cfg.agent.execution.max_concurrency,
            ):
                yield event

        finally:
            REASONING_CONTEXT.reset(token)