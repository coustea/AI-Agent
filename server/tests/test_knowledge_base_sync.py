"""本地知识库配置加载、清单校验与文本清洗单元测试。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import yaml

from app.core.config import SERVER_DIR, load_settings
from knowledge_base.sync import (
    DEFAULT_SOURCES_PATH,
    clean_markdown,
    convert_asciidoc_to_markdown,
    extract_title,
    load_sources,
    render_with_frontmatter,
)


def test_settings_resolves_knowledge_base_dir() -> None:
    """确认 AppSettings 正确解析 knowledge_base_dir 路径。"""
    loaded = load_settings()
    assert loaded.knowledge_base_dir == (SERVER_DIR / "knowledge_base").resolve()


def test_sources_yaml_schema_and_unique_ids() -> None:
    """确认默认 sources.yaml 结构完整且数据源 ID 唯一。"""
    specs = load_sources(DEFAULT_SOURCES_PATH)
    assert len(specs) == 14
    ids = [spec.id for spec in specs]
    assert len(ids) == len(set(ids))
    assert all(spec.domain.startswith(("01_", "02_", "03_", "04_", "05_", "06_")) for spec in specs)


def test_clean_markdown_strips_noise_and_preserves_code_and_math() -> None:
    """验证清洗器移除引流与 HTML 噪音，同时完整保留代码块和 LaTeX 公式。"""
    raw = """---
title: 旧元数据
---

# TCP 三次握手

<!-- 隐藏注释 -->
<div align="center">
<img src="banner.png" />
</div>

[![Star](https://img.shields.io/github/stars/demo/repo)](https://github.com/demo/repo)

关注公众号「代码随想」免费领取面试资料！

TCP（Transmission Control Protocol）是一种面向连接的、可靠的、基于字节流的传输层通信协议。建立连接需要三次握手，以确保双方的发送和接收能力均正常，并同步初始序列号 ISN。

```html
<div class="keep-inside-code">
  <!-- 代码块中的注释与 HTML 必须保留 -->
  <span>公众号示例字符串不该误删</span>
</div>
```

$$
RTT_{new} = (1 - \\alpha) \\cdot RTT_{old} + \\alpha \\cdot RTT_{sample}
$$

![握手流程图](./images/handshake.png)

## 常见状态变迁

客户端依次经历 `CLOSED -> SYN_SENT -> ESTABLISHED`，服务端经历 `LISTEN -> SYN_RCVD -> ESTABLISHED`。按 <kbd>Ctrl</kbd>+<kbd>C</kbd> 可中断抓包。

## 关注作者

***哈喽，我是小林，就爱图解计算机基础，如果觉得文章对你有帮助，欢迎微信搜索「小林 coding」，关注后，回复「网络」再送你图解网络 PDF***

[image-01]: data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAAB

---
"""
    cleaned = clean_markdown(raw, min_body_chars=80)
    assert cleaned is not None
    assert "旧元数据" not in cleaned
    assert "隐藏注释" not in cleaned
    assert "img.shields.io" not in cleaned
    assert "免费领取面试资料" not in cleaned
    assert "知识星球" not in cleaned
    assert "关注作者" not in cleaned
    assert "微信搜索" not in cleaned
    assert "data:image/" not in cleaned
    assert not cleaned.endswith("---")
    assert "handshake.png" not in cleaned
    assert '<div class="keep-inside-code">' in cleaned
    assert "<!-- 代码块中的注释与 HTML 必须保留 -->" in cleaned
    assert "RTT_{new}" in cleaned
    assert "Ctrl+C" in cleaned


def test_clean_markdown_drops_stub_page() -> None:
    """验证正文有效字符不足阈值的空壳导航页会被丢弃。"""
    stub = """# 目录索引

- [第一章](./ch1.md)
- [第二章](./ch2.md)
"""
    assert clean_markdown(stub, min_body_chars=150) is None


def test_convert_asciidoc_to_markdown() -> None:
    """验证 Pro Git AsciiDoc 标题、代码块与指令转换。"""
    adoc = """[[_git_basics]]
== Git 基础

:toc:
include::sections/intro.asc[]

在终端中运行以下命令初始化仓库，使用 `+git init+` 创建版本库，详见 https://git-scm.com[Git 官网]。

[source,console]
----
$ git init
Initialized empty Git repository
----

.图 1. 工作区状态
image::images/areas.png[]

[NOTE]
====
不要随意重写已推送的公共提交历史。
====
"""
    md = convert_asciidoc_to_markdown(adoc)
    assert "## Git 基础" in md
    assert "include::" not in md
    assert "image::" not in md
    assert "图 1." not in md
    assert "[[_git_basics]]" not in md
    assert "```console\n$ git init\nInitialized empty Git repository\n```" in md
    assert "`git init`" in md
    assert "[Git 官网](https://git-scm.com)" in md
    assert "> **NOTE**:" in md


def test_render_with_frontmatter_and_extract_title() -> None:
    """验证标题提取与 Frontmatter 序列化后内容摘要一致。"""
    body = "# 虚拟内存与分页机制\n\n操作系统通过页表将虚拟地址映射到物理页框，实现进程隔离与按需调页。"
    title = extract_title(body, "fallback")
    assert title == "虚拟内存与分页机制"
    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    rendered = render_with_frontmatter({"doc_id": "02_cs_core/os/vm", "title": title, "content_sha256": sha}, body)
    fm_block = rendered.split("---\n", 2)[1]
    parsed = yaml.safe_load(fm_block)
    assert parsed["title"] == "虚拟内存与分页机制"
    assert parsed["content_sha256"] == sha
    assert rendered.endswith(body + "\n")
