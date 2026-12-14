"""工作区文件中间件：按角色装配 DeepAgents 原生工具。"""

import re
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from deepagents.backends import CompositeBackend
from deepagents.backends.utils import EMPTY_CONTENT_WARNING
from deepagents.middleware.filesystem import FilesystemMiddleware, NO_LINES_REQUESTED_WARNING, supports_execution
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import ToolMessage
from langgraph.types import Command

from app.agent.harness.context.images import (
    image_block,
    mark_current_attachment_accessed,
    resolve_attachment_cached,
)
from app.agent.harness.context.messages import extract_message_text
from app.agent.harness.context.tokens import replace_message
from app.agent.runtime.backend import WORKSPACE_PERMISSIONS, resolve_target
from app.agent.runtime.contracts import AttachmentResolver

_ATTACHMENT_PATH_RE = re.compile(r"""attachments/[^\s"'`<>|;)]+""")
_NO_LINES_PREFIX = NO_LINES_REQUESTED_WARNING.split("{", 1)[0]


def _reference_read_images(result: ToolMessage | Command) -> ToolMessage | Command:
    """将原生读图结果转为原件引用，图状态、事件和摘要归档均不保留 Base64。"""
    if not isinstance(result, ToolMessage) or result.name != "read_file" or isinstance(result.content, str):
        return result
    content = []
    for block in result.content:
        if isinstance(block, dict) and block.get("type") == "image":
            stored = result.additional_kwargs["read_file_path"].lstrip("/")
            ref = {"stored": stored, "filename": Path(stored).name,
                   "kind": "image", "mime": block["mime_type"]}
            block = image_block(ref)
        content.append(block)
    return replace_message(result, content=content) if content != result.content else result


class WorkspaceFilesystemMiddleware(FilesystemMiddleware):
    """统一文件权限及角色工具范围，文件操作由框架实现。"""

    def __init__(
        self,
        *,
        backend: CompositeBackend,
        role: Literal["tutor", "worker", "explorer"],
        max_execute_timeout: int,
        tool_token_limit_before_evict: int | None,
        resolve_attachment: AttachmentResolver | None = None,
    ) -> None:
        """装配原生文件工具、归档功能和角色权限。"""
        self.role = role
        self.resolve_attachment = resolve_attachment
        tools = ["ls", "read_file", "glob", "grep"]
        if role != "explorer":
            tools.extend(["write_file", "edit_file", "delete"])
            if supports_execution(backend):
                tools.append("execute")
        super().__init__(
            backend=backend,
            permissions=WORKSPACE_PERMISSIONS,
            tools=tools,
            max_execute_timeout=max_execute_timeout,
            tool_token_limit_before_evict=tool_token_limit_before_evict,
        )

    def _output_error(self, request: ToolCallRequest) -> ToolMessage | None:
        """仅允许写入或编辑 output 顶层产物，嵌套文件仍可删除。"""
        call = request.tool_call
        path = call["args"].get("file_path")
        if call["name"] not in {"write_file", "edit_file"} or not isinstance(path, str):
            return None
        try:
            target = resolve_target(path, self.backend)
        except (OSError, ValueError, RuntimeError):
            # 原生文件工具负责报告非法路径。
            return None
        output = resolve_target("/output", self.backend)
        if target.is_relative_to(output) and target.parent != output:
            return ToolMessage(
                content="写入被拒绝：/output/ 仅用于顶层最终交付文件，请将工程和素材写入 /.temp/。",
                tool_call_id=call["id"], name=call["name"], status="error",
            )
        return None

    def wrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], ToolMessage | Command],
    ) -> ToolMessage | Command:
        """在官方工具归档前将图片改为原件路径，保留其它文件处理。"""
        if (error := self._output_error(request)) is not None:
            return error

        def read_with_references(call: ToolCallRequest) -> ToolMessage | Command:
            """转换真实工具输出中的图片，不重复存储原件。"""
            return _reference_read_images(handler(call))

        return super().wrap_tool_call(request, read_with_references)

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """在官方异步工具归档前将图片改为原件路径，并记录本轮文档读取状态。"""
        if (error := self._output_error(request)) is not None:
            return error

        async def read_with_references(call: ToolCallRequest) -> ToolMessage | Command:
            """异步转换真实工具输出中的图片。"""
            return _reference_read_images(await handler(call))

        result = await super().awrap_tool_call(request, read_with_references)
        if (
            self.resolve_attachment is not None
            and isinstance(result, ToolMessage)
            and result.status != "error"
        ):
            call = request.tool_call
            text_out = extract_message_text(result.content).strip()
            if call["name"] == "read_file":
                # 图片由 encode_model_messages 在实际编码发送时登记；文本文件需实际读出非空正文才登记。
                has_image = isinstance(result.content, list) and any(
                    isinstance(block, dict) and block.get("type") == "image"
                    for block in result.content
                )
                target_path = (
                    result.additional_kwargs.get("read_file_path")
                    or call["args"].get("file_path")
                )
                stripped_lines = [
                    line.split("\t", 1)[-1].strip()
                    for line in text_out.splitlines()
                    if line.strip() and not line.startswith("@@ ")
                ]
                has_readable_text = (
                    bool(stripped_lines)
                    and stripped_lines != [EMPTY_CONTENT_WARNING]
                    and not stripped_lines[0].startswith(_NO_LINES_PREFIX)
                )
                if not has_image and has_readable_text and isinstance(target_path, str):
                    if (matched := await resolve_attachment_cached(target_path, self.resolve_attachment)) is not None:
                        mark_current_attachment_accessed(self.role, matched)
            elif call["name"] == "grep":
                target_path = call["args"].get("path")
                if text_out and not text_out.startswith("No matches found") and isinstance(target_path, str):
                    if (matched := await resolve_attachment_cached(target_path, self.resolve_attachment)) is not None:
                        mark_current_attachment_accessed(self.role, matched)
            elif call["name"] == "execute":
                exit_code = result.artifact.get("exit_code") if isinstance(result.artifact, dict) else None
                command = call["args"].get("command")
                # 例如通过脚本解析/渲染扫描件 PDF 原件并成功退出后，允许基于新证据归档该附件结论。
                if exit_code == 0 and isinstance(command, str):
                    candidates = (
                        raw.rstrip(".,:;!?")
                        for raw in _ATTACHMENT_PATH_RE.findall(command)
                    )
                    for rel_path in dict.fromkeys(candidates):
                        if (matched := await resolve_attachment_cached(rel_path, self.resolve_attachment)) is not None:
                            mark_current_attachment_accessed(self.role, matched)
        return result
