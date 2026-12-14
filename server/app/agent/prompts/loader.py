"""读取 Markdown 提示词及元数据，构建与指令分隔的动态上下文。"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from html import escape
from pathlib import Path
from string import Formatter
from typing import Literal

import yaml

from app.agent.runtime.contracts import ChatPrincipal
from app.core.config import SERVER_DIR, AppSettings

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
        if value is not None and str(value) != "":
            normalized = " ".join(str(value).splitlines()).strip()
            attr_parts.append(f'{key}="{escape(normalized, quote=True)}"')

    open_head = f"{tag} {' '.join(attr_parts)}" if attr_parts else tag

    body = body.strip() if body is not None else ""
    if not body:
        return f"<{open_head} />"

    return f"<{open_head}>\n{body}\n</{tag}>"


def join_blocks(*blocks: str) -> str:
    """按空行顺序拼接非空的指令段落与动态数据块。"""
    return "\n\n".join(block.strip() for block in blocks if block and block.strip())


@lru_cache(maxsize=None)
def load_prompt(name: str, *, variables: tuple[str, ...] = ()) -> Prompt:
    """读取 YAML 元数据与 Markdown 正文，并核对动态模板的完整变量集合。

    Args:
        name: prompts 下不含扩展名的相对路径。
        variables: 需要通过 str.format 注入的准确变量名，静态正文无需指定。

    Returns:
        经过校验的名称、描述、正文及可选工具描述。

    Raises:
        FileNotFoundError: 模板不存在。
        ValueError: 元数据、正文或模板变量不符合契约。
    """
    path = _PROMPTS_DIR / f"{name}.md"

    if not path.is_file():
        raise FileNotFoundError(f"提示词模板不存在: {path}")

    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError(f"提示词缺少 YAML Frontmatter: {path}")
    header, body = text[4:].split("\n---\n", 1)
    try:
        metadata = yaml.safe_load(header)
    except yaml.YAMLError as exc:
        raise ValueError(f"提示词元数据无效: {path}") from exc
    if not isinstance(metadata, dict) or any(
        not isinstance(metadata.get(key), str) or not metadata[key].strip()
        for key in ("name", "description")
    ):
        raise ValueError(f"提示词必须提供非空 name 和 description: {path}")
    if metadata["name"] != Path(name).name or not body.strip():
        raise ValueError(f"提示词名称与路径不一致或正文为空: {path}")
    description = metadata.get("tool_description")
    if description is not None and (not isinstance(description, str) or not description.strip()):
        raise ValueError(f"提示词 tool_description 必须为非空字符串: {path}")
    if variables:
        try:
            fields = {field for _, field, _, _ in Formatter().parse(body) if field is not None}
        except ValueError as exc:
            raise ValueError(f"提示词变量语法错误: {path}") from exc
        if fields != set(variables):
            raise ValueError(f"提示词变量不匹配: {path}; expected={variables}, actual={sorted(fields)}")
    return Prompt(metadata["name"].strip(), metadata["description"].strip(), body.strip(), description)


def build_workspace_prompt(
    principal: ChatPrincipal, cfg: AppSettings, *, role: Literal["tutor", "worker", "explorer"],
) -> str:
    """按角色提供工作区规范与路径；Explorer 只读，Tutor 与 Worker 默认附加本地执行环境信息。"""
    shell = role != "explorer"
    host: dict[str, object] = {}
    if shell:
        workspace = principal.workspace_dir.resolve()
        host = {
            "shell_workspace": workspace,
            "shell_attachments": workspace / "attachments",
            "shell_temp": workspace / ".temp",
            "shell_output": workspace / "output",
            "shell_skills": cfg.skills_dir.resolve(),
            "project": SERVER_DIR,
            "os": platform.system(),
            "arch": platform.machine(),
            "cpu_cores": os.cpu_count() or 0,
        }
    paths = build_xml_block(
        "execution_paths",
        files_workspace="/",
        files_attachments="/attachments/",
        files_temp="/.temp/",
        files_output="/output/",
        files_skills="/skills/",
        files_memory="/memory/AGENTS.md" if role == "tutor" else None,
        today=date.today().isoformat(),
        **host,
    )
    if role == "explorer":
        return paths
    return join_blocks(load_prompt("workspace").body, load_prompt("local_shell").body, paths)
