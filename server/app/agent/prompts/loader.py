"""读取单主 Agent 系统提示词与外部模板，装配动态路径上下文。"""

from __future__ import annotations

from dataclasses import dataclass
from functools import cache
from html import escape
from pathlib import Path

import yaml

_PROMPTS_DIR = Path(__file__).resolve().parent


@dataclass(frozen=True)
class Prompt:
    """模板正文及实际用于工具装配的描述元数据。"""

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


def _split_frontmatter(text: str) -> tuple[str, str]:
    """拆分 YAML frontmatter 与正文，兼容 LF 与 CRLF 换行。"""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    if not normalized.startswith("---\n"):
        raise ValueError("模板缺少起始 frontmatter 分隔符")
    header, separator, body = normalized[4:].partition("\n---\n")
    if not separator:
        raise ValueError("模板缺少结束 frontmatter 分隔符")
    return header, body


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
    header, body = _split_frontmatter(text)
    metadata = yaml.safe_load(header)
    return Prompt(
        metadata["name"],
        metadata["description"],
        body.strip(),
        metadata.get("tool_description"),
    )


@cache
def _load_system_body() -> str:
    """读取系统提示词正文并校验 frontmatter 存在。"""
    text = (_PROMPTS_DIR / "system.md").read_text(encoding="utf-8")
    _, body = _split_frontmatter(text)
    content = body.strip()
    if not content:
        raise ValueError("system.md 正文不能为空")
    return content


def build_system_prompt() -> str:
    """装配单主 Agent 的系统提示词与虚拟路径 XML。"""
    paths = build_xml_block(
        "execution_paths",
        files_workspace=".",
        files_attachments="attachments/",
        files_temp=".temp/",
        files_output="output/",
        files_skills="/skills/",
        files_memory="/memory/AGENTS.md",
    )
    return join_blocks(_load_system_body(), paths)
