"""装配只读文件检索与联网搜索的 Explorer 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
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
from app.chat.middleware.tool_result import build_tool_error_middleware
from app.chat.middleware.trace import (
    ModelProtocolMiddleware,
    ModelTraceMiddleware,
    ToolTraceMiddleware,
)
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import join_blocks, load_prompt


def build_explorer_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
    *,
    web_search: BaseTool | None = None,
    paths: str,
) -> SubAgent:
    """使用本轮共享上下文创建只读检索智能体。"""
    cfg = run_ctx.cfg
    budget = cfg.agent.input_budget
    prompt = load_prompt("agents/explorer")

    # Explorer 的文件工具只读；摘要归档写入会话工作区，但不访问长期记忆。
    readonly_backend = run_ctx.backend.for_subagent(run_ctx.principal, readonly=True)
    summary_backend = run_ctx.backend.for_subagent(run_ctx.principal, readonly=False)

    tools: list[BaseTool] = [web_search] if web_search is not None else []

    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(
            run_limit=cfg.agent.execution.subagent_max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware(
            "explorer",
            result=run_ctx.result,
            principal=run_ctx.principal,
        ),
        build_tool_error_middleware(),
        WorkspaceFilesystemMiddleware(
            backend=readonly_backend,
            tool_token_limit_before_evict=cfg.agent.context.tool_result_tokens,
            readonly=True,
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
            name="explorer",
            backend=summary_backend,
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
            "explorer",
            result=run_ctx.result,
            principal=run_ctx.principal,
        ),
        ModelProtocolMiddleware(),
        ModelRefusalMiddleware(),
    ]

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": join_blocks(prompt.body, paths),
        "tools": tools,
        "middleware": middleware,
    }
