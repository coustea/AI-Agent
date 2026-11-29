# Mentorly 后端服务 (`server/`)

Mentorly 后端基于 **Python 3.13+ · FastAPI · SQLModel (SQLAlchemy 2.0 Async) · MySQL (`aiomysql`)** 构建，提供用户认证、AI 辅导对话、多模态资源生成、学习路径规划、题库与错题本、7 维学习者画像、学习评估与混合检索知识库（RAG）服务。

> **架构设计原则**：
> 1. **Agent 运行时**：`TutorAgent` 采用无状态 DeepAgent 与块级增量事件；资源使用 `asyncio.TaskGroup` 调度，路径内容直接生成，课件与视频各自通过 LangGraph 编排验收和有限修复。
> 2. **清晰分层与单事务持久化**：每个业务模块遵循 `api.py`（HTTP/SSE 路由）→ `service.py`（业务编排与事务落库）→ `schemas.py`（Pydantic 契约）。
> 3. **领域边界隔离**：`resource`（独立资源生成）与 `path`（学习路径节点资源）复用 `shared` 中的底层 Agent 与工具基础设施，但拥有完全独立的数据表、API 与生命周期管理。

完整项目概览与前端说明请参见 [根目录 README](../README.md) 与 [前端 README](../src/README.md)。

---

## 技术栈

| 类别 | 技术选型 |
|------|----------|
| **Web 框架与 ORM** | FastAPI · SQLModel · SQLAlchemy 2.0 Async · Pydantic v2 |
| **数据库与驱动** | MySQL 8.0+ · `aiomysql`（测试环境支持 `aiosqlite`） |
| **鉴权与安全** | PyJWT（HS256）· Passlib (`bcrypt`) · 全局 `JWTMiddleware` |
| **大模型接入** | LangChain ChatOpenAI（由 `infra/llm.py` 读取文本和视觉模型配置） |
| **Agent 核心** | DeepAgents · LangGraph · ChatHarness · HarnessEventBus / RunTraceCollector · run_subagent |
| **课件与视频生产** | PptxGenJS · LibreOffice (`soffice`) · Poppler (`pdftoppm`) · HyperFrames CLI · Edge TTS · FFmpeg / `ffprobe` · LangGraph |
| **测试工具** | `pytest` · `pytest-asyncio` |

---

## 目录结构

```text
server/
├── app/
│   ├── auth/                 # 用户注册、登录、JWT 鉴权、个人资料更新、头像上传
│   ├── chat/                 # AI 辅导对话模块
│   │   ├── api.py            # HTTP 与 SSE 路由 (/api/v1/ai/chat/*)
│   │   ├── service.py        # prepare_chat_turn / stream_chat_turn / save_run_result / 会话与历史管理
│   │   ├── harness.py        # 历史、记忆、策略、附件与技能装配；调用级子任务进度
│   │   ├── agent.py          # run_tutor_agent 无状态 ReAct 循环，返回 AgentResult(answer, new_messages)
│   │   ├── hooks.py          # HarnessEventBus、RunTraceCollector 与工具/产物/来源呈现
│   │   ├── memory.py         # 会话摘要压缩与 5 类数据库长期记忆整合
│   │   ├── tools.py          # 画像、记忆、文档、图像、PPT/视频与可选搜索工具装配
│   │   ├── files.py          # 上传附件存储、路径越界防护与 PDF/Docx/Excel/CSV/文本解析
│   │   ├── schemas.py        # ChatRequest / AgentInput / RunState / AgentBlock / AgentEvent 等契约
│   │   └── prompts/          # tutor_agent.md / compression.md / ltm_update.md
│   ├── resource/             # 独立多模态资源生成模块
│   │   ├── api.py            # 资源任务创建、状态查询、断点续传 SSE、资源列表与详情
│   │   ├── agent.py          # 大纲、文档与媒体调度；独立目录；类型校验；中断收口
│   │   ├── event.py          # 数据库序号持久化的 ResourceEvents SSE 广播通道
│   │   ├── service.py        # 资源任务、AgentRun 与事件持久化服务
│   │   ├── schemas.py        # ResourceGenerationRequest / ExecutionPlan / TaskNode / AgentResult / Quiz/Reading 内容契约
│   │   └── prompts/          # planning 与基础资源的内容生成规范
│   ├── path/                 # 学习路径规划与节点学习模块
│   │   ├── api.py            # 路径创建、节点工作区、教程/测验/节点资源接口
│   │   ├── errors.py         # PathError 领域异常与统一错误信封映射
│   │   ├── planner.py        # 唯一的模型直连点：阶段与节点结构生成
│   │   ├── repository.py     # 归属校验、状态守卫与节点维度查询
│   │   ├── workflows.py      # 教程与节点测验：调用资源域智能体并落库
│   │   ├── resources.py      # 节点辅助资源：按类型调度资源域智能体
│   │   ├── service.py        # 用例编排：路径、工作区、测验提交、评估与后台任务
│   │   └── prompts/          # 仅保留 planner_system.md
│   ├── profile/              # 7 维学习者画像模块 (Onboarding、维度推理评分、AGENT.md 生成、首页推荐与雷达图)
│   ├── quiz/                 # 408 题库检索、客观题提交判分、主观题单题/批量 AI 审阅、错题本管理
│   ├── evaluation/           # 学习行为事件、页面会话时长、7 天窗口事实聚合、评估报告与辅导策略更新
│   ├── shared/               # 跨模块 Agent 共享底座
│   │   ├── tools.py          # 文件路径防护与图像工具
│   │   ├── media.py          # 媒体命令执行、视觉验收和进度回调
│   │   ├── ppt/              # 课件：agent.py 入口、nodes.py 状态与图、prompts/、render.cjs
│   │   └── cartoon/          # 教学视频：agent.py 入口与媒体操作、graph.py 编排、nodes.py 状态与节点、prompts/
│   ├── infra/                # 数据库连接 (database.py)、26 张表定义 (models.py)、LLM 客户端 (llm.py)、日志与种子数据
│   ├── middleware/           # JWTMiddleware
│   ├── config.py             # config.yaml 解析与路径辅助函数
│   ├── response.py           # HttpResponse 统一 JSON 响应封装
│   ├── routes.py             # 路由集中注册
│   └── main.py               # FastAPI 应用入口与 lifespan 生命周期
├── skills/                   # Agent 技能包 (pptx / hyperframes / hyperframes-cli / hyperframes-registry / media-use)
├── tests/                    # pytest 测试套件 (按业务模块划分)
├── config.example.yaml       # 配置文件模板
├── docker-compose.yml        # 本地开发 MySQL 8.4 容器配置
└── pyproject.toml            # 项目依赖与 pytest 配置
```

