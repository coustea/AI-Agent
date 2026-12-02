"""装配 Tutor 主智能体，复用模型客户端并转发每轮执行事件。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from deepagents.middleware._state import private_state_field_names
from deepagents.middleware.memory import MemoryMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.subagents import SubAgentMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents import create_agent
from langchain.agents.middleware import (
    AgentMiddleware,
    ContextEditingMiddleware,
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
from app.chat.middleware.context import ToolHistoryEdit
from app.chat.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.chat.middleware.multimodal import MultimodalInputMiddleware
from app.chat.middleware.summary import build_summary_middleware, get_context_budget
from app.chat.middleware.tokens import TokenMiddleware, count_context_tokens
from app.chat.middleware.tool_guard import guard_tool_call
from app.chat.middleware.tool_result import ToolResultMiddleware
from app.chat.middleware.trace import TraceMiddleware
from app.chat.model import RETRY_ERRORS, build_chat_model, configure_model_thinking
from app.chat.messages import REASONING_CONTEXT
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
    """显式装配 Tutor 工具、子智能体与中间件。

    Args:
        model: 本轮按思考开关选择的共享模型客户端。
        summary_model: 三个智能体滚动摘要使用的共享模型客户端。
        backend: 当前会话的工作区后端。
        principal: 运行身份及授权目录。
        result: 本轮观测及主智能体上下文结果容器。
        cfg: 技能路径、调用限额、重试及上下文配置。
        mcp_tools: 启动阶段动态加载的 MCP 工具，属于运行时外部依赖。

    Returns:
        使用本轮独立中间件编译的 Tutor Graph。

    Raises:
        ValueError: 模型预算或 Todo 提示词配置无效。
    """
    budget = get_context_budget(cfg)
    paths = build_execution_paths(principal, cfg)
    prompt = load_prompt("agents/tutor")
    todo_prompt = load_prompt("middleware/todo")
    if todo_prompt.tool_description is None:
        raise ValueError("Todo 提示词缺少 tool_description")

    # 项目内置工具在此显式注册；框架内置工具由对应中间件提供，不重复传入。
    tools: list[BaseTool] = [
        *(tool for tool in (build_web_search(cfg), build_vision_review(cfg)) if tool is not None),
        *(mcp_tools or []),
    ]

    explorer = build_explorer_agent(
        model,
        summary_model,
        backend=backend,
        principal=principal,
        result=result,
        cfg=cfg,
        paths=paths,
    )
    worker = build_worker_agent(
        model,
        summary_model,
        backend=backend,
        principal=principal,
        result=result,
        cfg=cfg,
        mcp_tools=mcp_tools or [],
        paths=paths,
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
                variables=("skills_locations", "skills_load_warnings", "skills_list"),
            ).body,
        ),
        MemoryMiddleware(
            backend=backend,
            sources=[str((principal.memory_dir / "AGENTS.md").resolve())],
            system_prompt=load_prompt("middleware/memory", variables=("agent_memory",)).body,
            add_cache_control=True,
        ),
        ModelCallLimitMiddleware(
            run_limit=cfg.agent.execution.max_steps,
            exit_behavior="error",
        ),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            max_execute_timeout=cfg.agent.execution.run_timeout,
        ),
        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),
        # 唯一的工具历史裁剪入口，先于摘要释放空间。
        ContextEditingMiddleware(
            edits=[
                ToolHistoryEdit(
                    trigger=int(budget * cfg.agent.context.tool_clear_ratio),
                    keep=cfg.agent.context.tool_results_keep,
                    clear_tool_inputs=True,
                )
            ],
            token_counter=count_context_tokens,
        ),
        build_summary_middleware(
            summary_model,
            name="tutor",
            backend=backend,
            cfg=cfg,
            budget=budget,
        ),
        ModelRetryMiddleware(
            max_retries=cfg.agent.execution.model_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),
        TraceMiddleware("tutor", result=result, principal=principal),
        ModelRefusalMiddleware(),
        # 计数置于最内层，看到的是实际请求；重试的每次尝试分别记录 usage。
        MultimodalInputMiddleware(
            workspace_root=principal.workspace_dir,
            max_image_bytes=cfg.chat.max_attachment_bytes,
            enabled=cfg.agent.llm.supports_images,
        ),
        TokenMiddleware("tutor"),
        ToolResultMiddleware(),
        guard_tool_call,
    ]

    # 获取不应传递给子智能体的私有状态字段。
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
                private_state_keys=private_state_keys,
            ),
            *middleware,
        ],
        name=prompt.name,
        system_prompt=join_blocks(
            prompt.body,
            load_prompt("workspace").body,
            build_execution_paths(principal, cfg, include_memory=True),
        ),
        context_schema=ChatPrincipal,
    )


class TutorAgent:
    """管理共享模型客户端与启动期 MCP 工具，为每轮会话创建独立 Agent Graph。"""

    def __init__(
        self,
        *,
        model: BaseChatModel | None = None,
        cfg: AppSettings | None = None,
    ) -> None:
        """初始化唯一基础模型；每轮按请求复制思考参数，不重复创建客户端。

        Args:
            model: 测试或集成场景注入的模型。
            cfg: 运行配置，缺省使用应用配置。
        """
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
        """为当前会话创建独立 Graph，并转发执行事件。

        Args:
            prepared: 已准备的本轮消息、身份及思考开关。
            result: 本轮观测和上下文结果容器。
            backend: 当前会话的工作区后端。

        Yields:
            由流式执行层生成的正文、思考、工具和上下文事件。

        Raises:
            RuntimeError: 当前模式的对话模型未配置。
        """
        cfg = self.cfg
        model = (
            configure_model_thinking(
                self.model,
                cfg,
                enable_thinking=prepared.enable_thinking,
            )
            if self.model is not None
            else None
        )
        # 摘要固定使用非思考模式，避免摘要请求也消耗思考 Token。
        summary_model = self.model
        token = REASONING_CONTEXT.set(cfg.agent.llm.source_id)
        try:
            if model is None or summary_model is None:
                raise RuntimeError("对话能力未启用")
            # 复用底层模型客户端；本轮模型副本只覆盖供应商思考参数。
            graph = build_tutor_agent(
                model, summary_model, backend=backend, principal=prepared.principal,
                result=result, cfg=cfg, mcp_tools=self.mcp_tools,
            )
            async for event in stream_graph(
                graph, prepared.messages, result, max_steps=cfg.agent.execution.max_steps,
                context_window=cfg.agent.context.context_window, principal=prepared.principal,
                max_concurrency=cfg.agent.execution.max_concurrency,
            ):
                yield event
        finally:
            REASONING_CONTEXT.reset(token)
