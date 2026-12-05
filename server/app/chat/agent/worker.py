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
from app.chat.middleware.summary import build_summary_middleware
from app.chat.middleware.tool_guard import ToolGuardMiddleware
from app.chat.middleware.tool_result import build_tool_error_middleware
from app.chat.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import build_execution_paths, join_blocks, load_prompt
from app.chat.workspace import build_backend
from app.chat.tools.vision import review


def build_worker_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> SubAgent:
    """使用本轮共享上下文创建局部模块执行智能体。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    context = cfg.agent.context
    budget = cfg.agent.input_budget
    prompt = load_prompt("agents/worker")

    worker_backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=cfg.agent.execution.shell_timeout, role="worker",
    )

    tools: list[BaseTool] = list(run_ctx.mcp_tools)
    if cfg.agent.vision.model:
        tools.insert(0, review)

    middleware: list[AgentMiddleware] = [
        SkillsMiddleware(
            backend=worker_backend,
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
            run_limit=execution.subagent_max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware("worker", result=run_ctx.result, principal=run_ctx.principal),
        build_tool_error_middleware(),
        WorkspaceFilesystemMiddleware(
            backend=worker_backend,
            role="worker",
            max_execute_timeout=execution.shell_timeout,
            tool_token_limit_before_evict=context.tool_result_tokens,
        ),
        RequestContextEditingMiddleware(edits=[ToolHistoryEdit(
            trigger=max(1, int(budget * context.tool_clear_ratio)),
            clear_at_least=max(1, int(budget * context.tool_clear_min_ratio)),
            keep=context.tool_results_keep,
            clear_tool_inputs=True,
        )]),
        build_summary_middleware(model, name="worker", backend=worker_backend, cfg=cfg),
        ModelRetryMiddleware(
            max_retries=execution.model_retries,
            retry_on=RETRY_ERRORS,
            initial_delay=5.0,
            on_failure="error",
        ),
        ModelTraceMiddleware("worker", result=run_ctx.result, principal=run_ctx.principal, cfg=cfg),
        ModelRefusalMiddleware(),
        ToolGuardMiddleware(backend=worker_backend, file_locks=run_ctx.file_locks),
    ]

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": join_blocks(
            prompt.body,
            load_prompt("workspace").body,
            build_execution_paths(run_ctx.principal, cfg),
        ),
        "tools": tools,
        "middleware": middleware,
    }
