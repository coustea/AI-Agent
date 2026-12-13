"""上下文编辑策略：按完整请求预算清理工具历史，并保留必要调用摘要。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.types import Command

from app.agent.harness.context.messages import compact_tool_args
from app.agent.harness.context.tokens import count_context_tokens, estimate_message_tokens, replace_message
from app.agent.harness.middleware.summary import effective_messages


def _message_key(message: BaseMessage) -> str | int:
    """优先按消息稳定 ID 匹配，缺失 ID 时退化为对象标识。"""
    return message.id if message.id is not None else id(message)


class ToolHistoryMiddleware(AgentMiddleware):
    """按完整输入预算裁剪工具历史，显式通过 Command 回写持久状态。"""

    def __init__(self, *, trigger: int, clear_at_least: int = 0, keep: int = 3) -> None:
        """保存清理阈值、最低释放量和最近保留的工具结果数。"""
        self.trigger = trigger
        self.clear_at_least = clear_at_least
        self.keep = keep

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """复用一次有效历史投影，仅在超过阈值时复制裁剪并将持久修改显式回写图状态。"""
        effective = effective_messages(request.messages, request.state.get(SUMMARIZATION_EVENT_KEY))
        total = count_context_tokens(
            effective, system_message=request.system_message, tools=request.tools,
        )
        if total <= self.trigger:
            return await handler(request)
        results = [msg for msg in effective if isinstance(msg, ToolMessage)]
        candidates = results[:-self.keep] if self.keep else results
        candidates = [msg for msg in candidates
                      if not msg.response_metadata.get("context_editing", {}).get("cleared")]
        if not candidates:
            return await handler(request)

        targets = {_message_key(message) for message in candidates}
        owners: dict[str, int] = {}
        messages = request.messages
        mutated: dict[int, BaseMessage] = {}
        cleared = 0
        for index, message in enumerate(request.messages):
            if isinstance(message, AIMessage):
                owners.update((call["id"], index) for call in message.tool_calls)
                continue
            if not isinstance(message, ToolMessage) or _message_key(message) not in targets:
                continue
            call_id = message.tool_call_id
            ai_index = owners.get(call_id)
            if ai_index is None:
                continue
            ai = messages[ai_index]
            if not isinstance(ai, AIMessage):
                continue
            calls = [
                {**call, "args": compact_tool_args(call["args"], text_limit=300)}
                if call["id"] == call_id else call for call in ai.tool_calls
            ]
            updated = replace_message(ai, tool_calls=calls)
            replacement = replace_message(
                message, artifact=None, content="[cleared]",
                response_metadata={**message.response_metadata, "context_editing": {"cleared": True}},
            )
            if messages is request.messages:
                messages = list(messages)
            messages[ai_index] = updated
            messages[index] = replacement
            mutated[ai_index] = updated
            mutated[index] = replacement
            cleared += estimate_message_tokens(message)[0] - estimate_message_tokens(replacement)[0]
            cleared += estimate_message_tokens(ai)[0] - estimate_message_tokens(updated)[0]
            if self.clear_at_least and cleared >= self.clear_at_least:
                break

        if not mutated:
            return await handler(request)
        response = await handler(request.override(messages=messages))
        replacements = [mutated[idx] for idx in sorted(mutated)]
        return ExtendedModelResponse(model_response=response, command=Command(update={"messages": replacements}))
