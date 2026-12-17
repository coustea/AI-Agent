"""上下文编辑策略：按完整请求预算清理工具历史，并保留必要调用摘要。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

from deepagents.middleware.summarization import SUMMARIZATION_EVENT_KEY
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ExtendedModelResponse, ModelRequest, ModelResponse
from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from langgraph.types import Command

from app.agent.harness.context.images import reference_images
from app.agent.harness.context.messages import compact_tool_args, effective_messages
from app.agent.runtime.model_gate import ModelRuntime, get_default_model_runtime


def _message_key(message: BaseMessage) -> str | int:
    """优先按消息稳定 ID 匹配，缺失 ID 时退化为对象标识。"""
    # 图状态更新可能替换消息对象但保留 ID，优先用 ID 才能在原始状态中定位到同一条消息。
    return message.id if message.id is not None else id(message)


class ToolHistoryMiddleware(AgentMiddleware):
    """按完整输入预算裁剪工具历史，显式通过 Command 回写持久状态。"""

    def __init__(
        self,
        *,
        trigger: int,
        keep: int = 3,
        runtime: ModelRuntime | None = None,
    ) -> None:
        """保存清理阈值、最近保留工具结果数与 ModelGate 模型运行时。"""
        self.trigger = trigger
        self.keep = keep
        self.runtime = runtime or get_default_model_runtime()

    async def awrap_model_call(
        self, request: ModelRequest,
        handler: Callable[[ModelRequest], Awaitable[ModelResponse | ExtendedModelResponse]],
    ) -> ModelResponse | ExtendedModelResponse:
        """复用一次有效历史投影，仅在超过阈值时复制裁剪并将持久修改显式回写图状态。"""
        effective = effective_messages(request.messages, request.state.get(SUMMARIZATION_EVENT_KEY))
        # 预算计入系统提示词与工具 Schema，由 ModelGate 统一估算。
        counts = await self.runtime.tokenize_context(
            effective, system_message=request.system_message, tools=request.tools,
        )
        total = counts.total
        if total <= self.trigger:
            # 未触发阈值时不复制、不回写，保持零额外开销。
            return await handler(request)
        results = [msg for msg in effective if isinstance(msg, ToolMessage)]
        # 最近 keep 条工具结果完整保留，只清理更早的；已清理过的消息跳过避免重复处理。
        candidates = results[:-self.keep] if self.keep else results
        candidates = [msg for msg in candidates
                      if not msg.response_metadata.get("context_editing", {}).get("cleared")]
        if not candidates:
            return await handler(request)

        targets = {_message_key(message) for message in candidates}
        # owners 记录每个工具调用 ID 所属的 AIMessage 下标，倒序回写时才能把同次调用的参数一起压缩。
        owners: dict[str, int] = {}
        messages = request.messages
        mutated: dict[int, BaseMessage] = {}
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
            # 仅压缩被清理调用对应的参数，保留同一响应里其他调用原样不动。
            calls = [
                {**call, "args": compact_tool_args(call["args"], text_limit=300)}
                if call["id"] == call_id else call for call in ai.tool_calls
            ]
            updated = ai.model_copy(update={"tool_calls": calls})
            # 工具结果替换为占位文本并标记 cleared，后续预算统计与再次清理都能识别。
            content = message.content
            if isinstance(content, list) and any(
                isinstance(block, dict) and block.get("type") in {"image", "image_url"}
                for block in content
            ):
                cleared_content: str | list[Any] = reference_images(content)
            else:
                cleared_content = "[cleared]"
            replacement = message.model_copy(update={
                "artifact": None,
                "content": cleared_content,
                "response_metadata": {
                    **message.response_metadata,
                    "context_editing": {"cleared": True},
                },
            })
            if messages is request.messages:
                # 首次写入时才复制列表，未命中任何目标时不产生副本。
                messages = list(messages)
            messages[ai_index] = updated
            messages[index] = replacement
            mutated[ai_index] = updated
            mutated[index] = replacement

        if not mutated:
            return await handler(request)
        response = await handler(request.override(messages=messages))
        # 把被清理的消息按原顺序写回图状态，下一次模型调用读取到的是压缩后的历史。
        replacements = [mutated[idx] for idx in sorted(mutated)]
        return ExtendedModelResponse(model_response=response, command=Command(update={"messages": replacements}))
