"""原生工作区与进度工具集：复用 sandbox.py 安全边界，提供简洁统一的中文工具契约。"""

from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Literal

from deepagents.backends.utils import validate_path
from langchain_core.tools import ToolException, tool
from pydantic import BaseModel, Field

from app.agent.execution.contracts import require_run_context
from app.agent.sandbox import resolve_workspace_path
from app.core.config import settings

_DEFAULT_READ_LIMIT = 500
_SKILL_READ_LIMIT = 1000
_MAX_READ_LIMIT = 2000
_MAX_READ_CHARS = 40_000
_MAX_LIST_ENTRIES = 200
_MAX_GREP_MATCHES = 200
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"})
_BINARY_EXTS = frozenset({
    ".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".doc", ".ppt",
    ".zip", ".tar", ".gz", ".mp4", ".mp3", ".wav", ".ogg",
})


class TodoItem(BaseModel):
    """单条任务进度项。"""

    content: str = Field(description="可核对的结果描述")
    status: Literal["pending", "in_progress", "completed"] = Field(description="任务状态")


def _require_backend() -> Any:
    """获取当前运行绑定的沙箱工作区后端。"""
    backend = require_run_context().backend
    if backend is None:
        raise ToolException("当前运行未绑定工作区后端")
    return backend


def _normalize_path(path: str) -> str:
    """校验并规范化虚拟路径，拦截 ~ 与路径穿越。"""
    cleaned = path.strip()
    if not cleaned or cleaned in {".", "./"}:
        return "/"
    if cleaned.startswith("./"):
        cleaned = cleaned[2:]
    try:
        return validate_path(cleaned)
    except ValueError as exc:
        raise ToolException(str(exc)) from exc


@tool("ls")
async def ls(path: str = ".") -> str:
    """列出目录中的文件和子目录（使用工作区相对路径如 `.`、`output`、`.temp`，或只读挂载 `/skills`）。"""
    backend = _require_backend()
    result = await backend.als(_normalize_path(path))
    if result.error:
        raise ToolException(result.error)
    entries = result.entries or []
    if not entries:
        return "（目录为空）"
    lines: list[str] = []
    for entry in entries[:_MAX_LIST_ENTRIES]:
        name = str(entry.get("path") or "").lstrip("/")
        if entry.get("is_dir"):
            lines.append(f"{name.rstrip('/')}/")
        else:
            size = entry.get("size")
            lines.append(f"{name} ({size} B)" if isinstance(size, int) else name)
    if len(entries) > _MAX_LIST_ENTRIES:
        lines.append(f"... 仅显示前 {_MAX_LIST_ENTRIES} 项（共 {len(entries)} 项）")
    return "\n".join(lines)


@tool("read_file")
async def read_file(
    file_path: str,
    offset: int = 0,
    limit: int | None = None,
) -> str:
    """读取文本文件（工作区相对路径或 `/skills/...`、`/memory/AGENTS.md`）。

    默认读取 500 行（`/skills/**` 默认 1000 行），一般单次即可读完；超大文件可用 `offset`/`limit` 续读。
    """
    backend = _require_backend()
    target = _normalize_path(file_path)
    run_ctx = require_run_context()
    try:
        resolve_workspace_path(
            target,
            workspace_dir=run_ctx.principal.workspace_dir,
            skills_dir=run_ctx.cfg.skills_dir,
            memory_dir=run_ctx.principal.memory_dir,
        )
    except Exception as exc:
        raise ToolException(f"Error reading file '{file_path}': {exc}") from exc

    suffix = Path(target).suffix.lower()
    if suffix in _IMAGE_EXTS:
        return f"'{file_path}' 是图片文件，请调用 review(url='{file_path}', prompt=...) 查看图片内容。"
    if suffix in _BINARY_EXTS:
        return f"'{file_path}' 是二进制文档或媒体文件，请使用 read_document 或脚本工具解析。"

    is_skill = target.startswith("/skills/")
    default_limit = _SKILL_READ_LIMIT if is_skill else _DEFAULT_READ_LIMIT
    effective_limit = max(1, min(_MAX_READ_LIMIT, limit if limit is not None else default_limit))
    effective_offset = max(0, offset)

    result = await backend.aread(target, offset=effective_offset, limit=effective_limit)
    if result.error:
        raise ToolException(result.error)
    file_data = result.file_data
    if not file_data:
        return "（文件为空）"
    if file_data.get("encoding") == "base64":
        return f"'{file_path}' 是二进制文件，无法按文本读取；图片请用 review，文档请用脚本工具处理。"

    content = str(file_data.get("content") or "")
    total = result.total_lines or 0
    start = result.start_line or (effective_offset + 1)
    end = result.end_line or total
    header = f"@@ lines {start}-{end}/{total}"
    if result.next_offset is not None:
        header += f" | next_offset={result.next_offset}"
    header += " @@"

    if len(content) > _MAX_READ_CHARS:
        content = content[:_MAX_READ_CHARS] + "\n... [单次读取已按 40000 字符上限截断，请缩小 limit 分段读取]"
    return f"{header}\n{content}" if content else f"{header}\n（无更多内容）"


