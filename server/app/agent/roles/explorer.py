"""装配只读文件检索与联网搜索的 Explorer 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from app.agent.harness.middleware.context import ToolHistoryMiddleware
from app.agent.harness.middleware.filesystem import WorkspaceFilesystemMiddleware
from app.agent.harness.middleware.media import ToolMediaMiddleware
from app.agent.harness.middleware.response import ModelResponseMiddleware
from app.agent.harness.middleware.summary import build_summary_middleware
from app.agent.harness.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.prompts.loader import build_workspace_prompt, join_blocks, load_prompt
from app.agent.runtime.backend import build_backend
from app.agent.runtime.contracts import AgentRunContext
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import configure_model_profile
from app.agent.tools.attachments import build_find_attachments_tool, build_search_document_tool
from app.agent.tools.search import build_search_knowledge_tool, web_search


def build_explorer_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> SubAgent:
    """使用本轮共享上下文创建只读检索智能体。"""
    cfg = run_ctx.cfg
    model = configure_model_profile(model, cfg.agent.llm)
    image_inputs = (getattr(model, "profile", None) or {}).get("image_inputs") is not False
    execution = cfg.agent.execution
    context = cfg.agent.context
    budget = cfg.agent.input_budget
    prompt = load_prompt("agents/explorer")

    # Explorer 使用只读纯文件后端，不装配 Shell/文件修改护栏与写工具。
    backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout, role="explorer",
    )
    # 只读检索工具：知识库、可选联网搜索、附件查询与文档检索。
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
        ToolHistoryMiddleware(
            trigger=max(1, int(budget * context.summary_trigger_ratio)),
            keep=context.tool_results_keep,
            image_inputs=image_inputs,
        ),
        build_summary_middleware(model, name="explorer", backend=backend, cfg=cfg),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            role="explorer",
            max_execute_timeout=execution.shell_timeout,
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        UnsupportedContentMiddleware(),
        ModelTraceMiddleware("explorer", principal=run_ctx.principal, input_budget=budget),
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
        # Explorer 不加 memory 提示词，工作区说明也只保留路径 XML 块。
        "system_prompt": join_blocks(
            prompt.body,
            build_workspace_prompt(run_ctx.principal, cfg, role="explorer"),
        ),
        "tools": tools,
        "middleware": middleware,
    }
