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
from app.chat.middleware.summary import build_summary_middleware
from app.chat.middleware.tool_result import build_tool_error_middleware
from app.chat.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import build_execution_paths, join_blocks, load_prompt
from app.chat.workspace import build_backend
from app.chat.tools.search import web_search


def build_explorer_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> SubAgent:
    """使用本轮共享上下文创建只读检索智能体。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    context = cfg.agent.context
    budget = cfg.agent.input_budget
    prompt = load_prompt("agents/explorer")

    backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=cfg.agent.execution.shell_timeout, role="explorer",
    )
    tools: list[BaseTool] = [web_search] if cfg.search.api_key else []

    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(
            run_limit=execution.subagent_max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware("explorer", result=run_ctx.result, principal=run_ctx.principal),
        build_tool_error_middleware(),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            role="explorer",
            max_execute_timeout=execution.shell_timeout,
            tool_token_limit_before_evict=context.tool_result_tokens,
        ),
        RequestContextEditingMiddleware(edits=[ToolHistoryEdit(
            trigger=max(1, int(budget * context.tool_clear_ratio)),
            clear_at_least=max(1, int(budget * context.tool_clear_min_ratio)),
            keep=context.tool_results_keep,
            clear_tool_inputs=True,
        )]),
        build_summary_middleware(model, name="explorer", backend=backend, cfg=cfg),
        ModelRetryMiddleware(
            max_retries=execution.model_retries,
            retry_on=RETRY_ERRORS,
            initial_delay=5.0,
            on_failure="error",
        ),
        ModelTraceMiddleware("explorer", result=run_ctx.result, principal=run_ctx.principal, cfg=cfg),
        ModelRefusalMiddleware(),
    ]

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": join_blocks(prompt.body, build_execution_paths(run_ctx.principal, cfg)),
        "tools": tools,
        "middleware": middleware,
    }
