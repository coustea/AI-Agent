"""工作区文件中间件：按角色装配 DeepAgents 原生工具。"""

import re
import stat
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Literal

from deepagents.backends import CompositeBackend
from deepagents.backends.utils import EMPTY_CONTENT_WARNING, validate_path
from deepagents.middleware.filesystem import FilesystemMiddleware, NO_LINES_REQUESTED_WARNING, supports_execution
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import AIMessage, ToolMessage
from langgraph.types import Command

from app.agent.harness.context.images import (
    mark_current_attachment_accessed,
    resolve_attachment_cached,
)
from app.agent.harness.context.messages import extract_message_text
from app.agent.runtime.backend import WORKSPACE_PERMISSIONS, resolve_target
from app.agent.runtime.contracts import AttachmentResolver
from app.core.async_utils import await_uninterruptible
from app.storage.workspace import (
    UnsafePathError,
    ensure_single_link,
    ensure_within,
    path_lock,
)

# 单条工具输出落盘阈值（按约 4 字符 = 1 Token 折算，超出自动转存到 /large_tool_results/）。
TOOL_RESULT_EVICT_TOKENS = 4096

# 匹配命令或参数中显式出现的附件路径，用于 execute 成功后确认读取了哪个附件。
_ATTACHMENT_PATH_RE = re.compile(r"""attachments/[^\s"'`<>|;)]+""")
# NO_LINES_REQUESTED_WARNING 带格式化占位符，截取前缀用于判断 read_file 是否未实际读行。
_NO_LINES_PREFIX = NO_LINES_REQUESTED_WARNING.split("{", 1)[0]


def _extract_read_attachment_paths(call: dict[str, object], result: ToolMessage) -> list[str]:
    """从成功返回的 read_file / grep / execute 回执中提取实际被读取的候选附件路径。"""
    text_out = extract_message_text(result.content).strip()
    args = call.get("args") if isinstance(call.get("args"), dict) else {}
    name = call.get("name")
    if name == "read_file":
        # 图片与文本均以实际读取到的内容作为附件已读依据。
        has_image = isinstance(result.content, list) and any(
            isinstance(block, dict) and block.get("type") == "image"
            for block in result.content
        )
        target_path = result.additional_kwargs.get("read_file_path") or args.get("file_path")
        # 行号前缀（如 "1\t..."）与 "@@" 头不参与内容判断，剥离后再看是否真有正文。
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
        return [target_path] if (has_image or has_readable_text) and isinstance(target_path, str) else []
    if name == "grep":
        # 只有真正命中内容（非 "No matches found"）才视为读取了该路径下的附件。
        target_path = args.get("path")
        if text_out and not text_out.startswith("No matches found") and isinstance(target_path, str):
            return [target_path]
        return []
    if name == "execute":
        exit_code = result.artifact.get("exit_code") if isinstance(result.artifact, dict) else None
        command = args.get("command")
        # 例如通过脚本解析/渲染扫描件 PDF 原件并成功退出后，允许基于新证据归档该附件结论。
        if exit_code == 0 and isinstance(command, str):
            return list(dict.fromkeys(raw.rstrip(".,:;!?") for raw in _ATTACHMENT_PATH_RE.findall(command)))
    return []


