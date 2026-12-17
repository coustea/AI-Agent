"""装配具备完整工作区执行权限与检索业务工具的 Explorer 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.skills import SkillsMiddleware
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
from app.agent.harness.middleware.filesystem import (
    FileMutationMiddleware,
    WorkspaceFilesystemMiddleware,
)
from app.agent.harness.middleware.media import ToolMediaMiddleware
from app.agent.harness.middleware.response import ModelResponseMiddleware
from app.agent.harness.middleware.summary import build_summary_middleware
from app.agent.harness.middleware.tool_guard import ShellGuardMiddleware
from app.agent.harness.middleware.trace import ModelTraceMiddleware, ToolTraceMiddleware
from app.agent.prompts.loader import build_workspace_prompt, join_blocks, load_prompt
from app.agent.runtime.backend import build_backend
from app.agent.runtime.contracts import AgentRunContext
from app.agent.runtime.errors import format_tool_error
from app.agent.runtime.model import configure_model_spec
from app.agent.runtime.model_gate import get_default_model_runtime
from app.agent.tools.attachments import build_find_attachments_tool, build_search_document_tool
from app.agent.runtime.mcp import DEFAULT_MCP_CONFIG
from app.agent.tools.search import build_search_knowledge_tool, web_search
from app.agent.tools.vision import build_review_tool
from app.core.config import CONFIG_FILE, SERVER_DIR


def build_explorer_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> SubAgent:
    """使用本轮共享上下文创建研究型子智能体，与 Tutor/Worker 共享统一工作区权限。"""
    cfg = run_ctx.cfg
    runtime = run_ctx.runtime or get_default_model_runtime()
    model = configure_model_spec(model, runtime.spec)
    execution = cfg.agent.execution
    context = cfg.agent.context
    budget = runtime.input_budget
    prompt = load_prompt("agents/explorer")

    backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout, role="explorer",
        process_tracker=run_ctx.process_tracker,
    )
    # 业务工具：个人知识库、可选联网搜索、附件查询与文档检索；Shell 与文件工具由统一中间件提供。
    tools: list[BaseTool] = [build_search_knowledge_tool(run_ctx.search_personal_knowledge)]
    if cfg.search.api_key:
        tools.append(web_search)
    if cfg.agent.vision.enabled:
        tools.append(build_review_tool(
            backend, agent_name="explorer", resolve_attachment=run_ctx.resolve_attachment,
        ))
    if run_ctx.find_attachments is not None:
        tools.append(build_find_attachments_tool(run_ctx.find_attachments))
        tools.append(build_search_document_tool(
            run_ctx.find_attachments, backend, agent_name="explorer",
        ))

    middleware: list[AgentMiddleware] = [
        SkillsMiddleware(
            backend=backend,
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
        ToolTraceMiddleware("explorer", principal=run_ctx.principal),
        ToolErrorMiddleware(on_error=format_tool_error),
        ToolMediaMiddleware(run_ctx.principal.workspace_dir),
        ToolHistoryMiddleware(
            trigger=max(1, int(budget * context.summary_trigger_ratio)),
            keep=context.tool_results_keep,
            runtime=runtime,
        ),
        build_summary_middleware(model, name="explorer", backend=backend, cfg=cfg, runtime=runtime),
        WorkspaceFilesystemMiddleware(
            backend=backend,
            role="explorer",
            max_execute_timeout=execution.shell_timeout,
            allowed_roots=(run_ctx.principal.workspace_dir, cfg.skills_dir),
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        UnsupportedContentMiddleware(),
        ModelTraceMiddleware(
            "explorer", principal=run_ctx.principal, runtime=runtime,
        ),
        ModelResponseMiddleware(
            agent_name="explorer",
            source_id=cfg.agent.llm.source_id,
            resolve_attachment=run_ctx.resolve_attachment,
        ),
        ModelRefusalMiddleware(),
        # 最小护栏：仅拦截明确越界路径与宿主机高危操作，工作区内正常命令放行。
        ShellGuardMiddleware(
            workspace_dir=run_ctx.principal.workspace_dir,
            protected_files=(CONFIG_FILE, DEFAULT_MCP_CONFIG),
            isolated_roots=(
                (cfg.chat_workspace_dir, run_ctx.principal.user_id),
                (cfg.memory_dir, run_ctx.principal.user_id),
                (cfg.personal_kb_dir, run_ctx.principal.user_id),
            ),
            readonly_roots=(cfg.skills_dir,),
            server_root=SERVER_DIR,
        ),
        FileMutationMiddleware(backend=backend),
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
