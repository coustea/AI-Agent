"""装配只读文件检索与联网搜索的 Explorer 子智能体。"""

from __future__ import annotations

from deepagents import SubAgent
from deepagents.middleware.filesystem import FilesystemMiddleware
from deepagents.middleware.patch_tool_calls import PatchToolCallsMiddleware
from deepagents.middleware.unsupported_content import UnsupportedContentMiddleware
from langchain.agents.middleware import (
    AgentMiddleware,
    ContextEditingMiddleware,
    ModelCallLimitMiddleware,
    ModelRefusalMiddleware,
    ModelRetryMiddleware,
)
from langchain_core.language_models import BaseChatModel
from langchain_core.tools import BaseTool

from app.chat.middleware.context import ToolHistoryEdit
from app.chat.middleware.multimodal import MultimodalInputMiddleware
from app.chat.middleware.summary import build_summary_middleware, get_context_budget
from app.chat.middleware.tokens import TokenMiddleware, count_context_tokens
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
    """创建只读检索智能体，负责文件检索、联网搜索与信息归纳。

    Args:
        model: 本轮选定的共享模型客户端。
        summary_model: 滚动摘要使用的共享模型客户端。
        backend: 当前会话的工作区后端。
        principal: 运行身份及授权目录。
        result: 本轮观测结果，不由子代理捕获主上下文。
        cfg: 模型调用限额、重试及上下文配置。
        paths: 本轮工作区路径提示块。

    Returns:
        含独立中间件实例的 Explorer 定义，由 SubAgentMiddleware 编译。
    """
    # Explorer 与 Tutor、Worker 共用同一模型输出上限和上下文工作预算。
    budget = get_context_budget(cfg)
    prompt = load_prompt("agents/explorer")
    readonly_backend = backend.for_subagent(principal, readonly=True)

    tools: list[BaseTool] = [
        *(tool for tool in (build_web_search(cfg),) if tool is not None),
    ]

    middleware: list[AgentMiddleware] = [
        ModelCallLimitMiddleware(
            run_limit=cfg.agent.execution.max_steps,
            exit_behavior="error",
        ),
        # 仅允许读取和检索文件，不提供写入与命令执行工具。
        FilesystemMiddleware(
            backend=readonly_backend,
            tools=["ls", "read_file", "glob", "grep"],
        ),
        PatchToolCallsMiddleware(),
        UnsupportedContentMiddleware(),
        ContextEditingMiddleware(
            edits=[
                ToolHistoryEdit(
                    trigger=int(budget * cfg.agent.context.tool_clear_ratio),
                    keep=cfg.agent.context.tool_results_keep,
                    clear_tool_inputs=True,
                )
            ],
            token_counter=count_context_tokens,
        ),
        build_summary_middleware(
            summary_model,
            name="explorer",
            # Explorer 工具只读，但摘要归档需要写入；用工作区权限视图而不是 Tutor 的完整后端，
            # 这样归档落在会话工作区，不获得长期记忆访问权。
            backend=backend.for_subagent(principal, readonly=False),
            cfg=cfg,
            budget=budget,
        ),
        ModelRetryMiddleware(
            max_retries=cfg.agent.execution.model_retries,
            retry_on=RETRY_ERRORS,
            on_failure="error",
        ),
        TraceMiddleware("explorer", result=result, principal=principal),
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
