"""工作区文件工具：安全创建、按字节位置追加与成功片段归档。"""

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
from langchain.agents.middleware.context_editing import TokenCounter
from langchain_core.messages import AIMessage, AnyMessage, ToolMessage
from langchain_core.tools import BaseTool, InjectedToolArg, StructuredTool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.chat.workspace import FileWriteResult, WorkspaceBackend

ARCHIVED_WRITE_CONTENT = "[历史写入正文已归档，请读取目标文件查看具体内容；此说明不是待写入正文]"

WORKSPACE_EXECUTE_DESCRIPTION = (
    "在 execution_paths 指定的真实会话工作目录中执行 Bash 命令（`.` / `$WORKSPACE`）。"
    "普通业务文件的创建、读写、移动和删除均在该工作区内进行；允许系统和运行依赖的必要读取，禁止高危命令和越界写入。"
    "文件参数请直接写相对路径（如 `app.py`、`sub/data.csv`）或 `$WORKSPACE/...`，"
    "技能脚本与随包资源请使用 `$SKILLS_DIR/...`，技能目录只读。"
    "文件工具与 Bash 共用真实路径，不使用 /skills、/memory 等虚拟别名，不猜测 /workspace 前缀。"
    "attachments/ 原件和技能均只读，修改前须普通复制到工作区，禁止移动原件或使用硬链接。"
    "最终文件写入 output/；每次命令是独立 Shell，环境设置须在实际命令中生效。"
    "主要用于命令执行、文件检查及程序运行，文件正文使用 write_file 和 append_file 分段编写。"
    "CommonJS 脚本使用 .cjs；运行时、包及安装工具的实际路径通过 Shell 动态查询。"
    "按任务需要先查找已有环境，不能仅因命令不在 PATH 中就断定未安装；"
    "确实缺失时自行下载、安装、配置并验证，再继续任务，无需用户预先配置。"
    "优先复用已有环境或安装到工作区，必要时允许非特权的用户级或现有包管理器安装，作为工作区写入约定的例外；"
    "不要修改后端服务的依赖环境；缺少任务依赖时在工作区创建独立环境并显式使用其解释器，不预设软件清单、安装命令或路径。"
    "仅在确认必须使用 sudo、root、管理员权限或输入密码时，才要求用户介入配置；不得尝试提权或交互等待密码。"
    "普通失败不等于权限不足；网络、下载或安装失败须根据实际原因排查可行方式，不盲目重试，无法继续则报告真实阻塞原因。"
    "安装沿用现有超时及取消规则，不启动脱离监管的后台安装；保留已有产物，未执行成功的检查不得标为完成。"
    "长耗时任务直接使用 execute 等待最终结果，可通过 timeout 指定合理时限；等待不会产生模型轮询。"
    "关闭页面不会取消任务；不要用 nohup、脱离监管的后台进程或重复提交来规避等待。"
    "输出摘要附有完整日志路径；失败后先检查日志和已生成文件，再决定下一步，避免重复副作用。"
    "Bash 已启用 pipefail，管道前端失败不会被 tail 掩盖；关键安装和验证用 && 连接。命令使用服务账户权限，不提供操作系统隔离。"
)

WRITE_FILE_DESCRIPTION = (
    "只创建新文件，已存在的文件绝不覆盖。参数为 file_path 和当前片段 content。"
    "建议按逻辑分段，每段约1000～2000字符；完整片段不会因略超建议值被拒绝。"
    "后续使用 append_file，offset 直接使用本次回执中的 size_bytes，不自行计算。"
    "已有文件用 edit_file 精确修改。同一响应不能多次修改同一文件；不同文件可独立操作。"
)
APPEND_FILE_DESCRIPTION = (
    "向已有文件末尾原样追加当前片段，不自动添加换行。"
    "offset 必须使用上次成功回执的 size_bytes（UTF-8字节数，不是字符数）。"
    "收到成功回执后再生成同一文件下一段；位置冲突时先读尾部确认进度，不能只改 offset 重放。"
    "建议每段约1000～2000字符；缺失文件请先使用 write_file。"
)


class WriteFileSchema(BaseModel):
    """创建文件所需的路径与原样正文，不接受旧模式参数。"""

    model_config = ConfigDict(extra="forbid")
    # 框架在校验前注入 runtime；声明为注入字段，既接受运行上下文也不向模型暴露。
    runtime: Annotated[Any, InjectedToolArg] = Field(default=None, exclude=True)
    file_path: str = Field(description="execution_paths 中授权目录下的真实绝对路径；最终产物放 output，附件与技能只读。")
    content: str = Field(description="当前实际正文，建议每段约1000～2000字符；换行与缩进原样保存。")


class AppendFileSchema(WriteFileSchema):
    """顺序追加必须携带最近回执的文件字节位置。"""

    offset: int = Field(ge=0, strict=True, description="上次成功回执中的 size_bytes，单位为 UTF-8 字节；不要按字符数猜测。")


def write_validation_error(error: ValidationError) -> str:
    """仅报告缺失或非法字段，不回显失败正文。"""
    details = "; ".join(
        f"{'.'.join(map(str, item['loc']))}: {item['msg']}"
        for item in error.errors(include_input=False, include_url=False)
    )
    return f"Write failed: {details}. No file was written. Provide the required fields and actual current section; do not replay successful sections."


