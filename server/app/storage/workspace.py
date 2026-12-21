"""业务与 Agent 共用的路径解析、原子写入及产物文件访问。"""

from __future__ import annotations

import asyncio
import mimetypes
import os
import stat
import weakref
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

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


class UnsafePathError(ValueError):
    """请求的文件路径不合法。"""


@dataclass(frozen=True)
class OutputFileEntry:
    """可下载产物的文件信息。"""

    name: str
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


def real_path(path: Path) -> Path:
    """返回跟随符号链接后的真实绝对路径。"""
    try:
        return path.resolve()
    except (ValueError, RuntimeError, OSError) as exc:
        raise UnsafePathError("非法文件路径") from exc


def ensure_within(path: Path, roots: Sequence[Path], *, follow: bool = True) -> Path:
    """校验目标真实路径位于任一授权根目录内；删除符号链接本身时只校验父目录归属。"""
    if follow:
        resolved = real_path(path)
        if not any(resolved.is_relative_to(real_path(root)) for root in roots):
            raise UnsafePathError("禁止访问当前会话工作区之外的文件")
        return resolved
    parent = real_path(path.parent)
    if not any(parent.is_relative_to(real_path(root)) for root in roots):
        raise UnsafePathError("禁止访问当前会话工作区之外的文件")
    return path.parent / path.name


def ensure_single_link(path: Path) -> None:
    """拒绝不可信的多链接普通文件，避免经由硬链接越权访问其他数据。"""
    try:
        info = path.lstat()
    except OSError:
        return
    if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
        raise UnsafePathError("禁止访问不可信的多链接普通文件")


@contextmanager
def open_verified_regular(path: Path) -> Iterator[tuple[BinaryIO, os.stat_result]]:
    """不跟随符号链接打开普通文件，并对同一文件描述符校验单硬链接。

    校验与读取共享同一个已打开的文件描述符，避免路径校验后再次按路径打开时，
    文件被并发替换为符号链接或硬链接而绕过访问边界。调用方负责按需捕获
    ``UnsafePathError`` 与 ``OSError``。
    """
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise UnsafePathError("仅允许读取工作区普通文件")
        if info.st_nlink != 1:
            raise UnsafePathError("禁止访问不可信的多链接普通文件")
        source = os.fdopen(fd, "rb")
        fd = -1  # 所有权移交文件对象，后续由 with 关闭
        with source:
            yield source, info
    finally:
        if fd >= 0:
            os.close(fd)


def read_verified_bytes(path: Path) -> bytes:
    """通过受验证的普通文件描述符读取完整字节内容。"""
    with open_verified_regular(path) as (source, _info):
        return source.read()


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


def write_atomic(path: Path, data: bytes, *, private: bool = False) -> None:
    """以随机独占临时文件原子发布内容：普通文件遵循 umask 并保留既有 rwx 权限，私有文件保持私有。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_mode: int | None = None
    if not private:
        try:
            info = path.lstat()
        except OSError:
            info = None
        if info is not None and stat.S_ISREG(info.st_mode):
            existing_mode = stat.S_IMODE(info.st_mode) & 0o777
    temporary: Path | None = None
    try:
        for _ in range(32):
            candidate = path.parent / f".upload-{uuid4().hex}"
            try:
                fd = os.open(candidate, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600 if private else 0o666)
            except FileExistsError:
                continue
            temporary = candidate
            break
        else:
            raise OSError("无法创建临时写入文件")
        with os.fdopen(fd, "wb") as file:
            file.write(data)
            if existing_mode is not None:
                os.fchmod(file.fileno(), existing_mode)
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
