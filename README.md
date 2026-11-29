# Mentorly · 多智能体个性化学习平台

Mentorly 是一个面向个性化学习场景的全栈 AI 学习平台。前端基于 **Vue 3 + TypeScript + Vite 7** 构建单页应用，后端基于 **FastAPI + SQLModel (SQLAlchemy Async) + MySQL** 提供异步 API，围绕 **AI 辅导对话、多模态资源生成、学习路径规划、题库与错题本、7 维学习者画像、学习评估** 构建完整学习闭环。

> **编排说明**：`TutorAgent` 使用无状态 DeepAgent 与块级增量事件；资源生成按规划和类型任务调度；路径内容直接生成；课件与教学视频各自使用 LangGraph 编排验收与修复。

---

## 目录

- [核心能力](#核心能力)
- [系统架构](#系统架构)
- [技术栈](#技术栈)
- [目录结构](#目录结构)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [核心链路](#核心链路)
- [Agent 运行时](#agent-运行时)
- [API 概览](#api-概览)
- [数据模型](#数据模型)
- [部署说明](#部署说明)
- [常见问题](#常见问题)
- [项目说明](#项目说明)

---

## 核心能力

- **AI 辅导对话 (`chat`)**：基于 `RunState` 全量快照的 SSE 实时流式输出，支持多模态附件（图片视觉理解与 PDF/Word/Excel/CSV/Markdown 文档解析）、强制 Mermaid 图解模式（`diagram_mode`）、PPT 课件生成与教学视频生成（`video_mode`），并实时展示推理与工具调用步骤时间线（含子智能体内部进度）。
- **三层记忆与个性化档案 (`memory` & `profile`)**：融合会话未压缩近期历史、滚动会话摘要块（`ChatSessionSummaryBlock`）、7 类跨会话长期记忆（`ChatLongTermMemory`）、7 维学习者画像以及个性化教学指令档案（`AGENT.md`）与生效辅导策略。
- **多模态资源生成 (`resource`)**：单次任务先规划、再并行生成文档，讲义就绪后即可生成媒体，最终汇总真实交付状态；支持生成课程讲解、思维导图、随堂练习题、代码实操、拓展阅读、可编辑 PPTX 课件与带中文配音字幕的 MP4 动画视频。
- **学习路径规划 (`path`)**：通过 `research → strategist` 两阶段生成课程级阶段与节点（含自动修复与兜底路径），节点内形成「主教程生成 → 5 题闯关测验 → 按需衍生思维导图/代码/PPT/阅读/视频辅助资源」的学习闭环。
- **题库与错题本 (`quiz`)**：覆盖 408 核心科目（数据结构与算法、计算机组成原理、计算机网络、操作系统），支持单选、多选、判断、填空与主观分析题；客观题与精确填空规则判分，主观题支持单题/批量并发 LLM 审阅；答错题目自动归集至错题本并累计错误次数。
- **7 维学习者画像 (`profile`)**：知识层 3 维（知识基础、易错点偏好、知识缺口模式）+ 认知层 4 维（认知风格、学习目标导向、难度耐受度、自纠能力水平），支持 Onboarding 基线采集、事件驱动画像更新与首页能力雷达图。
- **学习评估与看板 (`evaluation`)**：统一采集跨模块学习行为事件（`LearningEvent`）、页面活跃会话时长（`LearningSession`）与每日首次登录活跃（`UserDailyActivity`），按周期生成学习评估报告（`LearningAssessment`）并反哺当前生效辅导策略。
- **课件与视频生产 (`shared/ppt` & `shared/cartoon`)**：`PPTAgent` 基于 PptxGenJS + LibreOffice + Poppler + 视觉模型逐页审查生产可编辑 `.pptx`；`CartoonAgent` 基于 HyperFrames CLI + Edge TTS + 关键帧视觉审查 + `ffprobe` 校验生产 1080p `.mp4` 教学视频。

---

## 系统架构

```mermaid
flowchart LR
    U["浏览器 / Vue 3 SPA"] -->|"REST + SSE (run.state)"| API["FastAPI 后端"]

    API --> AUTH["auth / 认证与用户"]
    API --> CHAT["chat / TutorAgent"]
    API --> RES["resource / 规划与类型任务调度"]
    API --> PATH["path / 路径规划与节点学习"]
    API --> QUIZ["quiz / 题库与错题本"]
    API --> PROFILE["profile / 7 维画像与看板"]
    API --> EVAL["evaluation / 行为采集与评估"]

    CHAT --> DB[("MySQL 8.0+")]
    RES --> DB
    PATH --> DB
    QUIZ --> DB
    PROFILE --> DB
    EVAL --> DB

    CHAT --> LLM["OpenAI 兼容 LLM (Text / Vision)"]
    RES --> LLM
    PATH --> LLM
    QUIZ --> LLM
    PROFILE --> LLM
    EVAL --> LLM

    CHAT --> PPT["PPTAgent (PptxGenJS)"]
    CHAT --> VIDEO["CartoonAgent (HyperFrames + Edge TTS)"]
    RES --> PPT
    RES --> VIDEO
    PATH --> PPT
    PATH --> VIDEO
    PPT --> FS[("本地存储 workplace")]
    VIDEO --> FS
```

- **前端**：Vue 3 SPA，开发环境通过 Vite 将 `/api` 与 `/static` 代理到后端 `127.0.0.1:9999`；Markdown 渲染在独立 Web Worker 中完成语法高亮与公式排版。
- **后端**：FastAPI 单服务，按领域模块化组织（`api.py` → `service.py` → `schemas.py`）；启动时自动建表并收口上次进程遗留的聊天、资源和路径任务；关闭时取消并等待后台生成任务清理。
- **数据与存储**：MySQL 存储全部业务与运行快照数据；用户上传附件、头像、生成的 PPTX/PDF/预览图与 MP4/WebVTT 字幕存储在 `paths.workplace` 配置的本地目录并通过 `/static` 挂载访问。

---

## 技术栈

| 分类 | 选型 |
|------|------|
| **前端核心** | Vue 3.5 (`<script setup lang="ts">`) · TypeScript 5.9 · Vite 7 · Vue Router 4 · Tailwind CSS 4 · PrimeVue 4 · Reka UI |
| **前端渲染与可视化** | Unified / Remark / Rehype (Web Worker) · KaTeX · Shiki · Mermaid 12 · markmap · ECharts 6 · D3 · GSAP · Monaco Editor |
| **后端核心** | Python ≥ 3.13 · FastAPI · SQLModel · SQLAlchemy 2.0 Async · `aiomysql` · Pydantic v2 · Loguru |
| **鉴权与安全** | PyJWT（HS256）· Passlib / bcrypt · 全局 `JWTMiddleware` |
| **Agent 运行时** | DeepAgents · LangGraph · HarnessEventBus / RunTraceCollector · 无状态领域生成入口 |
| **课件与视频** | PptxGenJS · LibreOffice (`soffice`) · Poppler (`pdftoppm`) · HyperFrames CLI · Edge TTS · FFmpeg / `ffprobe` |
| **数据库** | MySQL 8.0+（`server/docker-compose.yml` 提供 MySQL 8.4 容器） |
| **测试与工程化** | `pytest` · `pytest-asyncio` · Vitest · `vue-tsc` · `uv` · `npm` |

---

## 目录结构

```text
.
├── src/                              # Vue 3 + TypeScript 前端源码
│   ├── app/                          # 应用入口 (main.ts)、主布局 (MainLayout.vue)、路由与守卫、学习行为追踪插件
│   ├── components/ui/                # 通用基础 UI 原语 (button / dialog / select / toggle 等)
│   ├── features/                     # 业务域模块
│   │   ├── auth/                     # 登录、注册、Onboarding 首次引导弹窗
│   │   ├── chat/                     # AI 辅导对话 (Tutor.vue, useChatRun.ts, ChatRunStatus, ChatComposer 等)
│   │   ├── dashboard/                # 首页仪表盘视图與聚合接口
│   │   ├── resource/                 # 多模态资源生成向导、实时进度、资源详情与历史
│   │   ├── learning-path/            # 学习路径创建、阶段总览、节点学习工作区、路径历史
│   │   ├── question-bank/            # 题库筛选练习、AI 主观题批改、答题历史、错题本
│   │   ├── profile/                  # 7 维学习者画像、能力雷达、个人资料编辑
│   │   ├── evaluation/               # 学习事件与会话时长上报模型
│   │   └── learning-assessment/      # 学习评估报告与看板可视化页面
│   ├── shared/                       # 跨模块共享基础设施 (Axios 封装、Token 管理、Web Worker Markdown 管线、多模态产物渲染器)
│   └── README.md                     # 前端模块说明文档
├── server/                           # FastAPI 后端工程
│   ├── app/
│   │   ├── auth/                     # 用户注册、登录、JWT 校验、个人资料与头像上传
│   │   ├── chat/                     # TutorAgent、块级增量流、上下文组装、会话与长期记忆、领域工具
│   │   ├── resource/                 # 规划与类型任务调度、7 类资源生成与契约校验
│   │   ├── path/                     # 学习路径两阶段规划、节点教程/测验/辅助资源工作流与 SSE 事件流
│   │   ├── profile/                  # 7 维学习者画像服务、Onboarding 落库、AGENT.md 生成与仪表盘推荐
│   │   ├── quiz/                     # 题库分页检索、客观题判分、主观题单题/批量 LLM 审阅、错题本管理
│   │   ├── evaluation/               # 学习事件/会话记录、事实聚合、周期评估报告生成与辅导策略更新
│   │   ├── shared/                   # 跨模块 Agent 基础设施：ToolRegistry、沙箱工具、SkillLoader、PPTAgent、CartoonAgent
│   │   ├── infra/                    # 数据库连接池、统一 SQLModel 表定义 (models.py)、LLM 客户端封装、日志与种子数据
│   │   ├── middleware/               # 全局 JWT 认证中间件
│   │   ├── config.py                 # YAML 配置加载与路径常量
│   │   ├── exceptions.py             # 全局异常处理
│   │   ├── response.py               # HttpResponse 统一响应信封
│   │   ├── routes.py                 # 路由集中挂载
│   │   └── main.py                   # FastAPI 应用创建与生命周期管理
│   ├── .agents/skills/               # Agent 技能目录 (pptx, docx, pdf, xlsx, hyperframes, media-use, antv 可视化等)
│   ├── tests/                        # 后端单元测试与集成测试 (镜像 app/ 目录结构)
│   ├── config.example.yaml           # 配置文件模板（复制为 config.yaml 使用）
│   ├── docker-compose.yml            # 本地开发 MySQL 8.4 容器编排
│   ├── pyproject.toml                # Python 依赖与 pytest 配置
│   └── README.md                     # 后端模块说明文档
├── public/                           # 静态公共资源
├── package.json                      # 前端与 HyperFrames CLI 依赖
└── vite.config.ts                    # Vite 构建、分包与开发代理配置
```

---

## 快速开始

### 环境要求

| 依赖 | 版本要求 | 用途 |
|------|----------|------|
| Python | ≥ 3.13 | 后端运行时 |
| uv | 最新版 | Python 依赖管理与虚拟环境运行 |
| MySQL | ≥ 8.0 | 业务数据库（`docker compose` 默认提供 8.4） |
| Node.js | ≥ 22 | 前端构建、PptxGenJS 脚本执行与 HyperFrames CLI |
| FFmpeg / `ffprobe` | ≥ 4.0 | 教学视频编码合成与音视频流校验 |
| LibreOffice (`soffice`) + Poppler (`pdftoppm`) | 最新版 | PPTX 转 PDF 与 PNG 逐页视觉审查预览 |
| 中文字体 | 如 Noto Sans CJK / Hiragino Sans GB | 课件与动画视频中文渲染 |
| Ollama + `bge-m3` | 可选 | 本地知识库向量嵌入服务（也可配置云端兼容接口） |

### 1. 启动 MySQL

可使用 `server/docker-compose.yml` 一键启动开发用 MySQL：

```bash
cd server
docker compose up -d mysql
```

或使用本地已有 MySQL 手动创建数据库：

```sql
CREATE DATABASE agent CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_as_cs;
```

> 服务启动时 `init_db()` 会通过 `SQLModel.metadata.create_all` 自动创建缺失表。注意 `create_all` 不会自动修改已有表的列结构，开发期若变更了列类型或约束，请重建数据库后重启服务。

### 2. 配置并启动后端

```bash
cd server
uv sync
cp config.example.yaml config.yaml
# 编辑 config.yaml，填写 database.url、jwt.secret_key、models.text（及可选的 models.vision）
uv run fastapi dev app/main.py --host 127.0.0.1 --port 9999 --reload-dir app
```

- 交互式 API 文档（Swagger UI）：<http://127.0.0.1:9999/docs>
- 生产环境启动命令：
  ```bash
  uv run uvicorn app.main:app --host 0.0.0.0 --port 9999
  ```

### 3. 安装并启动前端

在仓库根目录下执行：

```bash
npm install
npm run dev
```

浏览器访问 <http://localhost:5173>。Vite 默认将 `/api` 与 `/static` 代理至 `http://127.0.0.1:9999`，可通过环境变量覆盖：

```bash
VITE_API_PROXY_TARGET=http://127.0.0.1:9999 npm run dev
```

### 4. 运行测试与类型检查

```bash
# 后端测试
cd server
uv run pytest
uv run pytest tests/chat -q

# 前端单测与生产构建校验（含 vue-tsc 类型检查）
npm run test:run
npm run build
```

---

## 配置说明

后端唯一权威配置源为 `server/config.yaml`（不使用 `.env`）。完整配置模板参见 [server/config.example.yaml](file:///Users/apple/Code/Python/software/server/config.example.yaml)。

| 配置键 | 必填 | 默认值 / 说明 |
|--------|:----:|---------------|
| `app.host` / `app.port` | 否 | 默认 `"127.0.0.1"` / `9999` |
| `database.url` | **是** | MySQL 异步连接串，必须以 `mysql+aiomysql://` 开头 |
| `database.pool_size` / `max_overflow` / `pool_recycle` | 否 | 连接池参数，默认 `20` / `30` / `1800` |
| `jwt.secret_key` | **是** | JWT 签名密钥（建议 ≥ 32 位随机字符） |
| `jwt.algorithm` / `jwt.expire_days` | 否 | 默认 `"HS256"` / `7` 天 |
| `models.text` | **是** | 文本主模型配置：`base_url`、`api_key`、`model_name`、`timeout`（默认 300s）、`max_retries` |
| `models.vision` | 否 | 视觉模型配置：用于 `view_image` 图片理解及 PPT/视频逐帧视觉审查 |
| `paths.workplace` / `logs` | 否 | 本地工作区与日志持久化目录（默认位于 `./storage/*`） |
| `memory.compress_min_messages` / `compress_min_tokens` | 否 | 触发会话摘要压缩的消息数 / Token 阈值，默认 `16` / `4000` |
| `memory.compress_keep_recent_messages` / `summary_context_blocks` | 否 | 压缩时保留的近期消息数（默认 `4`）与加载进上下文的摘要块数（默认 `3`） |
| `memory.update_min_messages` / `update_min_tokens` / `ltm_min_confidence` | 否 | 长期记忆更新阈值（默认 `12` 条 / `6000` Token）与最低写入置信度（`0.75`） |
| `chat.max_upload_files` / `max_file_content_chars` / `history_limit` | 否 | 单轮最大附件数（`12`）、文档解析最大字符数（`15000`）、上下文历史加载条数（`20`） |
| `paths_config.quiz_size` / `pass_score` | 否 | 学习路径节点测验题数（默认 `5`）与通过分数线（默认 `3`） |

---

## 核心链路

### 1. AI 辅导对话 (`server/app/chat/`)

```text
POST /api/v1/ai/chat/stream
  → prepare_chat_turn：校验附件和会话归属，行锁检查活跃运行，登记用户消息与 ChatRun
  → stream_chat_turn：请求级队列与 RunTraceCollector，按需预压缩早期历史
  → prepare_harness：并行加载历史、摘要、长期记忆目录、辅导策略与附件索引，装配工具和技能
  → run_tutor_agent：无状态 DeepAgent 最多 8 次推理，领域工具执行并广播 block.start / delta / end
  → save_run_result：提交有序模型/工具消息链与本轮块、来源、产物和终态
  → 按需整合会话摘要与长期记忆，首轮标题和学习事件在后台记录
```

当前对话通过 `POST /api/v1/conversations/{id}/runs` 创建独立后台运行，SSE 仅订阅持久事件并通过 `after` 游标补发。断开连接不取消任务；停止操作调用显式取消接口。通用 Bash 支持长任务、完整日志与进程组清理，文档、视频、图解共享执行链路。最新接口与限制见 [后端运行说明](server/README.md#通用-agent-运行与产物生成)。

### 2. 多模态资源生成 (`server/app/resource/`)

```text
POST /api/v1/ai/resources
  → 冻结请求快照并创建 GeneratedResource 与去重后的 AgentRun 记录
  → planning：生成 ExecutionPlan；规划失败时使用覆盖全部已选类型的默认大纲
  → 文档任务并行：content / mindmap / quiz / code / reading，每项单独校验并提交
  → 媒体任务：content 结束即启动 ppt / cartoon；讲义失败时使用大纲，不阻塞其他资源
  → finalize：按实际产物汇总 completed / partial / failed，原子提交总终态与事件
```

| Agent ID | 名称 | 类型 | 产物格式 | 超时时间 | 说明 |
|----------|------|------|----------|----------|------|
| `content` | 课程内容 | `base` | `markdown` | 600s | 体系化课程精讲文档 |
| `mindmap` | 思维导图 | `base` | `markdown` | 600s | 知识结构思维导图（前端 markmap 渲染） |
| `quiz` | 练习题 | `base` | `json` | 600s | 校验题型、选项和答案一致性的随堂习题 |
| `code` | 代码示例 | `base` | `markdown` | 600s | 可运行代码实操案例与注释说明 |
| `reading` | 拓展阅读 | `base` | `json` | 600s | 分层次的延伸阅读与资料推荐 |
| `ppt` | PPT 文稿 | `aggregation` | `pptx` | 1800s | 消费基础 Agent 素材，调用 `PPTAgent` 生成可编辑课件 |
| `cartoon` | 动画讲解 | `aggregation` | `mp4` | 1800s | 消费基础 Agent 素材，调用 `CartoonAgent` 生成配音字幕视频 |

- 可选择任意已支持的资源类型；重复选择会去重。单独生成 PPT 或动画时使用规划大纲作为素材，不强制同时生成其他资源。
- 所有进度事件先写入 `generated_resource_run_events` 表分配递增 `sequence` 序号，再推送至内存队列；SSE 端点支持 `after_sequence` 与 `Last-Event-ID` 断线续传。

### 3. 学习路径规划与节点学习 (`server/app/path/`)

```text
POST /api/v1/ai/path-plan
  → 直接生成结构化学习计划 + repair_plan 结构对齐修复（异常时使用 build_fallback_plan）
  → 生成阶段与 PathNode（初始首节点 available，其余 locked）
  → 节点学习工作流：
      1. 教程阶段：使用路径目标、节点主题与画像生成主教程 (PathNodeTutorial)，标记节点为 in_progress
      2. questions 阶段：基于当前教程生成 5 道单选题 (PathNodeQuestion)
      3. quiz 阶段：提交作答并自动判分（答错题自动同步至错题本 WrongQuestion）；
         得分 ≥ 3/5 标记节点 completed（否则 completed_with_gaps），自动解锁后续节点并更新路径总进度
      4. 节点辅助资源：按需异步生成绑定该节点的 mindmap / code / ppt / reading / cartoon 资源 (PathNodeResource)
```

> **架构隔离约束**：独立资源生成（`generated_resources`）与学习路径节点资源（`path_node_resources`）复用底层生成能力，但拥有各自独立的 API 路由、持久化表结构与前端详情视图，互不混用。

### 4. 题库、画像与学习评估

- **题库与错题本 (`server/app/quiz/`)**：支持按科目、题型、难度、关键词分页检索题目；`POST /quiz/review` 与 `POST /quiz/review/batch` 提供主观题单题与并发池批量 AI 批改（填空题精确匹配时规则短路免调模型）；`POST /quiz/submit` 记录答题历史并自动维护错题本。
- **7 维学习者画像 (`server/app/profile/`)**：聚合用户基础学情（学校、专业、年级、目标、选修课程）与 7 个能力维度（文字描述 + 支撑证据 + 0–100 得分），生成每用户专属的 `AGENT.md` 教学档案，并为首页提供冷启动感知的下一步学习推荐、能力雷达图与动态加权快捷入口。
- **学习评估 (`server/app/evaluation/`)**：汇总统计窗口（默认 7 天）内的活跃天数、每日学习时长、模块分布、练习正确率与路径完成率，异步调用 LLM 产出评估报告并更新 `UserProfile.guidance_strategy`（结论、推荐单次时长、辅导风格、重点主题），在下一轮 AI 辅导对话中自动生效。

---

## Agent 运行时

| 入口 | 编排与职责 | 产物 |
|---|---|---|
| `chat/service.py` → `chat/harness.py` → `chat/agent.py` | 服务层负责历史与持久化，Harness 装配模型、技能和工具，Agent 执行无状态推理；工具进度按调用上下文归属 | 回答、图解、课件与视频引用 |
| `resource/agent.py` | planning 生成大纲；基础文档并行；讲义结束后即可启动媒体，不等待慢测验；每项独立提交产物，最后原子提交总终态与事件 | 独立学习资源包 |
| `path/planner.py` / `path/workflows.py` / `path/service.py` | 只有路径规划由 `planner.py` 直连模型；教程、节点测验与辅助资源统一调用 `resource/agent/` 的独立智能体，产物单独存入路径域 | 路径节点及其资源 |
| `shared/ppt/` | 结构化课件 → 固定 PptxGenJS 脚本 → OOXML/PDF/逐页图片 → 视觉验收，最多修订两次 | 可编辑 PPTX、PDF、PNG |
| `shared/cartoon/` | 直接生成分镜 → 校验 → 并发配音与字幕 → 直接生成单文件 HTML → 静态/视觉验收 → 渲染与音画核验 | 有声 MP4、HTML、WebVTT |

普通文档由模型返回内容，服务端校验并写入每次调用的独立目录；只有代码资源使用文件工具与固定的 `run_code(file_path, language)` 运行 Python/JavaScript 脚本。代码运行次数受限，失败未修复时不交付成功。测验校验题型与答案；阅读清单必须使用本轮真实检索结果中的链接，需要配置 `agent.tavily`。

聊天提供文档读取、图片识别、画像、记忆、课件和视频等领域工具，以及 DeepAgents 的工作区文件工具。模型工厂关闭默认通用 `task` 子代理和任意 `execute` 工具，避免领域编排之外的隐藏委派。文本资源并发上限为 3，媒体制作并发上限为 2；这些限制在单个应用事件循环内生效。

资源状态、产物与运行事件由数据库保存。SSE 在线通知只负责唤醒查询，断线、队列拥塞或通知丢失后按事件序号补发。路径事件仍使用进程内频道，部署使用单个应用进程；当前实现不提供跨进程任务恢复或多 worker 调度。生成任务中断后保留已经提交的资源，未完成项收口为失败或中断，避免永久显示生成中。

运行依赖和配置见 [后端运行说明](server/README.md#教学-ppt-和视频生成环境)。

---

## API 概览

所有业务接口统一返回 `HttpResponse` 信封格式：`{ "code": 200, "message": "...", "data": ... }`。

| 路由前缀 | 所属模块 | 核心端点 |
|----------|----------|----------|
| `/api/v1/users` | `auth` | `POST ""`（注册）、`POST /auth`（登录）、`POST /auth/logout`、`GET /auth/status`、`GET/PATCH /me`、`POST /me/avatar` |
| `/api/v1` | `chat` | `POST /conversations/{id}/runs`、`GET /runs/{id}`、`GET /runs/{id}/events`（SSE）、`POST /runs/{id}/cancel`、`GET /executions/{id}/logs`、会话、消息、附件与工作区接口 |
| `/api/v1/ai/resources` | `resource` | `POST ""`（创建生成任务）、`GET ""`（列表）、`GET /{id}`（详情）、`GET /{id}/status`、`GET /{id}/events`（SSE） |
| `/api/v1/ai/path-plan` | `path` | `POST ""`（创建路径）、`GET /{id}/runs/{run_id}/events`（SSE）、`GET /latest`、`GET /history`、`GET /{id}`、`GET /nodes/{id}/workspace`、`POST /nodes/{id}/start-learning`、`POST /nodes/{id}/tutorial`、`GET/POST /nodes/{id}/questions`、`POST /nodes/{id}/quiz-submit`、`POST /nodes/{id}/resources/{type}`、`POST /{id}/events`、`GET /{id}/evaluation` |
| `/api/v1/ai/profile` | `profile` | `GET/PATCH /profile`、`GET/PATCH /profile/onboarding`、`GET /schools/search` |
| `/api/v1/ai/quiz` & `/wrong` | `quiz` | `GET /quiz`、`POST /quiz/review`、`POST /quiz/review/batch`、`GET /quiz/history`、`POST /quiz/submit`、`GET /wrong`、`POST /wrong/{id}/archive`、`DELETE /wrong/{id}` |
| `/api/v1/ai/evaluation` | `evaluation` | `POST /events`、`POST /sessions`、`POST /assessments`、`GET /assessments/latest`、`GET /assessments`、`GET /assessments/{id}`、`GET /dashboard`、`GET /assessments/{id}/dashboard` |
| `/api/v1/ai/dashboard` | `path` / `profile` / `resource` | `GET /continue-learning`、`GET /recent-resources`、`GET /recommendation`、`GET /profile-radar`、`GET /quick-actions` |

---

## 数据模型

数据库共注册 **26 张表**，集中定义于 [`server/app/infra/models.py`](file:///Users/apple/Code/Python/software/server/app/infra/models.py)：

| 业务域 | 数据表 |
|--------|--------|
| **用户与基础数据** | `users`、`user_daily_activities`、`schools` |
| **AI 辅导与执行** | `conversations`、`messages`、`agent_runs`、`run_events`、`command_executions` |
| **会话摘要与长期记忆** | `chat_session_summary_blocks`、`chat_long_term_memories` |
| **学习者画像** | `user_profiles`、`user_profile_dimensions` |
| **多模态资源生成** | `generated_resources`、`generated_resource_items`、`generated_resource_agent_runs`、`generated_resource_run_events` |
| **学习路径与节点工作区** | `learning_paths`、`path_nodes`、`path_node_tutorials`、`path_node_questions`、`path_node_resources` |
| **题库与错题本** | `quiz_questions`、`quiz_answer_history`、`wrong_questions` |
| **学习评估与行为事件** | `learning_events`、`learning_sessions`、`learning_assessments` |

---

## 部署说明

1. **前端构建与托管**：执行 `npm run build` 生成 `dist/` 静态产物，由 Nginx 托管，并将 `/api` 与 `/static` 反向代理至后端 FastAPI 服务。
2. **SSE 反向代理配置**：Nginx 代理 `/api/v1/ai/chat/runs/`、`/api/v1/ai/resources/` 与 `/api/v1/ai/path-plan/` 的 SSE 端点时，需配置 `proxy_buffering off;`、`proxy_cache off;` 与充足的 `proxy_read_timeout`（建议 `3600s`）。
3. **进程模型说明**：当前聊天运行态注册表（`_active_runs`）与路径规划事件通道保存在单进程内存中。生产部署建议使用单 Worker（`uvicorn app.main:app --workers 1`），若需多 Worker 水平扩展，需将进程内通知机制替换为 Redis Pub/Sub。
4. **系统级渲染工具链**：如需在生产环境启用 PPT 与教学视频生成，部署宿主机或容器镜像需安装 Node.js ≥ 22、LibreOffice (`soffice`)、Poppler (`pdftoppm`)、FFmpeg / `ffprobe` 及中文字体，并确保仓库根目录已执行 `npm ci`（供 `node_modules/.bin/hyperframes` 与 `pptxgenjs` 调用）。详见 [server/.agents/skills/README.md](file:///Users/apple/Code/Python/software/server/.agents/skills/README.md)。

---

## 常见问题

| 现象 | 排查与解决方向 |
|------|----------------|
| 启动报错 `database.url` 为空 | 检查 `server/config.yaml` 是否存在且已配置 `mysql+aiomysql://` 连接串 |
| 数据库报错列不存在或表结构不匹配 | `SQLModel.metadata.create_all` 不会自动迁移旧表；开发环境下请删除并重建 `agent` 数据库后重启后端 |
| 知识库检索未生效 | 确认 `config.yaml` 中 `knowledge.enabled: true`，嵌入服务可访问，并已执行 `uv run python -m app.rag.build` |
| PPT 生成失败或中文乱码 | 确认 `soffice`、`pdftoppm` 及中文字体已安装并在 `PATH` 中；macOS Headless 环境可参考 `server/.agents/skills/README.md` 字体说明 |
| 教学视频生成失败 | 确认根目录已运行 `npm ci` 安装 `hyperframes`，且 Node.js ≥ 22、`ffmpeg`、`ffprobe` 可用 |
| `pytest` 报 `httpx.InvalidURL: Invalid port ':1]'` | 本机环境变量 `NO_PROXY` / `no_proxy` 含 `[::1]` 等格式时触发，执行 `unset NO_PROXY no_proxy` 后重跑测试 |

---

## 项目说明

- **前端详细文档**：[src/README.md](file:///Users/apple/Code/Python/software/src/README.md)
- **后端详细文档**：[server/README.md](file:///Users/apple/Code/Python/software/server/README.md)
- **Agent 技能与多媒体运行时说明**：[server/.agents/skills/README.md](file:///Users/apple/Code/Python/software/server/.agents/skills/README.md)
