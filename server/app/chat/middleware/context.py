"""主代理上下文捕获与工具历史裁剪的中间件装配。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from langchain.agents.middleware import (
    AgentMiddleware,
    ClearToolUsesEdit,
    ContextEditingMiddleware,
)
from langchain.agents.middleware.types import ModelRequest, ModelResponse
from langchain_core.messages import AIMessage

from app.chat.messages import validate_messages
from app.chat.middleware.filesystem import ClearSuccessfulWritesEdit
from app.chat.middleware.tokens import count_context_tokens
from app.chat.schemas import RunResult


class CaptureContextMiddleware(AgentMiddleware):
    """在全部输入转换后捕获真实模型上下文与最终回答。"""

    def __init__(self, result: RunResult) -> None:
        """保存本轮结果容器，供流式终态保存使用。"""
        self.result = result

    async def awrap_model_call(
        self,
        request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse]],
    ) -> ModelResponse:
        """校验实际模型输入、记录快照并识别无效工具调用。

        Args:
            request: 已完成摘要与裁剪、即将发送给模型的请求。
            handler: 框架归一化的下游模型调用入口。

        Returns:
            原始模型响应，异常直接向外抛出。

        Raises:
            ValueError: 模型返回无法解析的工具调用。
        """
        validate_messages(request.messages)
        # 此处已完成摘要与裁剪，快照必须来自实际模型输入，而不是原始 Graph State。
        self.result.context_messages = list(request.messages)
        response = await handler(request)
        for message in response.result:
            if isinstance(message, AIMessage) and message.invalid_tool_calls:
                raise ValueError("模型返回了无法解析的工具调用")
            if isinstance(message, AIMessage) and not message.tool_calls:
                self.result.final_message = message
        return response


def build_context_editing(budget: int) -> ContextEditingMiddleware:
    """按固定预算装配官方工具历史裁剪，保留最近写入正文与全部执行回执。

    Args:
        budget: 模型输入 Token 预算。

    Returns:
        已装配写入归档与工具历史裁剪的官方中间件。
    """
    return ContextEditingMiddleware(
        edits=[
            ClearSuccessfulWritesEdit(),
            ClearToolUsesEdit(
                trigger=int(budget * 0.45),
                keep=4,
                exclude_tools=["read_file", "write_file", "append_file"],
                clear_tool_inputs=False,
            ),
        ],
        token_counter=count_context_tokens,
    )
