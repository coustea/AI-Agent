"""装配文件操作、命令执行与动态 MCP 工具的 Worker 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ContextEditingMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.chat.middleware.context import ToolHistoryEdit
from app.chat.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.chat.middleware.multimodal import MultimodalInputMiddleware
from app.chat.middleware.summary import build_summary_middleware, get_context_budget
from app.chat.middleware.tokens import TokenMiddleware, count_context_tokens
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
    """创建局部模块执行智能体，按委派边界完成实现和模块验证。

    Args:
        model: 本轮选定的共享模型客户端。
        summary_model: 滚动摘要使用的共享模型客户端。
        backend: 当前会话的工作区后端。
        principal: 运行身份及授权目录。
        result: 本轮观测结果，不由子代理捕获主上下文。
        cfg: 模型调用限额、命令时限、重试及上下文配置。
        mcp_tools: 启动时动态注册并授权给 Worker 的 MCP 工具。
        paths: 本轮工作区路径提示块。

    Returns:
        含独立中间件实例的 Worker 定义，由 SubAgentMiddleware 编译。
    """
    # Worker 与 Tutor 使用完全相同的输入与输出预算。
    budget = get_context_budget(cfg)
    prompt = load_prompt("agents/worker")
    worker_backend = backend.for_subagent(principal, readonly=False)

    # 文件工具与 execute 由 WorkspaceFilesystemMiddleware 提供，不在此重复注册。
    tools: list[BaseTool] = [
        *(tool for tool in (build_vision_review(cfg),) if tool is not None),
        *mcp_tools,
    ]

    middleware: list[AgentMiddleware] = [
        SkillsMiddleware(
            backend=worker_backend,
            sources=[str(cfg.skills_dir.resolve()) + "/"],
            system_prompt=load_prompt(
                "middleware/skills",
                variables=("skills_locations", "skills_load_warnings", "skills_list"),
            ).body,
        ),
        ModelCallLimitMiddleware(
            run_limit=cfg.agent.execution.max_steps,
            exit_behavior="error",
        ),
        WorkspaceFilesystemMiddleware(
            backend=worker_backend,
            max_execute_timeout=cfg.agent.execution.run_timeout,
        ),
        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),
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
            name="worker",
            # 使用 Worker 自己的权限视图归档摘要，不借用 Tutor 的完整后端。
            backend=worker_backend,
            cfg=cfg,
            budget=budget,
        ),
        ModelRetryMiddleware(
            max_retries=cfg.agent.execution.model_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),
        TraceMiddleware("worker", result=result, principal=principal),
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
        "system_prompt": join_blocks(prompt.body, load_prompt("workspace").body, paths),
        "tools": tools,
        "middleware": middleware,
    }