---

## 快速启动

```bash
cd server

# 1. 同步 Python 依赖（需 Python >= 3.13）
uv sync

# 2. 复制并编辑配置文件
cp config.example.yaml config.yaml
# 必填项：database.url、jwt.secret_key、models.text

# 3. 启动 MySQL（可选用内置 docker compose）
docker compose up -d mysql

# 4. 启动开发服务器（端口 9999）
uv run fastapi dev app/main.py --host 127.0.0.1 --port 9999 --reload-dir app
```

### 通用 Agent 运行与产物生成

文档、课件、图解和视频均由同一个 Agent 按需加载技能，通过文件工具与 `execute` 完成，不提供专用视频执行服务。技能目录只读，工具安装、硬件探测、渲染参数和产物检查由 Agent 依据实际环境决定。

- `POST /api/v1/conversations/{id}/runs` 返回 `202` 和运行标识；传 `content` 启动提问，省略 `content` 重新生成最后一轮。
- `GET /api/v1/conversations/{id}/runs/latest` 恢复最近任务；`GET /api/v1/runs/{id}` 查询状态。
- `GET /api/v1/runs/{id}/events?after=cursor` 订阅并补发持久事件。关闭页面或断开连接不会停止任务；前端依据每帧 `cursor` 去重。
- `POST /api/v1/runs/{id}/cancel` 显式停止，并等待进程组清理和结果保存。
- `GET /api/v1/executions/{id}/logs?offset=字节位置` 读取最多 64 KiB 的日志；返回下一次读取位置。完整日志保存在会话 `.executions/`，模型仅接收有界摘要。

`chat.shell_timeout` 默认 7200 秒，`chat.run_timeout` 默认 14400 秒；模型请求使用独立的模型超时配置。一次 Bash 调用异步等待最终结果，等待期间不会调用模型轮询。前端记录连接恢复游标，刷新后通过最近运行重建展示。

部署使用单个应用进程。正常停止和优雅关闭会清理进程组；服务重启将遗留记录标记为 `interrupted`，不自动重放命令。不提供跨重启续跑、分布式调度或服务被强制杀死后的孤儿进程回收。中断后应先检查文件与日志，再继续任务。

真实执行数据、验证范围与 STAR 素材见 [项目成果记录](docs/项目成果记录.md)。

- Swagger UI 文档：<http://127.0.0.1:9999/docs>
- 生产环境启动：
  ```bash
  uv run uvicorn app.main:app --host 0.0.0.0 --port 9999
  ```

---

## 数据库与会话约定

- **唯一权威模型**：当前 SQLModel 表定义在 [`app/models.py`](app/models.py)，包含通用运行、持久事件和命令执行记录。
- **自动建表说明**：应用启动时 `init_db()` 执行 `SQLModel.metadata.create_all` 创建缺失表，但**不会修改已有表结构**。开发期调整字段后需重建数据库。
- **会话使用模式**：
  - 路由请求级依赖注入使用 `Depends(get_session)`（`expire_on_commit=False`）。
  - 后台任务与独立事务块使用 `async with session_scope() as db:`（自动提交/回滚）。
  - 认证统一由 `JWTMiddleware` 全局拦截与注入，接口内部通过免参的 `get_current_user()` 读取 `UserClaims` 上下文。

---

## 测试

```bash
cd server

# 运行全部测试
uv run pytest

# 遇到首个失败即停止
uv run pytest -x

# 运行指定模块测试（如 chat 模块）
uv run pytest tests/chat -q
```
