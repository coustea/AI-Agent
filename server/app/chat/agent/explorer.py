
"""装配只读文件检索与联网搜索的 Explorer 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.chat.middleware.context import RequestContextEditingMiddleware, ToolHistoryEdit
from app.chat.middleware.multimodal import MultimodalInputMiddleware
from app.chat.middleware.summary import build_summary_middleware, get_context_budget
from app.chat.middleware.tokens import TokenMiddleware
from app.chat.middleware.tool_guard import guard_tool_call
from app.chat.middleware.tool_result import ToolResultMiddleware
from app.chat.middleware.trace import TraceMiddleware
from app.chat.model import RETRY_ERRORS
from app.chat.prompt import join_blocks, load_prompt
from app.chat.schemas import RunResult
from app.chat.tools.search import build_web_search
from app.chat.workspace import ChatPrincipal, WorkspaceBackend
from app.config import AppSettings

def build_explorer_agent(
    model: BaseChatModel,
    summary_model: BaseChatModel,
    *,
    backend: WorkspaceBackend,
    principal: ChatPrincipal,
    result: RunResult,
    cfg: AppSettings,
    paths: str,
) -> SubAgent:
    """创建只读检索智能体，负责文件检索、联网搜索与信息归纳。"""

    budget = get_context_budget(cfg)
    prompt = load_prompt("agents/explorer")

    # Explorer 的文件操作只读。
    readonly_backend = backend.for_subagent(principal, readonly=True)

    # 摘要归档需要写入会话工作区，但不允许访问长期记忆。
    summary_backend = backend.for_subagent(principal, readonly=False)

    tools: list[BaseTool] = [
        tool
        for tool in (build_web_search(cfg),)
        if tool is not None
    ]

    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(
            run_limit=cfg.agent.execution.max_model_calls,
            exit_behavior="error",
        ),

        # 只提供读取和检索工具，不提供写入和 Shell。
        FilesystemMiddleware(
            backend=readonly_backend,
            tools=["ls", "read_file", "glob", "grep"],
        ),

        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),

        # 先清理历史工具结果，再执行滚动摘要。
        RequestContextEditingMiddleware(
            edits=[
                ToolHistoryEdit(
                    trigger=max(
                        1,
                        int(budget * cfg.agent.context.tool_clear_ratio),
                    ),
                    keep=cfg.agent.context.tool_results_keep,
                    clear_tool_inputs=True,
                )
            ],
        ),

        build_summary_middleware(
            summary_model,
            name="explorer",
            backend=summary_backend,
            cfg=cfg,
        ),

        ModelRetryMiddleware(
            max_retries=cfg.agent.execution.model_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),

        TraceMiddleware(
            "explorer",
            result=result,
            principal=principal,
        ),

        ModelRefusalMiddleware(),

        MultimodalInputMiddleware(
            workspace_root=principal.workspace_dir,
            max_image_bytes=cfg.chat.max_attachment_bytes,
            enabled=cfg.agent.llm.supports_images,
        ),

        TokenMiddleware("explorer"),
        ToolResultMiddleware(),
        guard_tool_call,
    ]

    return {
        "name": prompt.name,
        "description": prompt.description,
        "model": model,
        "system_prompt": join_blocks(prompt.body, paths),
        "tools": tools,
        "middleware": middleware,
    }