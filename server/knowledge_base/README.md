# Mentorly 计算机专业本地知识库

本目录存放面向计算机专业学生的本地结构化知识库语料及同步工具，供下一阶段 RAG 模块进行分块、混合索引（向量 + 词法）与 Agent 知识检索。

## 目录结构

```text
knowledge_base/
├── README.md        # [Git 追踪] 目录规范与同步指南
├── sources.yaml     # [Git 追踪] 声明式数据源清单与排除规则
├── sync.py          # [Git 追踪] 稀疏浅克隆、核心内容清洗与清单生成脚本
├── manifest.json    # [Git 忽略] 文档统计与文件级 SHA256 清单
├── corpus/          # [Git 忽略] 清洗后的纯 Markdown 核心语料（按 6 大知识域划分）
└── index/           # [Git 忽略] 预留给后续 RAG 向量与全文索引
```

## 六大知识域

| 目录 | 涵盖学科 | 数据源 | 协议 |
| :--- | :--- | :--- | :--- |
| `01_dsa` | 数据结构与算法 | `krahets/hello-algo` | CC-BY-NC-SA-4.0 |
| `02_cs_core` | 操作系统、计算机网络、计算机组成原理 | `xiaolincoder/CS-Base`, `Didnelpsun/CS408` | Community / NonCommercial |
| `03_database_and_sysdesign` | 数据库（MySQL/Redis）、分布式架构、系统设计 | `xiaolincoder/CS-Base`, `Snailclimb/JavaGuide`, `donnemartin/system-design-primer` | Community / Apache-2.0 / CC-BY-4.0 |
| `04_languages_and_tools` | C++、Python、Linux 命令、Git | `changkun/modern-cpp-tutorial`, `jackfrued/Python-100-Days`, `jaywcjlove/linux-command`, `progit/progit2-zh` | MIT / Community / CC-BY-NC-SA-3.0 |
| `05_ai_and_ml` | 机器学习数学推导、LLM/NLP/RAG 原理 | `datawhalechina/pumpkin-book`, `datawhalechina/happy-llm` | CC-BY-NC-SA-4.0 |
| `06_curriculum_and_roadmap` | 计算机专业课程体系与学习路线 | `PKUFlyingPig/cs-self-learning` | MIT |

## 常用同步命令

在 `server/` 目录下执行：

```bash
# 1. 仅校验配置与查看拉取计划（不写磁盘）
uv run python knowledge_base/sync.py --dry-run

# 2. 全量同步并清洗落盘全部数据源
uv run python knowledge_base/sync.py

# 3. 仅更新指定数据源（多个 ID 逗号分隔）
uv run python knowledge_base/sync.py --only hello-algo,cs-base-os

# 4. 断点续拉（跳过本地已存在的数据源目录）
uv run python knowledge_base/sync.py --keep-existing
```

## 清洗原则

1. **只保留核心知识点**：自动跳过 `README.md`、前言/序言/致谢/面经/书单/学习路线广告、图片与二进制附件、英文重复文档以及空壳索引页。
2. **保护代码与公式**：在隔离代码块（```` ``` ```` / `~~~`）与 LaTeX 显示公式块（`$$...$$`）的前提下清理 HTML 排版标签、静态站指令与公众号/知识星球引流段落。
3. **标准化元数据**：每篇落盘 `.md` 顶部均注入统一 YAML Frontmatter（`doc_id`、`title`、`domain`、`subject`、`source_id`、`source_repo`、`source_path`、`commit`、`license`、`content_sha256`）。

## 扩展自定义资料

如需加入校内课件或个人整理笔记，可直接将清洗后的 `.md` 文件放入 `corpus/07_custom/<topic>/`（同样在 `.gitignore` 中被忽略，不污染代码库）。
