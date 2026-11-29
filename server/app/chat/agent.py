"""共享模型客户端，并为每轮身份显式装配 Tutor、Explorer、Worker 三个智能体。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from deepagents import SubAgent
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.memory import MemoryMiddleware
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

from app.chat.context import PreparedTurn
from app.chat.middleware import collect_private_state_keys
from app.chat.middleware.context import CaptureContextMiddleware, build_context_editing
from app.chat.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.chat.middleware.summary import build_summary_middleware
from app.chat.middleware.tokens import ContextTokenMiddleware
from app.chat.middleware.tool_guard import guard_tool_call
from app.chat.middleware.tool_result import ToolResultMiddleware
from app.chat.middleware.trace import TraceMiddleware
from app.chat.model import RETRY_ERRORS, build_chat_model
from app.chat.prompt import (
    TODO_TOOL_DESCRIPTION,
    build_execution_paths,
    join_blocks,
    load_prompt,
)
from app.chat.schemas import AgentEvent, RunResult
from app.chat.stream import stream_graph
from app.chat.tools import build_search_tools
from app.chat.workspace import ChatPrincipal, WorkspaceBackend
from app.config import AppSettings, settings


def build_common_middleware(
    name: str,
    filesystem: AgentMiddleware[Any, Any],
    *,
    backend: WorkspaceBackend,
    principal: ChatPrincipal,
    result: RunResult,
    cfg: AppSettings,
    summary_model: BaseChatModel,
    budget: int,
    capture: AgentMiddleware[Any, Any] | None = None,
) -> list[AgentMiddleware[Any, Any]]:
    """按固定顺序实例化三个代理共用的中间件，不实现任何中间件行为。

    Args:
        name: 当前代理名称，用于区分并行执行的进度与日志。
        filesystem: 当前代理专属的文件工具中间件。
        backend: 本轮会话的组合后端。
        principal: 已认证身份和目录。
        result: 本轮观测和结果容器。
        cfg: 运行配置。
        summary_model: 用于滚动摘要的模型。
        budget: 模型输入 Token 预算。
        capture: 仅主代理需要装配的上下文捕获中间件。

    Returns:
        顺序固定、彼此独立的中间件列表。
    """
    return [
        ModelCallLimitMiddleware(run_limit=cfg.chat.max_steps, exit_behavior="error"),
        filesystem,
        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),
        build_summary_middleware(
            summary_model,
            name=name,
            backend=backend,
            principal=principal,
            result=result,
            cfg=cfg,
            budget=budget,
        ),
        build_context_editing(budget),
        ContextTokenMiddleware(name),
        *([capture] if capture is not None else []),
        ModelRetryMiddleware(
            max_retries=cfg.text_model.max_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),
        TraceMiddleware(name, result=result, principal=principal),
        ToolResultMiddleware(),
        guard_tool_call,
        ModelRefusalMiddleware(),
    ]


def build_graph(
    model: BaseChatModel,
    summary_model: BaseChatModel,
    *,
    backend: WorkspaceBackend,
    principal: ChatPrincipal,
    result: RunResult,
    cfg: AppSettings,
    tools: list[BaseTool],
) -> CompiledStateGraph:
    """装配本轮主代理与两个子代理，不缓存绑定租户目录的图。

    Args:
        model: 本轮思考开关对应的共享模型。
        summary_model: 用于滚动摘要的模型。
        backend: 本轮会话的实际组合后端。
        principal: 已认证身份和目录。
        result: 本轮观测和结果容器。
        cfg: 运行配置。
        tools: 已配置的外部工具。

    Returns:
        仅用于本轮的已编译主代理图。

    Raises:
        ValueError: 模型输入预算不为正。
    """
    budget = int(cfg.text_model.context_window * 0.95) - cfg.text_model.max_output_tokens
    if budget <= 0:
        raise ValueError("模型输入预算必须大于零")
    # 主代理与子代理共用同一份真实绝对路径，工具与 Bash 不再使用两套目录。
    paths = build_execution_paths(principal, backend, cfg)

    # Explorer：只读检索工作区与联网资料，没有任何写入或命令执行能力。
    explorer: SubAgent = {
        "name": "explorer",
        "description": "只读检索工作区和联网资料并返回摘要",
        "model": model,
        "system_prompt": join_blocks(load_prompt("explorer"), paths),
        "tools": tools,
        "middleware": build_common_middleware(
            "explorer",
            FilesystemMiddleware(backend=backend, tools=["ls", "read_file", "glob", "grep"]),
            backend=backend,
            principal=principal,
            result=result,
            cfg=cfg,
            summary_model=summary_model,
            budget=budget,
        ),
    }

    # Worker：在工作区分段编写、运行并校验产物。
    worker: SubAgent = {
        "name": "worker",
        "description": "在工作区分段编写、运行并校验产物",
        "model": model,
        "system_prompt": join_blocks(load_prompt("worker"), load_prompt("writing"), paths),
        "tools": [],
        "middleware": build_common_middleware(
            "worker",
            WorkspaceFilesystemMiddleware(backend=backend, max_execute_timeout=cfg.chat.run_timeout),
            backend=backend,
            principal=principal,
            result=result,
            cfg=cfg,
            summary_model=summary_model,
            budget=budget,
        ),
    }

    # Tutor：任务规划、技能、记忆、子代理调度与完整文件执行能力。
    middleware = [
        TodoListMiddleware(
            system_prompt=load_prompt("todo"), tool_description=TODO_TOOL_DESCRIPTION
        ),
        SkillsMiddleware(
            backend=backend,
            sources=[str(cfg.skills_dir.resolve()) + "/"],
            system_prompt=load_prompt("skills"),
        ),
        MemoryMiddleware(
            backend=backend,
            sources=[str((principal.memory_dir / "AGENTS.md").resolve())],
            system_prompt=load_prompt("memory"),
            add_cache_control=True,
        ),
        # 只有主代理装配上下文捕获，避免子代理覆盖主代理的上下文与最终回答。
        *build_common_middleware(
            "tutor",
            WorkspaceFilesystemMiddleware(backend=backend, max_execute_timeout=cfg.chat.run_timeout),
            backend=backend,
            principal=principal,
            result=result,
            cfg=cfg,
            summary_model=summary_model,
            budget=budget,
            capture=CaptureContextMiddleware(result),
        ),
    ]

    return create_agent(
        model=model,
        tools=tools,
        middleware=[
            SubAgentMiddleware(
                backend=backend,
                subagents=[explorer, worker],
                private_state_keys=collect_private_state_keys(middleware),
            ),
            *middleware,
        ],
        name="tutor",
        system_prompt=join_blocks(load_prompt("tutor"), load_prompt("writing"), paths),
        context_schema=ChatPrincipal,
    )


class TutorAgent:
    """模型客户端可跨轮共享，Graph 和中间件由每轮直接创建。"""

    def __init__(
        self,
        *,
        model: BaseChatModel | None = None,
        cfg: AppSettings | None = None,
        extra_tools: list[BaseTool] | None = None,
    ) -> None:
        """构建固定思考开关的客户端，不在启动期绑定会话 Backend。"""
        self.cfg = cfg or settings
        self.model = model or build_chat_model(self.cfg, enable_thinking=False)
        self.thinking_model = model or build_chat_model(self.cfg, enable_thinking=True)
        self.tools = extra_tools if extra_tools is not None else build_search_tools(self.cfg)

    @property
    def enabled(self) -> bool:
        """只以实际模型配置判断对话功能是否启用。"""
        return self.model is not None

    async def stream_run(
        self, prepared: PreparedTurn, result: RunResult, backend: WorkspaceBackend
    ) -> AsyncIterator[AgentEvent]:
        """为当前身份构建图并转发原生流，不处理事务和运行超时。

        Args:
            prepared: 本轮已准备的模型输入与身份。
            result: 本轮观测和结果容器。
            backend: 本轮会话的组合后端。

        Yields:
            正文、思考、进度和上下文事件。

        Raises:
            RuntimeError: 对话模型未配置。
        """
        model = self.thinking_model if prepared.enable_thinking else self.model
        if model is None or self.thinking_model is None:
            raise RuntimeError("对话能力未启用")
        graph = build_graph(
            model,
            self.thinking_model,
            backend=backend,
            principal=prepared.principal,
            result=result,
            cfg=self.cfg,
            tools=self.tools,
        )
        async for event in stream_graph(
            graph,
            prepared.messages,
            result,
            max_steps=self.cfg.chat.max_steps,
            context_window=self.cfg.text_model.context_window,
            principal=prepared.principal,
        ):
            yield event
