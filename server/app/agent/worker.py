"""装配文件操作、命令执行与动态 MCP 工具的 Worker 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.skills import SkillsMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.agent.backend import build_backend
from app.agent.contracts import AgentRunContext
from app.agent.middleware.context import ToolHistoryMiddleware
from app.agent.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.middleware.model_input import ContextInputMiddleware, ModelInputMiddleware, ModelResponseMiddleware
from app.agent.middleware.summary import build_summary_middleware
from app.agent.middleware.tool_guard import FileMutationMiddleware, ShellGuardMiddleware
from app.agent.middleware.tool_result import ToolMediaMiddleware, format_tool_error
from app.agent.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.model import RETRY_ERRORS
from app.agent.prompt import build_execution_paths, join_blocks, load_prompt
from app.agent.tools.vision import review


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
        ToolTraceMiddleware("worker", principal=run_ctx.principal),
        ToolMediaMiddleware(run_ctx.principal.workspace_dir),
        ToolErrorMiddleware(on_error=format_tool_error),
        WorkspaceFilesystemMiddleware(
            backend=worker_backend,
            role="worker",
            max_execute_timeout=execution.shell_timeout,
            tool_token_limit_before_evict=context.tool_result_tokens,
        ),
        ContextInputMiddleware(allow_images=cfg.agent.llm.image_inputs, source_id=cfg.agent.llm.source_id),
        ToolHistoryMiddleware(
            trigger=max(1, int(budget * context.tool_clear_ratio)),
            clear_at_least=max(1, int(budget * context.tool_clear_min_ratio)),
            keep=context.tool_results_keep,
        ),
        build_summary_middleware(model, name="worker", backend=worker_backend, cfg=cfg),
        ModelInputMiddleware("worker", principal=run_ctx.principal, cfg=cfg),
        ModelRetryMiddleware(
            max_retries=execution.model_retries,
            retry_on=RETRY_ERRORS,
            initial_delay=5.0,
            on_failure="error",
        ),
        ModelTraceMiddleware("worker", principal=run_ctx.principal),
        ModelResponseMiddleware(source_id=cfg.agent.llm.source_id),
        ModelRefusalMiddleware(),
        ShellGuardMiddleware(),
        FileMutationMiddleware(backend=worker_backend, file_locks=run_ctx.file_locks),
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
