"""会话目录、DeepAgents 后端装配与产物访问。"""

from __future__ import annotations

import mimetypes
import os
import stat
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from deepagents.backends import (
    CompositeBackend,
    FilesystemBackend,
    LocalShellBackend,
)
from deepagents.middleware.filesystem import FilesystemPermission


MAX_OUTPUT_BYTES = 128 * 1024 * 1024

mimetypes.add_type("application/json", ".excalidraw")

# 由 Agent 装配时传给官方 FilesystemMiddleware。
WORKSPACE_PERMISSIONS = [
    FilesystemPermission(
        operations=["write"],
        paths=["/attachments/**", "/skills/**"],
        mode="deny",
    ),
]


class UnsafePathError(ValueError):
    """请求的文件路径不合法。"""


@dataclass(frozen=True)
class ChatPrincipal:
    user_id: str
    conversation_id: str
    workspace_dir: Path
    memory_dir: Path


@dataclass(frozen=True)
class OutputFileEntry:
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
    except ValueError as exc:
        raise UnsafePathError("非法文件路径") from exc

    if resolved != path:
        raise UnsafePathError("禁止符号链接或目录穿越")

    return resolved


def guess_mime(filename: str) -> str:
    """根据产物扩展名返回下载 MIME 类型。"""
    return mimetypes.guess_type(filename)[0] or "application/octet-stream"


def build_backend(
    principal: ChatPrincipal,
    *,
    skills_dir: Path,
    shell_timeout: int,
    role: Literal["tutor", "worker", "explorer"],
) -> CompositeBackend:
    """装配角色所需的原生后端；Shell 仅限可信开发环境。"""
    workspace = principal.workspace_dir
    for name in ("attachments", "output", ".temp"):
        (workspace / name).mkdir(parents=True, exist_ok=True)

    routes = {
        "/attachments/": FilesystemBackend(root_dir=workspace / "attachments"),
        "/skills/": FilesystemBackend(root_dir=skills_dir),
    }
    if role == "tutor":
        principal.memory_dir.mkdir(parents=True, exist_ok=True)
        routes["/memory/"] = FilesystemBackend(root_dir=principal.memory_dir)

    backend = (
        FilesystemBackend(root_dir=workspace)
        if role == "explorer"
        else LocalShellBackend(
            root_dir=workspace,
            timeout=shell_timeout,
            inherit_env=True,
        )
    )
    return CompositeBackend(default=backend, routes=routes)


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