@tool("write_file")
async def write_file(file_path: str, content: str) -> str:
    """新建或完整覆写工作区文本文件（无需先读取；大段修改或新建脚本/网页优先直接完整写入）。"""
    backend = _require_backend()
    result = await backend.awrite(_normalize_path(file_path), content)
    if result.error:
        raise ToolException(result.error)
    return f"已写入 {file_path}（{len(content)} 字符）"


@tool("edit_file")
async def edit_file(
    file_path: str,
    old_string: str,
    new_string: str,
    replace_all: bool = False,
) -> str:
    """精确替换已有文件中的局部文本片段（仅适合 1-2 处小改；多处修改优先直接 write_file 覆写）。"""
    backend = _require_backend()
    result = await backend.aedit(
        _normalize_path(file_path),
        old_string,
        new_string,
        replace_all=replace_all,
    )
    if result.error:
        raise ToolException(result.error)
    count = result.occurrences or 1
    return f"已更新 {file_path}（替换 {count} 处）"


@tool("delete")
async def delete(file_path: str) -> str:
    """永久删除工作区内的指定文件或目录（只读目录与工作区根目录受保护）。"""
    backend = _require_backend()
    result = await backend.adelete(_normalize_path(file_path))
    if result.error:
        raise ToolException(result.error)
    return f"已删除 {file_path}"


@tool("glob")
async def glob(pattern: str, path: str = ".") -> str:
    """按通配符查找文件（如 `**/*.py`、`output/*.pptx`）。"""
    backend = _require_backend()
    result = await backend.aglob(pattern, path=_normalize_path(path))
    if result.error:
        raise ToolException(result.error)
    matches = result.matches or []
    if not matches:
        return "未找到匹配文件"
    lines = [str(item.get("path") or "").lstrip("/") for item in matches[:_MAX_LIST_ENTRIES]]
    if len(matches) > _MAX_LIST_ENTRIES or result.truncated:
        lines.append(f"... 结果已截断（当前显示 {len(lines)} 条）")
    return "\n".join(lines)


@tool("grep")
async def grep(
    pattern: str,
    path: str = ".",
    glob: str | None = None,
    output_mode: Literal["files_with_matches", "content", "count"] = "files_with_matches",
) -> str:
    """在文件中按字面文本检索（非正则）；默认返回匹配文件列表，可选 `content` 或 `count`。"""
    backend = _require_backend()
    result = await backend.agrep(
        pattern,
        path=_normalize_path(path),
        glob=glob,
        max_count=_MAX_GREP_MATCHES,
    )
    if result.error:
        raise ToolException(result.error)
    matches = result.matches or []
    if not matches:
        return "未找到匹配内容"

    if output_mode == "files_with_matches":
        files = list(dict.fromkeys(str(m["path"]).lstrip("/") for m in matches))
        text = "\n".join(files)
    elif output_mode == "count":
        counts = Counter(str(m["path"]).lstrip("/") for m in matches)
        text = "\n".join(f"{file_name}: {cnt}" for file_name, cnt in counts.items())
    else:
        lines = [f"{str(m['path']).lstrip('/')}:{m['line']}: {m['text']}" for m in matches]
        text = "\n".join(lines)

    if result.truncated:
        text += f"\n... 命中超过 {_MAX_GREP_MATCHES} 条，已截断"
    return text


@tool("execute", response_format="content_and_artifact")
async def execute(
    command: str,
    timeout: int | None = None,
) -> tuple[str, dict[str, Any]]:
    """在当前工作区（`$WORKSPACE`）执行前台 Shell 命令，支持用 `&&` 串联生成与校验步骤。

    工作区文件请使用相对路径（`output/...`、`.temp/...`）；技能脚本请使用 `"$SKILLS_DIR/<skill>/..."`。
    """
    backend = _require_backend()
    max_timeout = settings.agent.execution.shell_timeout
    effective_timeout = max_timeout if timeout is None else max(1, min(timeout, max_timeout))
    response = await backend.aexecute(command, timeout=effective_timeout)
    return response.output, {"exit_code": response.exit_code}


@tool("write_todos")
async def write_todos(todos: list[TodoItem]) -> str:
    """仅用于跨阶段复杂任务（4+ 独立步骤或长周期研究）的进度清单；普通问答与单文件产物无需调用。"""
    completed = sum(1 for item in todos if item.status == "completed")
    return f"已更新任务清单（共 {len(todos)} 项，已完成 {completed} 项）"


WORKSPACE_TOOLS = (
    ls,
    read_file,
    write_file,
    edit_file,
    delete,
    glob,
    grep,
    execute,
    write_todos,
)
