"""装配文件操作、命令执行与动态 MCP 工具的 Worker 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.skills import SkillsMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.chat.agent import AgentRunContext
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
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import join_blocks, load_prompt


def build_worker_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
    *,
    review_tool: BaseTool | None = None,
    mcp_tools: list[BaseTool],
    paths: str,
) -> SubAgent:
    """使用本轮共享上下文创建局部模块执行智能体。"""
    cfg = run_ctx.cfg
    budget = cfg.agent.input_budget
    prompt = load_prompt("agents/worker")

    worker_backend = run_ctx.backend.for_subagent(
        run_ctx.principal,
        readonly=False,
    )

    tools: list[BaseTool] = [
        tool
        for tool in (review_tool, *mcp_tools)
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
            run_limit=cfg.agent.execution.subagent_max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware(
            "worker",
            result=run_ctx.result,
            principal=run_ctx.principal,
        ),
        build_tool_error_middleware(),
        WorkspaceFilesystemMiddleware(
            backend=worker_backend,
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
            name="worker",
            backend=worker_backend,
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
            "worker",
            result=run_ctx.result,
            principal=run_ctx.principal,
        ),
        ModelProtocolMiddleware(),
        ModelRefusalMiddleware(),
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
