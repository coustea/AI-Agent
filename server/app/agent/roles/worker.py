"""装配文件操作、命令执行与动态 MCP 工具的 Worker 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.skills import SkillsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ClearToolUsesEdit,
    ContextEditingMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    SummarizationMiddleware,
    ToolErrorMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.agent.mcp.middleware import MCPToolsMiddleware
from app.agent.execution.middleware.tool_scope import ToolScopeMiddleware
from app.agent.execution.middleware.observability import ObservabilityMiddleware
from app.agent.prompts.loader import build_workspace_prompt, join_blocks, load_prompt
from app.agent.sandbox import build_backend
from app.agent.execution.contracts import AgentRunContext
from app.agent.execution.errors import format_tool_error
from app.agent.mcp.runtime import mcp_policy_for
from app.agent.model.client import model_gate_context_counter
from app.agent.tools.attachments import list_attachments, read_document
from app.agent.tools.vision import review


def build_worker_agent(
    model: BaseChatModel,
    run_ctx: AgentRunContext,
) -> SubAgent:
    """使用本轮共享上下文显式装配工作包执行智能体。"""
    cfg = run_ctx.cfg
    execution = cfg.agent.execution
    prompt = load_prompt("roles/worker")

    worker_backend = build_backend(
        run_ctx.principal, skills_dir=cfg.skills_dir,
        shell_timeout=execution.shell_timeout, role="worker",
        process_tracker=run_ctx.process_tracker,
    )

    tools: list[BaseTool] = []
    if cfg.agent.vision.enabled:
        tools.append(review)
    if run_ctx.tools is not None:
        tools.extend([list_attachments, read_document])
    tools.extend(run_ctx.extra_tools)

    middleware: list[AgentMiddleware] = [
        SkillsMiddleware(
            backend=worker_backend,
            sources=["/skills/"],
            system_prompt=load_prompt("middleware/skills").body,
        ),
        ModelCallLimitMiddleware(
            run_limit=execution.subagent_max_model_calls,
            exit_behavior="error",
        ),
        ObservabilityMiddleware("worker", principal=run_ctx.principal),
        ToolScopeMiddleware("worker", run_ctx),
        ToolErrorMiddleware(on_error=format_tool_error),
    ]
    if run_ctx.mcp_session is not None:
        mcp_policy = mcp_policy_for(cfg, "worker")
        if mcp_policy is not None:
            middleware.append(MCPToolsMiddleware(run_ctx.mcp_session, mcp_policy))
    middleware.extend([
        FilesystemMiddleware(
            backend=worker_backend,
            tools=["ls", "read_file", "write_file", "edit_file", "delete", "glob", "grep", "execute"],
            max_execute_timeout=execution.shell_timeout,
            tool_token_limit_before_evict=4096,
            # 内联图片由框架自动卸载为内容寻址 Blob，调用模型前再恢复校验。
            offload_binary_content=True,
        ),
        ContextEditingMiddleware(
            edits=[
                ClearToolUsesEdit(
                    # 网关上下文占比按百万刻度映射，先清理旧工具结果再触发摘要。
                    trigger=720_000,
                    keep=cfg.agent.context.tool_results_keep,
                    clear_tool_inputs=True,
                    placeholder="[早先工具结果已清理]",
                ),
            ],
            token_counter=model_gate_context_counter,
        ),
        SummarizationMiddleware(
            model=model,
            trigger=("tokens", 850_000),
            keep=("messages", 8),
            token_counter=model_gate_context_counter,
            trim_tokens_to_summarize=None,
        ),
        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),
        ModelRefusalMiddleware(),
    ])

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": join_blocks(
            prompt.body,
            build_workspace_prompt(cfg, role="worker"),
        ),
        "tools": tools,
        "middleware": middleware,
    }
