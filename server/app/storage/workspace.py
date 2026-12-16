"""业务与 Agent 共用的路径解析、原子写入及产物文件访问。"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import stat
import tempfile
import weakref
from collections.abc import Awaitable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

MAX_OUTPUT_BYTES = 128 * 1024 * 1024
mimetypes.add_type("application/json", ".excalidraw")
_PATH_LOCKS: weakref.WeakValueDictionary[Path, asyncio.Lock] = weakref.WeakValueDictionary()


def path_lock(path: Path) -> asyncio.Lock:
    """按规范化物理路径返回进程内共享异步锁，空闲时自动回收。"""
    resolved = path.resolve()
    lock = _PATH_LOCKS.get(resolved)
    if lock is None:
        lock = asyncio.Lock()
        _PATH_LOCKS[resolved] = lock
    return lock


async def await_uninterruptible[T](awaitable: Awaitable[T]) -> T:
    """屏蔽嵌套取消直至清理或写入完成，若期间收到取消则在收尾后补抛。"""
    cancelled = False
    task = asyncio.ensure_future(awaitable)
    # 循环 shield 而不是一次性 await：期间每次取消都先记录，等收尾协程真正结束后再补抛，
    # 保证进程组回收、原子落盘与状态提交不会被外层取消打断。
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return task.result()


class UnsafePathError(ValueError):
    """请求的文件路径不合法。"""


@dataclass(frozen=True)
class OutputFileEntry:
    """可下载产物的文件信息。"""

    name: str
    path: str
    size: int
    modified_at: datetime


def safe_join(root: Path, *segments: str) -> Path:
    """解析业务文件路径，拒绝绝对路径、目录穿越及符号链接。"""
    base = root.resolve()
    relative = Path(*segments)
    if relative.is_absolute():
        raise UnsafePathError("非法文件路径")

    path = base / relative
    try:
        resolved = path.resolve()
    except (ValueError, RuntimeError, OSError) as exc:
        raise UnsafePathError("非法文件路径") from exc

    if resolved != path:
        raise UnsafePathError("禁止符号链接或目录穿越")

    return resolved


def guess_mime(filename: str) -> str:
    """根据产物扩展名返回下载 MIME 类型。"""
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def _is_valid_output(info: os.stat_result) -> bool:
    """判断产物是否为非空、非硬链接且未超限的文件。"""
    return info.st_nlink == 1 and 0 < info.st_size <= MAX_OUTPUT_BYTES


def list_output_files(
    workspace_root: Path,
    user_id: str,
    conversation_id: str,
) -> list[OutputFileEntry]:
    """列出 output 顶层可下载的普通文件。"""
    try:
        output = safe_join(workspace_root, user_id, conversation_id, "output")
    except UnsafePathError:
        return []

    if not output.is_dir():
        return []

    entries: list[OutputFileEntry] = []
    for path in output.iterdir():
        if path.name.startswith("."):
            continue
        try:
            info = path.lstat()
        except FileNotFoundError:
            continue
        if not stat.S_ISREG(info.st_mode) or not _is_valid_output(info):
            continue
        entries.append(
            OutputFileEntry(
                name=path.name,
                path=path.name,
                size=info.st_size,
                modified_at=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
            )
        )

    return sorted(entries, key=lambda entry: entry.modified_at, reverse=True)


def resolve_output_file(
    workspace_root: Path,
    user_id: str,
    conversation_id: str,
    file_path: str,
) -> Path:
    """解析 HTTP 下载路径，只允许 output 顶层的合法普通文件。"""
    output = safe_join(workspace_root, user_id, conversation_id, "output")
    file_path = file_path.strip()
    parts = Path(file_path).parts
    if (
        len(parts) != 1
        or parts[0].startswith(".")
        or parts[0] in {"", ".", ".."}
        or "/" in file_path
        or "\\" in file_path
    ):
        raise UnsafePathError("仅允许访问 output 顶层的非隐藏文件")

    path = safe_join(output, file_path)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode):
        raise FileNotFoundError("产物不存在")
    if not _is_valid_output(info):
        raise UnsafePathError("产物不可下载")
    return path


def write_atomic(path: Path, data: bytes) -> None:
    """在目标目录原子发布原件或派生的只读文本。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".upload-", delete=False) as file:
            temporary = Path(file.name)
            file.write(data)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
