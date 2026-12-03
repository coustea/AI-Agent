"""工作区文件工具：安全创建、显式覆盖、按字节追加、Shell 状态校正与结果驱逐。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Annotated, Any

from deepagents.backends.composite import CompositeBackend
from deepagents.backends.protocol import WriteResult
from deepagents.backends.utils import validate_path
from deepagents.middleware.filesystem import (
    TOOLS_EXCLUDED_FROM_EVICTION,
    FilesystemMiddleware,
    FilesystemState,
    _aoffload_tool_result,
    _permission_error,
    _tool_blob_store,
)
from langchain.agents.middleware.types import ModelRequest, ToolCallRequest
from langchain.tools import ToolRuntime
from langchain_core.messages import BaseMessage, ToolMessage, convert_to_messages
from langchain_core.tools import BaseTool, InjectedToolArg, StructuredTool
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.chat.workspace import FileWriteResult, WorkspaceBackend

_READONLY_TOOLS = ["ls", "read_file", "glob", "grep"]
_IDENTITY_ROUTE_MARKER = "## Shell paths vs. virtual paths"
_READ_PAGINATION_RE = re.compile(
    r"^@@ lines (\d+)-(\d+) of (\d+) \| next offset (\d+)",
    re.MULTILINE,
)

LS_DESCRIPTION = "列出工作区或授权目录下的直接子项，仅用于探索未知目录结构。"
READ_FILE_DESCRIPTION = (
    "读取工作区、附件或技能文件，返回原文及起止行/分页信息。"
    "小文件优先一次读完；超大文件使用 offset/limit 分段读取，避免对同一文件连续重复读取。"
)
EDIT_FILE_DESCRIPTION = (
    "在已有文件中做唯一字符串精确替换；替换前需先读取上下文，同一响应禁止多次修改同一文件。"
)
DELETE_DESCRIPTION = "删除会话工作区内的普通文件；禁止删除只读附件与技能原件。"
GLOB_DESCRIPTION = "按通配模式（如 **/*.py）匹配查找文件路径。"
GREP_DESCRIPTION = "按正则或文本模式检索文件内容，定位目标行号后再定向读取。"

WORKSPACE_EXECUTE_DESCRIPTION = (
    "在当前会话工作区执行非交互 Bash，一次等待最终结果；timeout 为本次命令秒数。"
    "每次是独立 Shell，保留服务 PATH 与真实 HOME；已启用 pipefail，返回真实退出码与完整日志路径。"
    "超时或取消会清理进程组，不用后台脱管代替等待。"
)

WRITE_FILE_DESCRIPTION = (
    "创建新文件；完整替换已有文件必须显式 overwrite=True，原子替换失败保留原件。"
    "已有文件局部改动用 edit_file。同一响应禁止多次修改同一文件；不同文件可独立操作。"
)

APPEND_FILE_DESCRIPTION = (
    "向已有文件末尾原样追加当前片段，不自动添加换行。"
    "offset 必须等于回执或文件系统返回的 size_bytes（UTF-8 字节数）。"
    "位置冲突时会返回当前 size_bytes 与尾部预览，确认进度后再继续，勿仅改 offset 原样重放。"
)

_COMPACT_DESCRIPTIONS: dict[str, str] = {
    "ls": LS_DESCRIPTION,
    "read_file": READ_FILE_DESCRIPTION,
    "edit_file": EDIT_FILE_DESCRIPTION,
    "delete": DELETE_DESCRIPTION,
    "glob": GLOB_DESCRIPTION,
    "grep": GREP_DESCRIPTION,
    "execute": WORKSPACE_EXECUTE_DESCRIPTION,
}


class WriteFileSchema(BaseModel):
    """创建文件所需的路径与原样正文。"""

    model_config = ConfigDict(extra="forbid")

    runtime: Annotated[Any, InjectedToolArg] = Field(
        default=None,
        exclude=True,
    )

    file_path: str = Field(
        description=(
            "相对当前会话工作区的路径，如 script.py 或 "
            "output/report.html；最终产物放 output，附件与技能只读。"
        ),
    )

    content: str = Field(
        description="当前实际正文；换行与缩进原样保存，无固定字符数限制。",
    )


class OverwriteFileSchema(WriteFileSchema):
    """仅 write_file 允许显式覆盖。"""

    overwrite: bool = Field(
        default=False,
        description="完整替换已有文件时设为 true；局部修改优先 edit_file。",
    )


class AppendFileSchema(WriteFileSchema):
    """追加文件时必须提供真实字节位置。"""

    offset: int = Field(
        ge=0,
        strict=True,
        description="成功回执或文件系统确认的 size_bytes，单位为 UTF-8 字节。",
    )


def write_validation_error(error: ValidationError) -> str:
    """仅报告缺失或非法字段，不回显失败正文。"""
    details = "; ".join(
        f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
        for item in error.errors(
            include_input=False,
            include_url=False,
        )
    )

    return (
        f"Write failed: {details}. No file was written. "
        "Provide the required fields and actual current section; "
        "do not replay successful sections."
    )


def _mark_execute_error_message(message: ToolMessage) -> ToolMessage:
    """将退出码非零的 Shell 执行回执标记为 error 状态。"""
    if (
        message.name == "execute"
        and isinstance(message.artifact, dict)
        and message.artifact.get("exit_code") not in (None, 0)
        and message.status != "error"
    ):
        return message.model_copy(update={"status": "error"})
    return message


def _normalize_command_messages(value: Any) -> Any:
    """校正 Command.update 内 messages 字段的 Shell 错误状态。"""
    single = isinstance(value, (BaseMessage, dict))
    messages = convert_to_messages([value] if single else value)
    cleaned = [
        _mark_execute_error_message(message) if isinstance(message, ToolMessage) else message
        for message in messages
    ]
    return cleaned[0] if single else cleaned


def _mark_execute_failure(tool_result: ToolMessage | Command) -> ToolMessage | Command:
    """统一校正工具返回结果中 execute 非零退出的状态字段。"""
    if isinstance(tool_result, ToolMessage):
        return _mark_execute_error_message(tool_result)
    if isinstance(tool_result.update, dict) and "messages" in tool_result.update:
        update = {
            **tool_result.update,
            "messages": _normalize_command_messages(tool_result.update["messages"]),
        }
        return replace(tool_result, update=update)
    if isinstance(tool_result.update, (list, tuple)):
        update = [
            (key, _normalize_command_messages(value)) if key == "messages" else (key, value)
            for key, value in tool_result.update
        ]
        return replace(tool_result, update=update)
    return tool_result


def _has_only_identity_routes(backend: Any) -> bool:
    """判断后端路由是否全部为宿主机真实路径的恒等映射。"""
    if not isinstance(backend, CompositeBackend) or not backend.routes:
        return False
    for route_prefix, route_backend in backend.routes.items():
        cwd = getattr(route_backend, "cwd", None)
        if cwd is None or not getattr(route_backend, "virtual_mode", False):
            return False
        if route_prefix.rstrip("/") != str(cwd).rstrip("/"):
            return False
    return True


def _append_read_pagination_footer(
    tool_result: ToolMessage | Command,
    file_path: str | None,
    backend: WorkspaceBackend,
) -> ToolMessage | Command:
    """在被分页或大小截断的 read_file 结果末尾追加总行数、总字节数与下一页 offset。"""
    if (
        not isinstance(tool_result, ToolMessage)
        or tool_result.status == "error"
        or not isinstance(tool_result.content, str)
    ):
        return tool_result
    match = _READ_PAGINATION_RE.search(tool_result.content)
    if match is None:
        return tool_result
    start, end, total, next_offset = match.groups()
    size_bytes: int | None = None
    if file_path:
        try:
            size_bytes = backend.file_size(validate_path(file_path))
        except ValueError:
            size_bytes = None
    size_part = f"，共 {size_bytes} 字节" if size_bytes is not None else ""
    footer = (
        f"\n[已截断：显示第 {start}-{end}/{total} 行{size_part}；"
        f"继续读取请传 offset={next_offset}]"
    )
    return tool_result.model_copy(update={"content": tool_result.content + footer})


class WorkspaceFilesystemMiddleware(FilesystemMiddleware):
    """统一工作区只读/读写文件能力、中文工具描述、Shell 错误校正与结果驱逐。"""

    backend: WorkspaceBackend

    def __init__(
        self,
        *,
        backend: WorkspaceBackend,
        max_execute_timeout: int = 3600,
        tool_token_limit_before_evict: int | None = 4096,
        readonly: bool = False,
    ) -> None:
        """构建工作区文件与 Shell 工具；Explorer 通过 readonly=True 复用只读子集。"""
        descriptions = (
            {name: _COMPACT_DESCRIPTIONS[name] for name in _READONLY_TOOLS}
            if readonly
            else dict(_COMPACT_DESCRIPTIONS)
        )
        super().__init__(
            backend=backend,
            custom_tool_descriptions=descriptions,
            tool_token_limit_before_evict=tool_token_limit_before_evict,
            max_execute_timeout=max_execute_timeout,
            tools=_READONLY_TOOLS if readonly else None,
        )

        if not readonly:
            self.tools = [
                *self.tools,
                self._create_append_file_tool(),
            ]

    def _filter_unsupported_tools_and_apply_prompt(
        self, request: ModelRequest[Any]
    ) -> ModelRequest[Any]:
        """过滤不可用工具并裁剪无意义的恒等路径映射提示，减少无效 Token。"""
        original_system = request.system_message
        updated = super()._filter_unsupported_tools_and_apply_prompt(request)
        if (
            self._custom_system_prompt is None
            and updated.system_message is not original_system
            and updated.system_message is not None
            and _has_only_identity_routes(self.backend)
            and _IDENTITY_ROUTE_MARKER in str(updated.system_message.content)
            and (original_system is None or _IDENTITY_ROUTE_MARKER not in str(original_system.content))
        ):
            return updated.override(system_message=original_system)
        return updated

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """执行工具调用，将并发写冲突统一交给内层 guard_tool_call，并校正 Shell 状态与大结果驱逐。"""
        with _tool_blob_store(
            self.backend if self._offload_binary_content else None,
            self._blobs_prefix,
        ):
            tool_result = await handler(request)
        if request.tool_call["name"] == "read_file":
            if self._offload_binary_content:
                tool_result = await _aoffload_tool_result(
                    tool_result, self.backend, self._blobs_prefix, {}
                )
            raw_path = request.tool_call["args"].get("file_path")
            tool_result = _append_read_pagination_footer(
                tool_result,
                raw_path if isinstance(raw_path, str) else None,
                self.backend,
            )

        tool_result = _mark_execute_failure(tool_result)

        if (
            self._tool_token_limit_before_evict is None
            or request.tool_call["name"] in TOOLS_EXCLUDED_FROM_EVICTION
        ):
            return tool_result

        if isinstance(tool_result, Command) and isinstance(tool_result.update, (list, tuple)):
            # 官方 _aintercept_large_tool_result 仅支持 dict update；tuple 列表需就地处理并保留重复键。
            evicted_update = []
            for key, value in tool_result.update:
                if key == "messages":
                    single = isinstance(value, (BaseMessage, dict))
                    msgs = convert_to_messages([value] if single else value)
                    processed = [
                        (await self._aprocess_large_message(m, self.backend))[0]
                        if isinstance(m, ToolMessage)
                        else m
                        for m in msgs
                    ]
                    evicted_update.append((key, processed[0] if single else processed))
                else:
                    evicted_update.append((key, value))
            return replace(tool_result, update=evicted_update)

        return await self._aintercept_large_tool_result(tool_result)

    async def _write_file(
        self,
        file_path: str,
        content: str,
        runtime: ToolRuntime[None, FilesystemState],
        *,
        offset: int | None = None,
        overwrite: bool = False,
    ) -> ToolMessage:
        """统一校验写入权限，并返回真实字节长度。"""
        name = "write_file" if offset is None else "append_file"

        try:
            path = validate_path(file_path)
        except ValueError as exc:
            result = WriteResult(error=str(exc))
        else:
            error = _permission_error(
                self._permissions,
                "write",
                self.backend,
                path,
            )

            if error is not None:
                result = WriteResult(error=error)

            elif offset is None:
                result = await self.backend.awrite(
                    path,
                    content,
                    overwrite,
                )

            else:
                result = await self.backend.aappend(
                    path,
                    content,
                    offset,
                )

        artifact = None
        feedback = result.error

        if not feedback:
            assert isinstance(result, FileWriteResult)

            artifact = {
                "path": result.path or file_path,
                "written_bytes": result.written_bytes,
                "size_bytes": result.size_bytes,
            }

            feedback = (
                "Write successful\n"
                + "\n".join(
                    f"{key}: {value}"
                    for key, value in artifact.items()
                )
            )

        return ToolMessage(
            content=feedback,
            artifact=artifact,
            name=name,
            tool_call_id=runtime.tool_call_id,
            status="error" if result.error else "success",
        )

    def _create_write_file_tool(self) -> BaseTool:
        """注册支持显式原子覆盖的 write_file。"""

        async def write_file(
            file_path: str,
            content: str,
            runtime: ToolRuntime[None, FilesystemState],
            overwrite: bool = False,
        ) -> ToolMessage:
            """创建文件或明确覆盖已有文件。"""
            return await self._write_file(
                file_path,
                content,
                runtime,
                overwrite=overwrite,
            )

        return StructuredTool.from_function(
            name="write_file",
            description=WRITE_FILE_DESCRIPTION,
            coroutine=write_file,
            infer_schema=False,
            args_schema=OverwriteFileSchema,
            handle_validation_error=write_validation_error,
        )

    def _create_append_file_tool(self) -> BaseTool:
        """注册带位置校验的追加工具。"""

        async def append_file(
            file_path: str,
            content: str,
            offset: int,
            runtime: ToolRuntime[None, FilesystemState],
        ) -> ToolMessage:
            """按真实字节位置追加文件。"""
            return await self._write_file(
                file_path,
                content,
                runtime,
                offset=offset,
            )

        return StructuredTool.from_function(
            name="append_file",
            description=APPEND_FILE_DESCRIPTION,
            coroutine=append_file,
            infer_schema=False,
            args_schema=AppendFileSchema,
            handle_validation_error=write_validation_error,
        )
