"""装配只读研究型 Explorer 子智能体，仅暴露检索、读取与联网研究工具。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelRefusalMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.agent.mcp.middleware import MCPToolsMiddleware
from app.agent.execution.middleware.tool_scope import ToolScopeMiddleware
from app.agent.execution.middleware.observability import ObservabilityMiddleware
from app.agent.prompts.loader import build_system_prompt, load_prompt
from app.agent.sandbox import build_backend
from app.agent.execution.contracts import AgentRunContext
from app.agent.execution.errors import format_tool_error
from app.agent.mcp.runtime import mcp_policy_for
from app.agent.tools.attachments import list_attachments, read_document
from app.agent.tools.knowledge_search import search_knowledge
from app.agent.tools.vision import review
from app.agent.tools.web_fetch import webfetch
from app.agent.tools.web_search import web_search
from app.storage.workspace import PublicPathFilter


def build_explorer_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> SubAgent:
    """使用本轮共享上下文显式装配只读研究型子智能体。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    prompt = build_system_prompt(role="explorer")

    backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout, role="explorer",
        process_tracker=run_ctx.process_tracker,
    )
    tools: list[BaseTool] = [search_knowledge, webfetch, review]
    if cfg.search.api_key:
        tools.append(web_search)
    if run_ctx.tools is not None:
        tools.extend([list_attachments, read_document])

    middleware: list[AgentMiddleware] = [
        SkillsMiddleware(
            backend=backend,
            sources=["/skills/"],
            system_prompt=load_prompt("middleware/skills").body,
        ),
        ObservabilityMiddleware(
            "explorer",
            principal=run_ctx.principal,
            paths=PublicPathFilter(
                workspace_dir=run_ctx.principal.workspace_dir,
                memory_dir=run_ctx.principal.memory_dir,
                skills_dir=cfg.skills_dir,
            ),
        ),
        ToolScopeMiddleware("explorer", run_ctx),
        ToolErrorMiddleware(on_error=format_tool_error),
    ]
    if run_ctx.mcp_session is not None:
        mcp_policy = mcp_policy_for(cfg, "explorer")
        if mcp_policy is not None:
            middleware.append(MCPToolsMiddleware(run_ctx.mcp_session, mcp_policy))
    middleware.extend([
        FilesystemMiddleware(
            backend=backend,
            # 研究角色只读工作区资料：不提供写入、删除或 Shell 执行工具，避免形成下载/脚本循环。
            tools=["ls", "read_file", "glob", "grep"],
            tool_token_limit_before_evict=16384,
            # 内联图片由框架自动卸载为内容寻址 Blob，调用模型前再恢复校验。
            offload_binary_content=True,
        ),
        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),
        ModelRefusalMiddleware(),
    ])

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": prompt.body,
        "tools": tools,
        "middleware": middleware,
    }
