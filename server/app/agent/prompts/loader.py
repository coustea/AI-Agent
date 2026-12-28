"""读取系统提示词、外部模板与紧凑技能索引，装配单一纯字符串系统提示词。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import cache
from html import escape
from pathlib import Path

import yaml

_PROMPTS_DIR = Path(__file__).resolve().parent
_LICENSE_SUFFIX_RE = re.compile(r"\s*\(License:[^)]*\)\s*", re.IGNORECASE)
_SKILLS_CACHE: tuple[Path, float, str] | None = None


@dataclass(frozen=True)
class Prompt:
    """模板正文及元数据。"""

    name: str
    description: str
    body: str
    tool_description: str | None = None


def build_xml_block(
    tag: str,
    body: str | None = None,
    **attrs: object,
) -> str:
    """构造 XML 语义块，转义属性并保留正文原样。"""
    attr_parts = []
    for key, value in attrs.items():
        if value is not None and str(value) != "":
            normalized = " ".join(str(value).splitlines()).strip()
            attr_parts.append(f'{key}="{escape(normalized, quote=True)}"')
    open_head = f"{tag} {' '.join(attr_parts)}" if attr_parts else tag
    body = body.strip() if body is not None else ""
    return f"<{open_head} />" if not body else f"<{open_head}>\n{body}\n</{tag}>"


def join_blocks(*blocks: str) -> str:
    """按空行顺序拼接非空段落。"""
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
    """读取 prompts 目录下单个外部模板的元数据与正文。"""
    path = _PROMPTS_DIR / f"{name}.md"
    header, body = _split_frontmatter(path.read_text(encoding="utf-8"))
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
    _, body = _split_frontmatter((_PROMPTS_DIR / "system.md").read_text(encoding="utf-8"))
    content = body.strip()
    if not content:
        raise ValueError("system.md 正文不能为空")
    return content


def load_skills_index(skills_dir: Path | None) -> str:
    """扫描技能目录 frontmatter 生成紧凑单行技能索引（按目录修改时间缓存）。"""
    global _SKILLS_CACHE
    if skills_dir is None or not skills_dir.is_dir():
        return ""
    resolved = skills_dir.resolve()
    skill_files = sorted(resolved.glob("*/SKILL.md"))
    if not skill_files:
        return ""
    latest_mtime = max(p.stat().st_mtime for p in skill_files)
    if _SKILLS_CACHE is not None and _SKILLS_CACHE[0] == resolved and _SKILLS_CACHE[1] == latest_mtime:
        return _SKILLS_CACHE[2]

    lines = ["# 可用技能（按需用 read_file 读取对应 SKILL.md）"]
    for path in skill_files:
        try:
            header, _ = _split_frontmatter(path.read_text(encoding="utf-8"))
            meta = yaml.safe_load(header) or {}
        except Exception:
            continue
        name = str(meta.get("name") or path.parent.name).strip()
        desc = _LICENSE_SUFFIX_RE.sub(" ", str(meta.get("description") or "")).strip()
        desc = " ".join(desc.split())
        if len(desc) > 72:
            desc = desc[:69] + "..."
        lines.append(f"- **{name}**: {desc} (`/skills/{path.parent.name}/SKILL.md`)")

    rendered = "\n".join(lines) if len(lines) > 1 else ""
    _SKILLS_CACHE = (resolved, latest_mtime, rendered)
    return rendered


def build_system_prompt(skills_dir: Path | None = None) -> str:
    """装配单主 Agent 的单一纯字符串系统提示词（含虚拟路径与紧凑技能索引）。"""
    paths = build_xml_block(
        "execution_paths",
        files_workspace=".",
        files_attachments="attachments/",
        files_temp=".temp/",
        files_output="output/",
        files_skills="/skills/",
        files_memory="/memory/AGENTS.md",
    )
    return join_blocks(_load_system_body(), paths, load_skills_index(skills_dir))
