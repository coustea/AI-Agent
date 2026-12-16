"""读取 Markdown 提示词及元数据，构建与指令分隔的动态上下文。"""

from __future__ import annotations

import os
import platform
from dataclasses import dataclass
from datetime import date
from functools import cache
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
    # 模板必须由 YAML Frontmatter 开头并以闭合分隔线与正文隔开。
    if not text.startswith("---\n") or "\n---\n" not in text[4:]:
        raise ValueError(f"提示词缺少 YAML Frontmatter: {path}")
    header, body = text[4:].split("\n---\n", 1)
    try:
        metadata = yaml.safe_load(header)
    except yaml.YAMLError as exc:
        raise ValueError(f"提示词元数据无效: {path}") from exc
    # name 与 description 为必填非空字符串；tool_description 可选但出现时必须合法。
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
        # 解析正文所有占位符字段，必须与调用方声明的变量集合完全一致，避免漏传或多余参数。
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
    host: dict[str, object] = {}
    if role != "explorer":
        # Explorer 不执行 Shell，只有 Tutor/Worker 需要真实主机路径、系统与 CPU 信息。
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
    # 虚拟文件路径为所有角色共用；记忆文件入口仅 Tutor 拥有（其余角色传 None 被省略）。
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
        # Explorer 只需要路径约定，不附加工作区规范与本地 Shell 说明。
        return paths
    return join_blocks(load_prompt("workspace").body, load_prompt("local_shell").body, paths)
