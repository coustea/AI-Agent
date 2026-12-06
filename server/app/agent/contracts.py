"""Agent 单轮输入、事件与执行结果；不依赖 HTTP 模型或数据库。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from langchain_core.messages import BaseMessage
from langchain_core.tools import BaseTool

from app.config import AppSettings

AgentEvent = tuple[str, dict[str, Any]]
RunStatus = Literal["running", "completed", "failed", "cancelled"]
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CANCELLED = "cancelled"


@dataclass(frozen=True)
class ChatPrincipal:
    """由业务层提供的用户、会话及授权目录快照。"""

    user_id: str
    conversation_id: str
    workspace_dir: Path
    memory_dir: Path


@dataclass
class RunResult:
    """本轮回答、用量与有效上下文，由流处理层归并图事件。"""

    final_message: BaseMessage | None = None
    run_id: str | None = None
    thinking_ms: int = 0
    status: RunStatus = "running"
    message_id: int = 0
    tool_calls: list[str] = field(default_factory=list)
    model_calls: int = 0
    model_usage: dict[str, dict[str, int]] = field(default_factory=dict)
    context_messages: list[BaseMessage] | None = None
    partial_text: str = ""
    error: str = ""
    request_tokens: int = 0
    request_breakdown: dict[str, int] | None = None
    context_tokens: int = 0
    context_breakdown: dict[str, int] | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    # 供应商支持的提示缓存命中量，用于判断重复上下文是否真的被复用。
    cached_tokens: int = 0
    # 实际同时执行的最大工具调用数，用于验证并发委派是否真的生效。
    peak_concurrency: int = 0
    elapsed_ms: int = 0

    @property
    def usage_complete(self) -> bool:
        """判断本轮所有模型调用是否均收到了供应商真实 usage。"""
        return (
            self.model_calls > 0
            and sum(item.get("usage_calls", 0) for item in self.model_usage.values())
            == self.model_calls
        )


@dataclass(frozen=True)
class AgentRunContext:
    """单轮智能体装配共用的不可变运行上下文，减少跨层重复传参。"""

    principal: ChatPrincipal
    cfg: AppSettings
    mcp_tools: tuple[BaseTool, ...] = ()
    file_locks: dict[Path, asyncio.Lock] = field(default_factory=dict)
