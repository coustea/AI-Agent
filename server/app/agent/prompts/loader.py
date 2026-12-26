"""读取统一系统提示词与外部模板，按角色装配系统提示。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal

import yaml

_PROMPTS_DIR = Path(__file__).resolve().parent
Role = Literal["tutor", "worker", "explorer"]

# 每种角色只注入其能力对应的分段，避免只读角色收到 Shell/记忆或 Worker 收到检索规则。
_ROLE_PARTS: dict[Role, tuple[str, ...]] = {
    "tutor": ("tutor", "common", "research", "shell", "memory"),
    "worker": ("worker", "common", "shell"),
    "explorer": ("explorer", "common", "research"),
}
_PART_MARKER = re.compile(r"^<!--\s*part:\s*([a-z]+)\s*-->$")
_SYSTEM_PARTS = frozenset(part for parts in _ROLE_PARTS.values() for part in parts)


@dataclass(frozen=True)
class Prompt:
    """模板正文及实际用于 Agent、工具装配的描述元数据。"""

    name: str
    description: str
    body: str
    tool_description: str | None = None


@dataclass(frozen=True)
class _SystemSource:
    """解析后的 system.md 角色描述与命名分段。"""

    descriptions: dict[str, str]
    parts: dict[str, str]


@cache
def load_prompt(name: str) -> Prompt:
    """读取单个外部模板（中间件或抽取提示）的 YAML 元数据与 Markdown 正文。

    Args:
        name: prompts 下不含扩展名的相对路径。

    Returns:
        名称、描述、正文及可选工具描述。
    """
    path = _PROMPTS_DIR / f"{name}.md"
    text = path.read_text(encoding="utf-8")
    header, body = text[4:].split("\n---\n", 1)
    metadata = yaml.safe_load(header)
    return Prompt(
        metadata["name"],
        metadata["description"],
        body.strip(),
        metadata.get("tool_description"),
    )


@cache
def _load_system_source() -> _SystemSource:
    """解析 system.md 的角色描述与分段，缺失、重复或未知分段直接报错。"""
    text = (_PROMPTS_DIR / "system.md").read_text(encoding="utf-8")
    header, body = text[4:].split("\n---\n", 1)
    metadata = yaml.safe_load(header)
    raw_roles = metadata.get("roles") if isinstance(metadata, dict) else None
    if not isinstance(raw_roles, dict):
        raise ValueError("system.md frontmatter 缺少 roles 映射")

    descriptions: dict[str, str] = {}
    for role in _ROLE_PARTS:
        role_meta = raw_roles.get(role)
        description = role_meta.get("description") if isinstance(role_meta, dict) else None
        # 子智能体的任务列表依赖角色描述，缺失时不能退化成空字符串。
        if not isinstance(description, str) or not description.strip():
            raise ValueError(f"system.md 缺少角色 {role} 的 description")
        descriptions[role] = description.strip()

    buffers: dict[str, list[str]] = {}
    current: str | None = None
    for line in body.splitlines():
        # 只有独占一行的分段标记切换归属，正文里的 Markdown 注释不会被误解析。
        match = _PART_MARKER.match(line.strip())
        if match:
            name = match.group(1)
            # 分段名和能力映射必须同时声明，拼写错误或重复分段直接暴露。
            if name not in _SYSTEM_PARTS:
                raise ValueError(f"system.md 包含未知分段：{name}")
            if name in buffers:
                raise ValueError(f"system.md 分段重复：{name}")
            buffers[name] = []
            current = name
            continue
        if current is None:
            if line.strip():
                raise ValueError("system.md 分段前存在未归属正文")
            continue
        buffers[current].append(line)

    missing = sorted(_SYSTEM_PARTS - buffers.keys())
    if missing:
        raise ValueError(f"system.md 缺少分段：{', '.join(missing)}")
    parts = {name: "\n".join(lines).strip() for name, lines in buffers.items()}
    return _SystemSource(descriptions, parts)


def build_system_prompt(*, role: Role) -> Prompt:
    """按角色装配 system.md 静态分段，返回完整系统提示。"""
    source = _load_system_source()
    try:
        part_names = _ROLE_PARTS[role]
    except KeyError:
        raise ValueError(f"未知角色：{role}") from None
    # 系统提示只保留静态规则，不再注入宿主机 skills 路径等运行期绝对路径。
    blocks = [source.parts[name] for name in part_names]
    return Prompt(role, source.descriptions[role], "\n\n".join(blocks))