class ClearSuccessfulWritesEdit:
    """交给官方上下文裁剪器处理旧写入正文，保留最近两段、路径和执行回执。"""

    def apply(self, messages: list[AnyMessage], *, count_tokens: TokenCounter) -> None:
        """仅替换成功旧片段的输入正文，不删除消息或修改原始持久化记录。"""
        completed = [
            message.tool_call_id
            for message in messages
            if isinstance(message, ToolMessage)
            and message.name in {"write_file", "append_file"}
            and message.status == "success"
        ]
        old = set(completed[:-2])
        for index, message in enumerate(messages):
            if not isinstance(message, AIMessage):
                continue
            calls = []
            for call in message.tool_calls:
                args = call["args"]
                if call["name"] in {"write_file", "append_file"} and call["id"] in old and "content" in args:
                    args = {**args, "content": ARCHIVED_WRITE_CONTENT}
                calls.append({**call, "args": args})
            if calls != message.tool_calls:
                messages[index] = message.model_copy(
                    update={
                        "tool_calls": calls,
                        "additional_kwargs": {
                            key: value for key, value in message.additional_kwargs.items()
                            if key != "tool_calls"
                        },
                    }
                )


class WorkspaceFilesystemMiddleware(FilesystemMiddleware):
    """复用官方文件工具，提供独立创建、追加与工作区执行说明。"""

    backend: WorkspaceBackend

    def __init__(self, *, backend: WorkspaceBackend, max_execute_timeout: int = 14400) -> None:
        """复用官方工具集，增加独立的追加入口与工作区执行说明。"""
        super().__init__(
            backend=backend,
            custom_tool_descriptions={"execute": WORKSPACE_EXECUTE_DESCRIPTION},
            max_execute_timeout=max_execute_timeout,
        )
        self.tools = [*self.tools, self._create_append_file_tool()]
        edit = next(tool for tool in self.tools if tool.name == "edit_file")
        edit.description += " 仅精确修改已有文件，不能用于猜测或重放历史归档正文。"

    async def _write_file(
        self, file_path: str, content: str, runtime: ToolRuntime[None, FilesystemState],
        *, offset: int | None = None,
    ) -> ToolMessage:
        """统一校验写入权限并将后端回执转换为带字节长度的工具结果。

        Args:
            file_path: 授权目录中的真实路径。
            content: 本次实际正文。
            runtime: 框架注入的工具运行信息。
            offset: 追加位置；省略表示创建新文件。

        Returns:
            与调用配对的成功回执或明确错误。
        """
        name = "write_file" if offset is None else "append_file"
        try:
            path = validate_path(file_path)
        except ValueError as exc:
            result = WriteResult(error=str(exc))
        else:
            error = _permission_error(self._permissions, "write", self.backend, path)
            if error is not None:
                result = WriteResult(error=error)
            elif content == ARCHIVED_WRITE_CONTENT:
                result = WriteResult(error="历史归档说明不是实际正文，未写入；请读取目标文件确认进度。")
            elif offset is None:
                result = await self.backend.awrite(path, content)
            else:
                result = await self.backend.aappend(path, content, offset)
        artifact = None
        feedback = result.error
        if not feedback:
            # 组合后端沿用框架返回类型，实际写入均由本项目后端返回字节回执。
            assert isinstance(result, FileWriteResult)
            artifact = {
                "path": result.path or file_path,
                "written_bytes": result.written_bytes,
                "size_bytes": result.size_bytes,
            }
            feedback = "Write successful\n" + "\n".join(f"{key}: {value}" for key, value in artifact.items())
        return ToolMessage(
            content=feedback, artifact=artifact, name=name,
            tool_call_id=runtime.tool_call_id, status="error" if result.error else "success",
        )

    def _create_write_file_tool(self) -> BaseTool:
        """通过官方工具构建入口注册只创建、不覆盖的 write_file。"""
        async def write_file(
            file_path: str, content: str, runtime: ToolRuntime[None, FilesystemState],
        ) -> ToolMessage:
            """原子创建文件并返回下一段所需的字节位置。"""
            return await self._write_file(file_path, content, runtime)

        return StructuredTool.from_function(
            name="write_file", description=WRITE_FILE_DESCRIPTION, coroutine=write_file,
            infer_schema=False, args_schema=WriteFileSchema,
            handle_validation_error=write_validation_error,
        )

    def _create_append_file_tool(self) -> BaseTool:
        """注册带位置校验的追加工具，不复用旧模式参数。"""
        async def append_file(
            file_path: str, content: str, offset: int, runtime: ToolRuntime[None, FilesystemState],
        ) -> ToolMessage:
            """按上次回执的位置原子追加，并返回新位置。"""
            return await self._write_file(file_path, content, runtime, offset=offset)

        return StructuredTool.from_function(
            name="append_file", description=APPEND_FILE_DESCRIPTION, coroutine=append_file,
            infer_schema=False, args_schema=AppendFileSchema,
            handle_validation_error=write_validation_error,
        )
