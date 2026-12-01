"""上下文编辑策略：清理历史工具结果时保留可辨识的调用参数摘要。"""

from __future__ import annotations

from langchain.agents.middleware import ClearToolUsesEdit
from langchain_core.messages import AIMessage

from app.chat.messages import preview_args


class ToolHistoryEdit(ClearToolUsesEdit):
    """官方工具历史清理策略，但把参数替换为摘要而不是空对象。

    官方实现把已清理调用的参数置为 `{}`。历史消息里出现大量空参数调用后，模型会模仿
    这种形式，实际发起 `write_todos()`、`execute()`、`read_file()` 等空参数调用；同时
    文件路径、命令与检索词一并丢失，模型无法据此判断哪些工作已经完成。这里沿用官方
    的触发与保留策略，只把参数压缩成保留键名与短值的摘要。
    """

    def _build_cleared_tool_input_message(
        self,
        message: AIMessage,
        tool_call_id: str,
    ) -> AIMessage:
        """清理目标调用的长参数，保留工具名、键名与路径等短值。

        Args:
            message: 包含被清理工具调用的助手消息。
            tool_call_id: 正在清理结果对应的工具调用标识。

        Returns:
            参数已压缩为摘要、并带上清理标记的助手消息。
        """
        cleared = super()._build_cleared_tool_input_message(message, tool_call_id)
        # 从原始消息取回参数：父类已经把它们替换成空对象。
        calls = [
            {**call, "args": preview_args(call["name"], call["args"])}
            if call.get("id") == tool_call_id
            else call
            for call in message.tool_calls
        ]
        return cleared.model_copy(update={"tool_calls": calls})
