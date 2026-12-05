"""上下文编辑策略：按完整请求预算清理工具历史，并保留必要调用摘要。"""

from __future__ import annotations

from collections.abc import Sequence

from langchain.agents.middleware import ClearToolUsesEdit, ContextEditingMiddleware
from langchain.agents.middleware.context_editing import TokenCounter
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, BaseMessage

from app.chat.messages import preview_args
from app.chat.middleware.summary import effective_messages
from app.chat.middleware.tokens import count_context_tokens


class RequestContextEditingMiddleware(ContextEditingMiddleware):
    """让官方工具历史清理策略按当前模型请求的完整输入计算阈值。

    官方 token_counter 不接收 ModelRequest，因此这里仅覆写请求计数器解析入口，
    其余清理、配对和保留策略全部沿用 ContextEditingMiddleware。
    """

    def _resolve_token_counter(self, request: ModelRequest) -> TokenCounter:
        """让官方清理策略按有效消息和本次系统、工具开销计数。"""
        def count(messages: Sequence[BaseMessage]) -> int:
            """投影摘要后的历史，避免重复计算已压缩前缀。"""
            history = effective_messages({**request.state, "messages": list(messages)})
            return count_context_tokens(
                history,
                system_message=request.system_message,
                tools=request.tools,
            )

        return count


class ToolHistoryEdit(ClearToolUsesEdit):
    """清理旧工具结果时保留工具名和短参数，避免留下空参数调用样例。"""

    def _build_cleared_tool_input_message(
        self,
        message: AIMessage,
        tool_call_id: str,
    ) -> AIMessage:
        cleared = super()._build_cleared_tool_input_message(message, tool_call_id)
        calls = [
            {**call, "args": preview_args(call["name"], call["args"])}
            if call.get("id") == tool_call_id
            else call
            for call in message.tool_calls
        ]
        return cleared.model_copy(update={"tool_calls": calls})
