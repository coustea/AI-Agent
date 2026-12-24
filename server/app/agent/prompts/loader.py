"""读取 Markdown 提示词及元数据，构建与指令分隔的动态上下文。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from html import escape
from pathlib import Path
from typing import Literal

import yaml

from app.core.config import AppSettings

_PROMPTS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Prompt:
    """模板正文及实际用于 Agent、工具装配的描述元数据。"""

    name: str
    description: str
    body: str
    tool_description: str | None = None


def build_xml_block(
    tag: str,
    body: str | None = None,
    **attrs: object,
) -> str:
    """构造 XML 语义块，转义属性并保留正文中的 Markdown 和代码。

    Args:
        tag: 由调用方提供的固定标签名。
        body: 可选正文，空白正文使用自闭合标签。
        attrs: 标签属性，省略 None 和空字符串，保留零值及布尔值。

    Returns:
        属性已转义、正文未转义的 XML 文本。
    """
    # 仅转义标签属性，正文中的 Markdown 和代码保留原样，避免双重转义破坏附件内容。
    attr_parts = []
    for key, value in attrs.items():
        # 省略 None 与空串；保留 0 和 False 等有意义的零值属性。
        if value is not None and str(value) != "":
            # 多行属性值压成单行，确保标签本身始终合法且可单行阅读。
            normalized = " ".join(str(value).splitlines()).strip()
            attr_parts.append(f'{key}="{escape(normalized, quote=True)}"')

    open_head = f"{tag} {' '.join(attr_parts)}" if attr_parts else tag

    body = body.strip() if body is not None else ""
    if not body:
        # 空正文使用自闭合标签，避免产生无意义的空行。
        return f"<{open_head} />"

    return f"<{open_head}>\n{body}\n</{tag}>"


def join_blocks(*blocks: str) -> str:
    """按空行顺序拼接非空的指令段落与动态数据块。"""
    return "\n\n".join(block.strip() for block in blocks if block and block.strip())


@cache
def load_prompt(name: str) -> Prompt:
    """读取 YAML 元数据与 Markdown 正文并返回提示词。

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


def build_workspace_prompt(
    cfg: AppSettings, *, role: Literal["tutor", "worker", "explorer"],
) -> str:
    """按角色装配工作区规则、可执行角色的 Shell 说明与虚拟挂载路径块。"""
    blocks = [load_prompt("workspace").body]
    shell_skills: Path | None = None
    if role != "explorer":
        # Explorer 没有 Shell/execute 工具，跳过 Shell 说明与真实技能路径，避免提示词与能力不一致。
        blocks.append(load_prompt("local_shell").body)
        shell_skills = cfg.skills_dir.resolve()
    # 虚拟文件路径为所有角色共用；记忆文件入口仅 Tutor 拥有（其余角色传 None 被省略）。
    paths = build_xml_block(
        "execution_paths",
        files_workspace="/",
        files_attachments="/attachments/",
        files_temp="/.temp/",
        files_output="/output/",
        files_skills="/skills/",
        files_memory="/memory/AGENTS.md" if role == "tutor" else None,
        shell_skills=shell_skills,
    )
    blocks.append(paths)
    return join_blocks(*blocks)
