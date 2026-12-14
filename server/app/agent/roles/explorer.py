"""装配只读文件检索与联网搜索的 Explorer 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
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
from app.agent.harness.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.prompts.loader import build_workspace_prompt, join_blocks, load_prompt
from app.agent.runtime.backend import build_backend
from app.agent.runtime.contracts import AgentRunContext
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import RETRY_ERRORS
from app.agent.tools.attachments import build_find_attachments_tool, build_search_document_tool
from app.agent.tools.search import build_search_knowledge_tool, web_search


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
        shell_timeout=execution.shell_timeout, role="explorer",
    )
    tools: list[BaseTool] = [build_search_knowledge_tool(run_ctx.search_personal_knowledge)]
    if cfg.search.api_key:
        tools.append(web_search)
    if run_ctx.find_attachments is not None:
        tools.append(build_find_attachments_tool(run_ctx.find_attachments))
        tools.append(build_search_document_tool(
            run_ctx.find_attachments, backend, agent_name="explorer",
        ))

    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(
            run_limit=execution.subagent_max_model_calls,
            exit_behavior="error",
        ),
        ToolTraceMiddleware("explorer", principal=run_ctx.principal),
        ToolErrorMiddleware(on_error=format_tool_error),
        ToolMediaMiddleware(run_ctx.principal.workspace_dir),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            role="explorer",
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
        build_summary_middleware(model, name="explorer", backend=backend, cfg=cfg),
        ModelInputMiddleware("explorer", backend, resolve_attachment=run_ctx.resolve_attachment),
        ModelRetryMiddleware(
            max_retries=execution.model_retries,
            retry_on=RETRY_ERRORS,
            initial_delay=5.0,
            on_failure="error",
        ),
        ModelTraceMiddleware("explorer", principal=run_ctx.principal),
        ModelResponseMiddleware(
            agent_name="explorer",
            source_id=cfg.agent.llm.source_id,
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        ModelRefusalMiddleware(),
    ]

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": join_blocks(
            prompt.body,
            build_workspace_prompt(run_ctx.principal, cfg, role="explorer"),
        ),
        "tools": tools,
        "middleware": middleware,
    }