class WorkspaceFilesystemMiddleware(FilesystemMiddleware):
    """统一文件权限及角色工具范围，文件操作由框架实现。"""

    def __init__(
        self,
        *,
        backend: CompositeBackend,
        role: Literal["tutor", "worker", "explorer"],
        max_execute_timeout: int,
        allowed_roots: tuple[Path, ...] = (),
        tool_token_limit_before_evict: int | None = TOOL_RESULT_EVICT_TOKENS,
        resolve_attachment: AttachmentResolver | None = None,
    ) -> None:
        """装配统一文件工具与 Shell 能力，三角色共享同一权限模型。"""
        self.role = role
        self.resolve_attachment = resolve_attachment
        # 所有角色统一拥有完整读写、删除与 Shell 能力，差异仅体现在角色职责与业务工具。
        tools = ["ls", "read_file", "glob", "grep", "write_file", "edit_file", "delete"]
        if supports_execution(backend):
            tools.append("execute")
        super().__init__(
            backend=backend,
            permissions=WORKSPACE_PERMISSIONS,
            tools=tools,
            max_execute_timeout=max_execute_timeout,
            tool_token_limit_before_evict=tool_token_limit_before_evict,
            offload_binary_content=True,
        )
        # 所有文件工具共享统一的真实路径归属校验，覆盖符号链接逃逸与不可信硬链接。
        if allowed_roots:
            self.allowed_roots = tuple(root.resolve() for root in allowed_roots)
        else:
            mounted = [getattr(backend.default, "cwd", None), *(
                getattr(route, "cwd", None) for route in backend.routes.values()
            )]
            self.allowed_roots = tuple(root.resolve() for root in mounted if isinstance(root, Path))

    def _path_error(self, request: ToolCallRequest) -> ToolMessage | None:
        """校验文件工具目标的真实路径归属，阻止越界访问、符号链接逃逸与不可信硬链接。"""
        call = request.tool_call
        args = call["args"]
        raw = args.get("file_path") if "file_path" in args else args.get("path")
        if call["name"] not in {"ls", "read_file", "glob", "grep", "write_file", "edit_file", "delete"}:
            return None
        if raw is None:
            return None
        if not isinstance(raw, str):
            return None
        try:
            target = resolve_target(raw, self.backend)
            deleting = call["name"] == "delete"
            # 删除符号链接只校验链接所在目录归属，其余操作跟随链接校验真实目标。
            checked = ensure_within(target, self.allowed_roots, follow=not deleting)
            if not deleting:
                ensure_single_link(checked)
        except UnsafePathError as exc:
            return ToolMessage(
                content=f"操作被拒绝：{exc}",
                tool_call_id=call["id"], name=call["name"], status="error",
            )
        except (OSError, ValueError, RuntimeError):
            # 原生文件工具负责报告非法路径。
            return None
        return None

    def _delete_symlink(self, request: ToolCallRequest) -> ToolMessage | None:
        """删除符号链接只移除链接本身，即使其目标在工作区外也不跟随访问目标。"""
        call = request.tool_call
        path = call["args"].get("file_path")
        if call["name"] != "delete" or not isinstance(path, str):
            return None
        try:
            routed, key = self.backend._get_backend_and_key(validate_path(path))
            cwd = getattr(routed, "cwd", None)
            if not isinstance(cwd, Path) or not isinstance(key, str):
                return None
            candidate = cwd / key.lstrip("/")
            if not candidate.is_symlink():
                return None
            ensure_within(candidate, self.allowed_roots, follow=False)
            candidate.unlink()
        except (OSError, ValueError, RuntimeError, UnsafePathError) as exc:
            if isinstance(exc, UnsafePathError):
                return ToolMessage(
                    content=f"操作被拒绝：{exc}",
                    tool_call_id=call["id"], name=call["name"], status="error",
                )
            return None
        return ToolMessage(
            content=f"Deleted {path}", tool_call_id=call["id"], name=call["name"], status="success",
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
        # /output 只允许顶层交付文件，工程源码与素材必须写入 /.temp；delete 不在此限制内。
        if target.is_relative_to(output) and target.parent != output:
            return ToolMessage(
                content="写入被拒绝：/output/ 仅用于顶层最终交付文件，请将工程和素材写入 /.temp/。",
                tool_call_id=call["id"], name=call["name"], status="error",
            )
        return None

    async def awrap_tool_call(
        self, request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """校验路径归属与交付目录规则，并记录本轮文档/图片读取状态。"""
        if (deleted := self._delete_symlink(request)) is not None:
            return deleted
        if (error := self._path_error(request)) is not None:
            return error
        if (error := self._output_error(request)) is not None:
            return error

        result = await super().awrap_tool_call(request, handler)
        # 仅成功返回的文本/图片/命令结果才登记“本轮已读附件”，错误回执不登记。
        if (
            self.resolve_attachment is not None
            and isinstance(result, ToolMessage)
            and result.status != "error"
        ):
            for candidate in _extract_read_attachment_paths(request.tool_call, result):
                if (matched := await resolve_attachment_cached(candidate, self.resolve_attachment)) is not None:
                    mark_current_attachment_accessed(self.role, matched)
        return result


_FILE_MUTATIONS = {"write_file", "edit_file", "delete"}


class FileMutationMiddleware(AgentMiddleware):
    """拒绝同响应文件冲突，按物理文件路径串行提交修改。"""

    def __init__(self, *, backend: CompositeBackend) -> None:
        """基于共享路径锁串行提交同一物理文件的修改。"""
        self.backend = backend

    async def awrap_tool_call(
        self,
        request: ToolCallRequest,
        handler: Callable[[ToolCallRequest], Awaitable[ToolMessage | Command]],
    ) -> ToolMessage | Command:
        """拒绝同轮文件写入冲突，违规时返回配对的错误回执。"""
        call = request.tool_call
        path = call["args"].get("file_path")
        # 仅文件修改类工具参与冲突检测，其他工具直接透传。
        if call["name"] not in _FILE_MUTATIONS or not isinstance(path, str):
            return await handler(request)
        try:
            resolved = resolve_target(path, self.backend)
        except (OSError, ValueError, RuntimeError):
            # 路径非法时交给原生工具返回统一错误，避免这里重复实现校验文案。
            return await handler(request)

        # 找到本轮最近一条助手响应；并行工具调用都挂在这条消息的 tool_calls 上。
        latest = next(
            (msg for msg in reversed(request.state.get("messages", [])) if isinstance(msg, AIMessage)),
            None,
        )
        # 同一次模型响应内对同一文件发起多个修改时，执行顺序不可控，直接拒绝后一个。
        if latest and any(
            other["id"] != call["id"]
            and other["name"] in _FILE_MUTATIONS
            and isinstance(other["args"].get("file_path"), str)
            and self._same_target(other["args"]["file_path"], resolved)
            for other in latest.tool_calls
        ):
            return ToolMessage(
                content=(
                    "File modification failed: conflicting mutations to the same file in one response. "
                    "Read the file to confirm progress, then issue one modification per response."
                ),
                tool_call_id=call["id"],
                name=call["name"],
                status="error",
            )

        # 不同响应之间的并发修改通过共享路径锁串行化，并在取消时仍等待当前修改完成。
        async with path_lock(resolved):
            return await await_uninterruptible(handler(request))

    def _same_target(self, path: str, target: Path) -> bool:
        """比较原生后端解析结果，非法参数留给工具自身返回错误。"""
        try:
            return resolve_target(path, self.backend) == target
        except (OSError, ValueError, RuntimeError):
            return False
