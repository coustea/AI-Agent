
"""装配文件操作、命令执行与动态 MCP 工具的 Worker 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.chat.middleware.context import RequestContextEditingMiddleware, ToolHistoryEdit
from app.chat.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.chat.middleware.multimodal import MultimodalInputMiddleware
from app.chat.middleware.summary import build_summary_middleware, get_context_budget
from app.chat.middleware.tokens import TokenMiddleware
from app.chat.middleware.tool_guard import guard_tool_call
from app.chat.middleware.tool_result import ToolResultMiddleware
from app.chat.middleware.trace import TraceMiddleware
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import join_blocks, load_prompt
from app.chat.schemas import RunResult
from app.chat.tools.vision import build_vision_review
from app.chat.workspace import ChatPrincipal, WorkspaceBackend
from app.config import AppSettings

def build_worker_agent(
    model: BaseChatModel,
    summary_model: BaseChatModel,
    *,
    backend: WorkspaceBackend,
    principal: ChatPrincipal,
    result: RunResult,
    cfg: AppSettings,
    mcp_tools: list[BaseTool],
    paths: str,
) -> SubAgent:
    """创建局部模块执行智能体，按委派边界完成实现和模块验证。"""

    budget = get_context_budget(cfg)
    prompt = load_prompt("agents/worker")

    worker_backend = backend.for_subagent(
        principal,
        readonly=False,
    )

    # 文件工具和 execute 由 WorkspaceFilesystemMiddleware 提供。
    # mcp_tools 是启动阶段显式传入并授权的工具列表。
    tools: list[BaseTool] = [
        tool
        for tool in (build_vision_review(cfg), *mcp_tools)
        if tool is not None
    ]

    middleware: list[AgentMiddleware] = [
        SkillsMiddleware(
            backend=worker_backend,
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
            backend=worker_backend,
            max_execute_timeout=cfg.agent.execution.shell_timeout,
        ),

        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),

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
            name="worker",
            backend=worker_backend,
            cfg=cfg,
        ),

        ModelRetryMiddleware(
            max_retries=cfg.agent.execution.model_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),

        TraceMiddleware(
            "worker",
            result=result,
            principal=principal,
        ),

        ModelRefusalMiddleware(),

        MultimodalInputMiddleware(
            workspace_root=principal.workspace_dir,
            max_image_bytes=cfg.chat.max_attachment_bytes,
            enabled=cfg.agent.llm.supports_images,
        ),

        TokenMiddleware("worker"),
        ToolResultMiddleware(),
        guard_tool_call,
    ]

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": join_blocks(
            prompt.body,
            load_prompt("workspace").body,
            paths,
        ),
        "tools": tools,
        "middleware": middleware,
    }