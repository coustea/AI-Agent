
"""工作区文件工具：安全创建、显式覆盖与按字节位置追加。"""

from __future__ import annotations

from typing import Annotated, Any

from deepagents.backends.protocol import WriteResult
from deepagents.backends.utils import validate_path
from deepagents.middleware.filesystem import (
    FilesystemMiddleware,
    FilesystemState,
    _permission_error,
)
from langchain.tools import ToolRuntime
from langchain_core.messages import ToolMessage
from langchain_core.tools import BaseTool, InjectedToolArg, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.chat.workspace import FileWriteResult, WorkspaceBackend

WORKSPACE_EXECUTE_DESCRIPTION = (
    "在当前会话工作区执行非交互 Bash，一次等待最终结果；timeout 为本次命令秒数。"
    "每次是独立 Shell，保留服务 PATH 与真实 HOME；遵循工作区与环境规范。"
    "已启用 pipefail；返回真实退出码、有界输出和完整日志路径。"
    "取消或超时会清理进程组，不使用后台脱管或重复提交代替等待。"
    "命令使用服务账户权限，不提供操作系统隔离。"
)

WRITE_FILE_DESCRIPTION = (
    "创建新文件；完整替换已有文件必须显式 overwrite=True，原子替换失败保留原件。"
    "后续使用 append_file，offset 使用回执或真实文件大小，不自行按字符估算。"
    "已有文件用 edit_file 精确修改。同一响应不能多次修改同一文件；不同文件可独立操作。"
)

APPEND_FILE_DESCRIPTION = (
    "向已有文件末尾原样追加当前片段，不自动添加换行。"
    "offset 使用回执或文件系统查询的 size_bytes（UTF-8字节数，不是字符数）。"
    "收到成功回执后再生成同一文件下一段；位置冲突时先读尾部确认进度，不能只改 offset 重放。"
    "缺失文件请先使用 write_file。"
)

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

class WorkspaceFilesystemMiddleware(FilesystemMiddleware):
    """复用官方文件工具，增加安全覆盖与追加能力。"""

    backend: WorkspaceBackend

    def __init__(
        self,
        *,
        backend: WorkspaceBackend,
        max_execute_timeout: int,
    ) -> None:
        """构建工作区文件工具。"""

        super().__init__(
            backend=backend,
            custom_tool_descriptions={
                "execute": WORKSPACE_EXECUTE_DESCRIPTION,
            },
            max_execute_timeout=max_execute_timeout,
        )

        self.tools = [
            *self.tools,
            self._create_append_file_tool(),
        ]

        read = next(
            tool for tool in self.tools
            if tool.name == "read_file"
        )

        read.description += (
            " 读取小文件时优先一次读完；只有更大的文件才用 offset/limit 分段，"
            "避免对同一文件连续发起多次读取。"
        )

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