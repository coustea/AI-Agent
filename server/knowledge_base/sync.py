"""计算机专业本地知识库同步与核心语料清洗脚本。"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

KB_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCES_PATH = KB_DIR / "sources.yaml"
DEFAULT_CORPUS_DIR = KB_DIR / "corpus"
DEFAULT_MANIFEST_PATH = KB_DIR / "manifest.json"
VALID_FORMATS = frozenset({"markdown", "asciidoc"})
ALLOWED_EXTENSIONS = {"markdown": {".md", ".markdown"}, "asciidoc": {".asc", ".adoc"}}

_FRONTMATTER_RE = re.compile(r"\A---\n(.*?)\n---\n+", re.DOTALL)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_BADGE_LINK_RE = re.compile(r"\[!\[[^\]]*\]\([^)]*\)\]\([^)]*\)")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")
_DATA_IMAGE_REF_RE = re.compile(r"^\s*\[[^\]]+\]:\s*data:image/.*$", re.IGNORECASE)
_DATA_IMAGE_INLINE_RE = re.compile(r"data:image/[a-z0-9.+-]+;base64,[A-Za-z0-9+/=]+", re.IGNORECASE)
_HTML_LAYOUT_TAG_RE = re.compile(
    r"</?(?:div|p|center|font|span|details|summary|figure|figcaption|picture|source|section|article|header|footer|aside|main|nav|kbd|sup|sub)\b[^>]*>",
    re.IGNORECASE,
)
_HTML_VOID_TAG_RE = re.compile(r"<(?:img|image|br|hr)\b[^>]*/?>", re.IGNORECASE)
_HTML_EMPTY_ANCHOR_RE = re.compile(r"<a\b[^>]*>\s*</a>", re.IGNORECASE)
_SITE_DIRECTIVE_RE = re.compile(r"^\s*(?::::.*|\{%.*%\})\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_NON_CORE_HEADING_RE = re.compile(
    r"(?:关于作者|关注作者|作者简介|公众号|知识星球|加入我们|交流群|学习交流|联系作者|联系方式|"
    r"致谢|鸣谢|打赏|赞助|赞赏|推荐阅读|往期推荐|往期文章|版权声明|支持作者|完结撒花|"
    r"参考书籍推荐|参考资料|延伸阅读|电子书|资料领取|广告|精选文章|个人面经|面试经验分享|勘误记录|"
    r"关注我|欢迎关注|contributing|acknowledgements?|credits|sponsors?|license)",
    re.IGNORECASE,
)
_PROMO_LINE_RE = re.compile(
    r"(?:微信公众号|关注公众号|微信搜索|欢迎微信|欢迎关注|扫码关注|知识星球|加微信|二维码|赞赏|打赏|点击下方|"
    r"领取.{0,12}资料|免费领取|回复.{0,12}获取|回复「.{1,16}」|往期推荐|原创不易|一键三连|"
    r"点个\s*Star|求\s*Star|shields\.io|img\.shields\.io|buymeacoffee|ko-fi|"
    r"欢迎加入.{0,12}群|扫码.{0,8}关注|就爱图解计算机基础)",
    re.IGNORECASE,
)

_ASCIIDOC_HEADING_RE = re.compile(r"^(=+)\s+(.+?)\s*$")
_ASCIIDOC_SOURCE_RE = re.compile(r"^\[source(?:,\s*([^,\]]+))?[^\]]*\]\s*$")
_ASCIIDOC_ATTR_RE = re.compile(r"^:[^:\s]+:.*$")
_ASCIIDOC_ANCHOR_RE = re.compile(r"^\[\[[^\]]+\]\]\s*$")
_ASCIIDOC_DIRECTIVE_RE = re.compile(
    r"^(?:include|image|ifdef|ifndef|endif|ifeval)::|//.*$"
)
_ASCIIDOC_ADMONITION_RE = re.compile(r"^\[(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$")
_ASCIIDOC_LINK_RE = re.compile(r"(https?://[^\s\[\]]+)\[([^\]]*)\]")
_ASCIIDOC_XREF_RE = re.compile(r"<<[^,>]+,([^>]+)>>")
_ASCIIDOC_XREF_PLAIN_RE = re.compile(r"<<([^>]+)>>")
_ASCIIDOC_MONO_RE = re.compile(r"(?<![A-Za-z0-9_+])\+([^\s+][^+\n]*?[^\s+]|[^\s+])\+(?![A-Za-z0-9_+])")


@dataclass(frozen=True)
class SourceSpec:
    """单个知识库数据源的声明配置。"""

    id: str
    repo: str
    branch: str
    domain: str
    subject: str
    format: str
    license: str
    sparse_paths: tuple[str, ...]
    exclude_patterns: tuple[str, ...] = field(default_factory=tuple)
    allow_readme: bool = False
    min_body_chars: int = 150


def load_sources(sources_path: Path = DEFAULT_SOURCES_PATH) -> list[SourceSpec]:
    """从 YAML 清单加载并校验知识库数据源配置。"""
    raw = yaml.safe_load(sources_path.read_text(encoding="utf-8")) or {}
    items = raw.get("sources")
    if not isinstance(items, list) or not items:
        raise ValueError(f"{sources_path} 缺少有效的 sources 列表")

    specs: list[SourceSpec] = []
    seen_ids: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            raise ValueError("sources 条目必须为映射对象")
        source_id = str(item.get("id", "")).strip()
        repo = str(item.get("repo", "")).strip()
        branch = str(item.get("branch", "")).strip()
        domain = str(item.get("domain", "")).strip()
        subject = str(item.get("subject", "")).strip()
        fmt = str(item.get("format", "markdown")).strip().lower()
        lic = str(item.get("license", "")).strip() or "Unknown"
        sparse_paths = tuple(
            str(p).strip().strip("/") for p in (item.get("sparse_paths") or []) if str(p).strip()
        )
        exclude_patterns = tuple(
            str(p).strip() for p in (item.get("exclude_patterns") or []) if str(p).strip()
        )
        allow_readme = bool(item.get("allow_readme", False))
        min_body_chars = int(item.get("min_body_chars", 150))

        if not all((source_id, repo, branch, domain, subject)) or not sparse_paths:
            raise ValueError(f"数据源配置字段不完整: {item}")
        if fmt not in VALID_FORMATS:
            raise ValueError(f"数据源 {source_id} 的 format 不受支持: {fmt}")
        if source_id in seen_ids:
            raise ValueError(f"存在重复的数据源 id: {source_id}")

        seen_ids.add(source_id)
        specs.append(
            SourceSpec(
                id=source_id,
                repo=repo,
                branch=branch,
                domain=domain,
                subject=subject,
                format=fmt,
                license=lic,
                sparse_paths=sparse_paths,
                exclude_patterns=exclude_patterns,
                allow_readme=allow_readme,
                min_body_chars=min_body_chars,
            )
        )
    return specs


def _glob_match(rel_posix: str, pattern: str) -> bool:
    """使用确定性路径通配符判断相对路径是否命中排除规则。"""
    tokens: list[str] = ["^"]
    idx = 0
    n = len(pattern)
    while idx < n:
        if pattern[idx : idx + 3] == "**/":
            tokens.append("(?:.+/)?")
            idx += 3
        elif pattern[idx : idx + 2] == "**":
            tokens.append(".*")
            idx += 2
        elif pattern[idx] == "*":
            tokens.append("[^/]*")
            idx += 1
        elif pattern[idx] == "?":
            tokens.append("[^/]")
            idx += 1
        else:
            tokens.append(re.escape(pattern[idx]))
            idx += 1
    tokens.append("$")
    return re.match("".join(tokens), rel_posix) is not None


def _is_excluded(rel_posix: str, spec: SourceSpec) -> bool:
    """判断源文件是否属于非核心文件或匹配排除规则。"""
    name = rel_posix.rsplit("/", 1)[-1]
    if not spec.allow_readme and name.lower() == "readme.md":
        return True
    return any(_glob_match(rel_posix, pattern) for pattern in spec.exclude_patterns)


def _run_git(args: list[str], cwd: Path | None = None) -> str:
    """执行 git 子命令并在失败时抛出包含 stderr 的异常。"""
    proc = subprocess.run(
        ["git", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"git {' '.join(args)} 失败: {err}")
    return proc.stdout.strip()


def clone_sparse_repo(
    repo: str,
    branch: str,
    sparse_paths: list[str],
    dest_dir: Path,
    retries: int = 3,
) -> str:
    """通过稀疏浅克隆拉取指定仓库路径，内置指数退避重试并返回 HEAD 提交哈希。"""
    repo_url = f"https://github.com/{repo}.git"
    last_error: Exception | None = None
    for attempt in range(retries):
        if dest_dir.exists():
            shutil.rmtree(dest_dir)
        try:
            _run_git(
                [
                    "clone",
                    "--depth",
                    "1",
                    "--filter=blob:none",
                    "--no-checkout",
                    "--branch",
                    branch,
                    repo_url,
                    str(dest_dir),
                ]
            )
            _run_git(["sparse-checkout", "init", "--no-cone"], cwd=dest_dir)
            _run_git(["sparse-checkout", "set", *sparse_paths], cwd=dest_dir)
            _run_git(["checkout"], cwd=dest_dir)
            return _run_git(["rev-parse", "HEAD"], cwd=dest_dir)
        except Exception as exc:
            last_error = exc
            if attempt + 1 < retries:
                time.sleep(3 * (2**attempt))

    raise RuntimeError(f"仓库 {repo} 克隆失败（已重试 {retries} 次）: {last_error}") from last_error


def convert_asciidoc_to_markdown(text: str) -> str:
    """将 AsciiDoc（如 Pro Git）确定性转换为干净的 Markdown 文本。"""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    output: list[str] = []
    in_code = False
    code_delim = ""
    pending_lang = ""
    pending_admonition = ""

    for idx, line in enumerate(lines):
        stripped = line.strip()

        if in_code:
            if stripped == code_delim:
                output.append("```")
                in_code = False
                code_delim = ""
            else:
                output.append(line)
            continue

        if stripped in {"----", "...."}:
            lang = pending_lang if stripped == "----" else ""
            output.append(f"```{lang}".rstrip())
            in_code = True
            code_delim = stripped
            pending_lang = ""
            continue

        source_match = _ASCIIDOC_SOURCE_RE.match(stripped)
        if source_match:
            pending_lang = (source_match.group(1) or "").strip()
            continue

        admon_match = _ASCIIDOC_ADMONITION_RE.match(stripped)
        if admon_match:
            pending_admonition = admon_match.group(1)
            continue

        if stripped == "====":
            if pending_admonition:
                output.append(f"> **{pending_admonition}**:")
                pending_admonition = ""
            continue

        if (
            _ASCIIDOC_ATTR_RE.match(stripped)
            or _ASCIIDOC_ANCHOR_RE.match(stripped)
            or _ASCIIDOC_DIRECTIVE_RE.match(stripped)
        ):
            continue

        # 图片说明行 `.Figure title` 若紧跟 image:: 之前则丢弃，避免残留孤立标题。
        if stripped.startswith(".") and len(stripped) > 1 and not stripped.startswith(".."):
            next_line = lines[idx + 1].strip() if idx + 1 < len(lines) else ""
            if next_line.startswith("image::"):
                continue

        heading_match = _ASCIIDOC_HEADING_RE.match(line)
        if heading_match:
            level = min(6, len(heading_match.group(1)))
            output.append(f"{'#' * level} {heading_match.group(2).strip()}")
            pending_lang = ""
            continue

        cleaned = _ASCIIDOC_LINK_RE.sub(
            lambda m: f"[{m.group(2) or m.group(1)}]({m.group(1)})", line
        )
        cleaned = _ASCIIDOC_XREF_RE.sub(r"\1", cleaned)
        cleaned = _ASCIIDOC_XREF_PLAIN_RE.sub(r"\1", cleaned)
        cleaned = _ASCIIDOC_MONO_RE.sub(r"`\1`", cleaned)
        if pending_admonition and stripped:
            cleaned = f"> **{pending_admonition}**: {cleaned}"
            pending_admonition = ""
        output.append(cleaned)

    return "\n".join(output)


def _update_fence_state(
    stripped: str, in_code: bool, fence_char: str, fence_len: int
) -> tuple[bool, str, int, bool]:
    """检测并返回代码块围栏状态及当前行是否为围栏边界。"""
    if not stripped:
        return in_code, fence_char, fence_len, False
    marker = stripped[0]
    if marker not in {"`", "~"}:
        return in_code, fence_char, fence_len, False
    run_len = len(stripped) - len(stripped.lstrip(marker))
    if run_len < 3:
        return in_code, fence_char, fence_len, False

    if not in_code:
        return True, marker, run_len, True
    if marker == fence_char and run_len >= fence_len and stripped[run_len:].strip() == "":
        return False, "", 0, True
    return in_code, fence_char, fence_len, False


def clean_markdown(text: str, *, min_body_chars: int = 150) -> str | None:
    """清洗 Markdown 正文噪音、保留代码块与公式，并丢弃空壳短页面。"""
    normalized = text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    normalized = _FRONTMATTER_RE.sub("", normalized, count=1)

    lines = normalized.split("\n")
    cleaned_lines: list[str] = []
    in_code = False
    fence_char = ""
    fence_len = 0
    in_math = False
    in_html_comment = False
    skip_section_level: int | None = None

    for raw_line in lines:
        stripped = raw_line.strip()

        if in_code:
            in_code, fence_char, fence_len, _ = _update_fence_state(
                stripped, in_code, fence_char, fence_len
            )
            if skip_section_level is None:
                cleaned_lines.append(raw_line.rstrip())
            continue

        if in_math:
            if stripped == "$$" or stripped.endswith("$$"):
                in_math = False
            if skip_section_level is None:
                cleaned_lines.append(raw_line.rstrip())
            continue

        if in_html_comment:
            if "-->" in raw_line:
                in_html_comment = False
            continue

        if "<!--" in raw_line:
            line_no_comment = _HTML_COMMENT_RE.sub("", raw_line)
            if "<!--" in line_no_comment:
                in_html_comment = True
                line_no_comment = line_no_comment.split("<!--", 1)[0]
            raw_line = line_no_comment
            stripped = raw_line.strip()
            if not stripped:
                continue

        # 围栏与数学块状态必须在跳过章节前更新，避免被跳章节内代码注释误判为标题或破坏围栏配对。
        new_in_code, new_char, new_len, is_fence = _update_fence_state(
            stripped, in_code, fence_char, fence_len
        )
        if is_fence:
            in_code, fence_char, fence_len = new_in_code, new_char, new_len
            if skip_section_level is None:
                cleaned_lines.append(raw_line.rstrip())
            continue

        if stripped.startswith("$$"):
            if stripped == "$$" or stripped.count("$$") == 1:
                in_math = True
            if skip_section_level is None:
                cleaned_lines.append(raw_line.rstrip())
            continue

        heading_match = _HEADING_RE.match(stripped)
        if heading_match:
            level = len(heading_match.group(1))
            title_text = heading_match.group(2).strip()
            if skip_section_level is not None and level <= skip_section_level:
                skip_section_level = None
            if skip_section_level is None and _NON_CORE_HEADING_RE.search(title_text):
                skip_section_level = level
                continue

        if skip_section_level is not None:
            continue

        if (
            _SITE_DIRECTIVE_RE.match(raw_line)
            or _PROMO_LINE_RE.search(raw_line)
            or _DATA_IMAGE_REF_RE.match(raw_line)
        ):
            continue

        line = _BADGE_LINK_RE.sub("", raw_line)
        line = _MD_IMAGE_RE.sub("", line)
        line = _DATA_IMAGE_INLINE_RE.sub("", line)
        line = _HTML_EMPTY_ANCHOR_RE.sub("", line)
        line = _HTML_VOID_TAG_RE.sub("", line)
        line = _HTML_LAYOUT_TAG_RE.sub("", line)
        line = re.sub(r"\s+$", "", line)

        if raw_line.strip() and not line.strip():
            continue

        cleaned_lines.append(line)

    # 折叠连续空白行，保持紧凑结构。
    compact: list[str] = []
    blank_run = 0
    for line in cleaned_lines:
        if not line.strip():
            blank_run += 1
            if blank_run <= 1 and compact:
                compact.append("")
        else:
            blank_run = 0
            compact.append(line)

    while compact and (
        not compact[-1].strip() or re.fullmatch(r"[-*_]{3,}", compact[-1].strip())
    ):
        compact.pop()

    result = "\n".join(compact).strip()
    if not result:
        return None

    substantive_lines = [
        line
        for line in compact
        if line.strip()
        and not _HEADING_RE.match(line.strip())
        and not re.fullmatch(r"[-*_]{3,}", line.strip())
    ]
    substantive_chars = sum(len(re.sub(r"\s+", "", line)) for line in substantive_lines)
    if substantive_chars < min_body_chars:
        return None

    return result


def extract_title(body: str, fallback_stem: str) -> str:
    """从清洗后的正文提取一级标题，缺失时回退到文件名。"""
    in_code = False
    fence_char = ""
    fence_len = 0
    for raw_line in body.split("\n"):
        stripped = raw_line.strip()
        in_code, fence_char, fence_len, is_fence = _update_fence_state(
            stripped, in_code, fence_char, fence_len
        )
        if is_fence or in_code:
            continue
        match = _HEADING_RE.match(stripped)
        if match and len(match.group(1)) == 1:
            return match.group(2).strip()
    return fallback_stem.replace("_", " ").replace("-", " ").strip() or fallback_stem


def render_with_frontmatter(meta: dict[str, Any], body: str) -> str:
    """将标准化元数据序列化为 YAML Frontmatter 并与正文拼接。"""
    frontmatter = yaml.safe_dump(
        meta,
        allow_unicode=True,
        sort_keys=False,
        default_flow_style=False,
    ).strip()
    return f"---\n{frontmatter}\n---\n\n{body}\n"


def _iter_source_files(repo_dir: Path, spec: SourceSpec) -> list[Path]:
    """收集仓库稀疏路径下符合扩展名且未被排除的源文件列表。"""
    exts = ALLOWED_EXTENSIONS[spec.format]
    candidates: list[Path] = []
    seen: set[Path] = set()
    for sparse_rel in spec.sparse_paths:
        target = repo_dir / sparse_rel
        if not target.exists():
            continue
        files = [target] if target.is_file() else sorted(target.rglob("*"))
        for file_path in files:
            if not file_path.is_file() or file_path in seen:
                continue
            if file_path.suffix.lower() not in exts:
                continue
            rel_posix = file_path.relative_to(repo_dir).as_posix()
            if _is_excluded(rel_posix, spec):
                continue
            seen.add(file_path)
            candidates.append(file_path)
    return candidates


def _process_source(
    spec: SourceSpec,
    repo_dir: Path,
    commit: str,
    corpus_dir: Path,
) -> tuple[list[dict[str, Any]], int]:
    """清洗单个数据源的所有核心文件并原子写入目标语料目录。"""
    target_dir = corpus_dir / spec.domain / spec.id
    target_dir.parent.mkdir(parents=True, exist_ok=True)
    staging_dir = target_dir.parent / f".staging-{spec.id}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    docs: list[dict[str, Any]] = []
    skipped = 0

    try:
        for src_file in _iter_source_files(repo_dir, spec):
            rel_posix = src_file.relative_to(repo_dir).as_posix()
            raw_text = src_file.read_text(encoding="utf-8", errors="replace")
            if spec.format == "asciidoc":
                raw_text = convert_asciidoc_to_markdown(raw_text)

            cleaned = clean_markdown(raw_text, min_body_chars=spec.min_body_chars)
            if cleaned is None:
                skipped += 1
                continue

            out_rel = Path(rel_posix).with_suffix(".md")
            out_file = staging_dir / out_rel
            out_file.parent.mkdir(parents=True, exist_ok=True)

            doc_id = f"{spec.domain}/{spec.id}/{out_rel.with_suffix('').as_posix()}"
            title = extract_title(cleaned, out_rel.stem)
            content_sha256 = hashlib.sha256(cleaned.encode("utf-8")).hexdigest()
            meta = {
                "doc_id": doc_id,
                "title": title,
                "domain": spec.domain,
                "subject": spec.subject,
                "source_id": spec.id,
                "source_repo": spec.repo,
                "source_path": rel_posix,
                "commit": commit,
                "license": spec.license,
                "content_sha256": content_sha256,
            }
            rendered = render_with_frontmatter(meta, cleaned)
            out_file.write_text(rendered, encoding="utf-8")

            corpus_rel = f"{spec.domain}/{spec.id}/{out_rel.as_posix()}"
            docs.append(
                {
                    "doc_id": doc_id,
                    "path": corpus_rel,
                    "title": title,
                    "domain": spec.domain,
                    "subject": spec.subject,
                    "source_id": spec.id,
                    "source_repo": spec.repo,
                    "source_path": rel_posix,
                    "commit": commit,
                    "license": spec.license,
                    "chars": len(cleaned),
                    "bytes": len(rendered.encode("utf-8")),
                    "content_sha256": content_sha256,
                }
            )

        if target_dir.exists():
            shutil.rmtree(target_dir)
        staging_dir.rename(target_dir)
    finally:
        if staging_dir.exists():
            shutil.rmtree(staging_dir)

    return docs, skipped


def _scan_existing_source(spec: SourceSpec, corpus_dir: Path) -> list[dict[str, Any]]:
    """扫描已落盘的数据源目录并提取其元数据（用于 --keep-existing 或合并清单）。"""
    target_dir = corpus_dir / spec.domain / spec.id
    if not target_dir.is_dir():
        return []
    docs: list[dict[str, Any]] = []
    for md_file in sorted(target_dir.rglob("*.md")):
        raw = md_file.read_text(encoding="utf-8")
        fm_match = _FRONTMATTER_RE.match(raw)
        if not fm_match:
            continue
        meta = yaml.safe_load(fm_match.group(1)) or {}
        body = raw[fm_match.end() :].strip()
        rel_corpus = md_file.relative_to(corpus_dir).as_posix()
        docs.append(
            {
                "doc_id": meta.get("doc_id", rel_corpus[:-3]),
                "path": rel_corpus,
                "title": meta.get("title", md_file.stem),
                "domain": meta.get("domain", spec.domain),
                "subject": meta.get("subject", spec.subject),
                "source_id": meta.get("source_id", spec.id),
                "source_repo": meta.get("source_repo", spec.repo),
                "source_path": meta.get("source_path", rel_corpus),
                "commit": meta.get("commit", ""),
                "license": meta.get("license", spec.license),
                "chars": len(body),
                "bytes": md_file.stat().st_size,
                "content_sha256": meta.get("content_sha256", ""),
            }
        )
    return docs


def write_manifest(
    corpus_dir: Path,
    manifest_path: Path,
    documents: list[dict[str, Any]],
    skipped_by_source: dict[str, int],
) -> dict[str, Any]:
    """汇总语料统计与文件级 SHA256 清单并写入 manifest.json。"""
    domain_stats: dict[str, dict[str, int]] = defaultdict(
        lambda: {"files": 0, "chars": 0, "bytes": 0}
    )
    source_stats: dict[str, dict[str, Any]] = {}

    for doc in documents:
        d_entry = domain_stats[doc["domain"]]
        d_entry["files"] += 1
        d_entry["chars"] += doc["chars"]
        d_entry["bytes"] += doc["bytes"]

        sid = doc["source_id"]
        if sid not in source_stats:
            source_stats[sid] = {
                "domain": doc["domain"],
                "subject": doc["subject"],
                "repo": doc["source_repo"],
                "commit": doc["commit"],
                "license": doc["license"],
                "files": 0,
                "chars": 0,
                "bytes": 0,
                "skipped": skipped_by_source.get(sid, 0),
            }
        s_entry = source_stats[sid]
        s_entry["files"] += 1
        s_entry["chars"] += doc["chars"]
        s_entry["bytes"] += doc["bytes"]

    payload = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "total_files": len(documents),
        "total_chars": sum(doc["chars"] for doc in documents),
        "total_bytes": sum(doc["bytes"] for doc in documents),
        "domains": dict(sorted(domain_stats.items())),
        "sources": dict(sorted(source_stats.items())),
        "documents": sorted(documents, key=lambda d: d["path"]),
    }
    manifest_path.parent.mkdir(parents=True, exist_ok=True)
    manifest_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    return payload


def sync_knowledge_base(
    *,
    sources_path: Path = DEFAULT_SOURCES_PATH,
    corpus_dir: Path = DEFAULT_CORPUS_DIR,
    manifest_path: Path = DEFAULT_MANIFEST_PATH,
    only: set[str] | None = None,
    dry_run: bool = False,
    keep_existing: bool = False,
) -> dict[str, Any]:
    """执行知识库稀疏克隆、清洗转换与清单生成。"""
    all_specs = load_sources(sources_path)
    if only:
        unknown = only - {spec.id for spec in all_specs}
        if unknown:
            raise ValueError(f"未知数据源 id: {', '.join(sorted(unknown))}")
        selected = [spec for spec in all_specs if spec.id in only]
    else:
        selected = all_specs

    if dry_run:
        return {
            "dry_run": True,
            "sources": [
                {
                    "id": s.id,
                    "repo": s.repo,
                    "branch": s.branch,
                    "domain": s.domain,
                    "subject": s.subject,
                    "sparse_paths": list(s.sparse_paths),
                }
                for s in selected
            ],
        }

    corpus_dir.mkdir(parents=True, exist_ok=True)

    # 按仓库聚合稀疏路径，避免同一个仓库（如 CS-Base）重复克隆。
    grouped: dict[tuple[str, str], list[SourceSpec]] = defaultdict(list)
    skipped_by_source: dict[str, int] = {}

    for spec in selected:
        target_dir = corpus_dir / spec.domain / spec.id
        if keep_existing and target_dir.is_dir() and any(target_dir.rglob("*.md")):
            print(f"[SKIP] {spec.id}: 已存在，保留现有文件")
            continue
        grouped[(spec.repo, spec.branch)].append(spec)

    for (repo, branch), repo_specs in grouped.items():
        merged_paths = sorted({p for s in repo_specs for p in s.sparse_paths})
        with tempfile.TemporaryDirectory(prefix="kb-sync-") as tmp:
            repo_dir = Path(tmp) / "repo"
            print(f"[CLONE] {repo}@{branch} -> {merged_paths}")
            commit = clone_sparse_repo(repo, branch, merged_paths, repo_dir)
            for spec in repo_specs:
                docs, skipped = _process_source(spec, repo_dir, commit, corpus_dir)
                skipped_by_source[spec.id] = skipped
                print(
                    f"[OK] {spec.id} ({spec.subject}): {len(docs)} 篇核心文档, 过滤 {skipped} 篇"
                )

    all_documents: list[dict[str, Any]] = []
    for spec in all_specs:
        all_documents.extend(_scan_existing_source(spec, corpus_dir))

    return write_manifest(corpus_dir, manifest_path, all_documents, skipped_by_source)


def main() -> None:
    """解析命令行参数并运行本地知识库同步。"""
    parser = argparse.ArgumentParser(description="同步并清洗计算机专业本地知识库")
    parser.add_argument(
        "--only",
        type=str,
        default="",
        help="仅同步指定数据源 ID（逗号分隔）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="仅校验 sources.yaml 并打印拉取计划，不写入磁盘",
    )
    parser.add_argument(
        "--keep-existing",
        action="store_true",
        help="跳过已存在且非空的数据源目录",
    )
    parser.add_argument(
        "--sources",
        type=Path,
        default=DEFAULT_SOURCES_PATH,
        help="sources.yaml 路径",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_CORPUS_DIR,
        help="语料输出根目录",
    )
    args = parser.parse_args()

    only_set = {item.strip() for item in args.only.split(",") if item.strip()} or None
    manifest_path = args.output.parent / "manifest.json"
    result = sync_knowledge_base(
        sources_path=args.sources,
        corpus_dir=args.output,
        manifest_path=manifest_path,
        only=only_set,
        dry_run=args.dry_run,
        keep_existing=args.keep_existing,
    )
    if args.dry_run:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        mb = result["total_bytes"] / (1024 * 1024)
        print(
            f"\n同步完成: {result['total_files']} 篇核心文档, "
            f"{result['total_chars']:,} 字符, {mb:.2f} MB -> {args.output}"
        )


if __name__ == "__main__":
    main()
