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

from app.agent.harness.middleware.context import ToolHistoryMiddleware
from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.harness.middleware.media import ToolMediaMiddleware
from app.agent.harness.middleware.model_input import (
    ContextInputMiddleware,
    ModelInputMiddleware,
    ModelResponseMiddleware,
)
from app.agent.harness.middleware.summary import build_summary_middleware
from app.agent.harness.middleware.tool_guard import FileMutationMiddleware, ShellGuardMiddleware
from app.agent.harness.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.prompts.loader import build_execution_paths, join_blocks, load_prompt
from app.agent.runtime.backend import build_backend
from app.agent.runtime.contracts import AgentRunContext
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import RETRY_ERRORS
from app.agent.tools.attachments import build_find_attachments_tool, build_search_document_tool
from app.agent.tools.vision import build_review_tool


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
        process_tracker=run_ctx.process_tracker,
    )

    tools: list[BaseTool] = list(run_ctx.mcp_tools)
    if run_ctx.find_attachments is not None:
        tools.insert(0, build_search_document_tool(
            run_ctx.find_attachments, worker_backend, agent_name="worker",
        ))
        tools.insert(0, build_find_attachments_tool(run_ctx.find_attachments))
    if cfg.agent.vision.model:
        tools.insert(0, build_review_tool(
            worker_backend, agent_name="worker", resolve_attachment=run_ctx.resolve_attachment,
        ))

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
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        ContextInputMiddleware(
            allow_images=cfg.agent.llm.image_inputs,
            source_id=cfg.agent.llm.source_id,
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        ToolHistoryMiddleware(
            trigger=max(1, int(budget * context.tool_clear_ratio)),
            clear_at_least=max(1, int(budget * context.tool_clear_min_ratio)),
            keep=context.tool_results_keep,
        ),
        build_summary_middleware(model, name="worker", backend=worker_backend, cfg=cfg),
        ModelInputMiddleware("worker", worker_backend, resolve_attachment=run_ctx.resolve_attachment),
        ModelRetryMiddleware(
            max_retries=execution.model_retries,
            retry_on=RETRY_ERRORS,
            initial_delay=5.0,
            on_failure="error",
        ),
        ModelTraceMiddleware("worker", principal=run_ctx.principal),
        ModelResponseMiddleware(
            agent_name="worker",
            source_id=cfg.agent.llm.source_id,
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        ModelRefusalMiddleware(),
        ShellGuardMiddleware(),
        FileMutationMiddleware(backend=worker_backend),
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
