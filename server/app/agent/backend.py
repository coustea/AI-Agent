"""DeepAgents 文件系统、Shell 与角色权限装配。"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from deepagents.backends import CompositeBackend, FilesystemBackend, LocalShellBackend
from deepagents.middleware.filesystem import FilesystemPermission

from app.agent.contracts import ChatPrincipal

# 由 Agent 装配时传给官方 FilesystemMiddleware。
WORKSPACE_PERMISSIONS = [
    FilesystemPermission(
        operations=["write"],
        paths=["/attachments/**", "/skills/**"],
        mode="deny",
    ),
]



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
