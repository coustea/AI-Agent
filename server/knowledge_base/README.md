# Mentorly 计算机专业本地知识库

本目录存放公共知识库的本地语料与来源清单。运行时不会联网同步外部仓库，个人知识库也不依赖此目录。

## 目录结构

```text
knowledge_base/
├── README.md        # [Git 追踪] 本地语料的组织与索引说明
├── sources.yaml     # [Git 追踪] 数据来源、许可协议与排除规则记录
├── manifest.json    # [Git 忽略] 文档列表、来源 commit 与正文 SHA-256 记录
└── corpus/          # [Git 忽略] 清洗后的 Markdown 正文
```

## 导入与检索

在 `server/config.yaml` 的 `rag.api_key` 中填写 OpenCode Go 访问凭据。准备好本地清单和语料后，在 `server/` 运行：

```sh
uv run python -m app.rag.ingest
```

导入命令按标题切分正文，分批调用 OpenCode Go，向 Chroma 写入原文、向量和来源。更新公共语料后重新执行，成功完成时移除已从清单删除的片段。索引持久化在 `paths.workspace` 下的 `rag.directory`，服务与导入命令使用同一份 `config.yaml`。当前默认嵌入模型为 OpenCode Go 的 `qwen3-embedding-8b`（4096 维，32K 上下文）；更换嵌入模型时请使用新的索引目录，重新导入公共和个人文档。

个人资料在知识库界面上传时入库。Tutor 与 Explorer 调用 `search_knowledge` 按余弦相似度返回原文，个人资料只对上传用户可见。

## 知识域与来源

| 目录 | 涵盖学科 | 主要数据源 |
| :--- | :--- | :--- |
| `01_dsa` | 数据结构与算法 | `krahets/hello-algo` |
| `02_cs_core` | 操作系统、计算机网络、计算机组成原理 | `xiaolincoder/CS-Base`, `Didnelpsun/CS408` |
| `03_database_and_sysdesign` | 数据库、分布式架构与系统设计 | `xiaolincoder/CS-Base`, `Snailclimb/JavaGuide`, `donnemartin/system-design-primer` |
| `04_languages_and_tools` | C++、Python、Linux 命令与 Git | `changkun/modern-cpp-tutorial`, `jackfrued/Python-100-Days`, `jaywcjlove/linux-command`, `progit/progit2-zh` |
| `05_ai_and_ml` | 机器学习数学推导、LLM/NLP/RAG 原理 | `datawhalechina/pumpkin-book`, `datawhalechina/happy-llm` |
| `06_curriculum_and_roadmap` | 计算机专业课程体系与学习路线 | `PKUFlyingPig/cs-self-learning` |

具体仓库、许可协议与排除规则见 [sources.yaml](sources.yaml)。使用和分发语料时请遵守各资料源的许可条款。每篇正文顶部保留 YAML Frontmatter（`doc_id`、`title`、`domain`、`subject`、`source_id`、`source_repo`、`source_path`、`commit`、`license`、`content_sha256`），供引用回溯使用。
