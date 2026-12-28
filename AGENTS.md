# AGENTS.md

React 19 + TypeScript + Vite frontend (`src/`) + FastAPI + SQLModel backend (`server/`). Calls models through any standard OpenAI-compatible endpoint configured in `server/config.yaml` (`llm:` section — defaults to ModelGate at `http://127.0.0.1:9998/v1`, or any OpenAI / DeepSeek / OpenRouter / Ollama / vLLM provider). ModelGate (standalone repo) owns model forwarding, API keys, and token statistics.

## 模型调用边界（硬性规范，禁止违背）

Mentorly 只负责**使用标准 OpenAI 协议调用模型**：通过标准 `openai.AsyncOpenAI`（模型目录发现）与 `ChatOpenAI`（对话流式/非流式调用）发送标准 OpenAI 请求，并原样消费响应中的标准字段。**Token 的管理与统计、上下文估算与预算控制全部由独立 ModelGate 或上游负责，不是 Mentorly 的职责。**

- **ModelGate 负责（Mentorly 不得在本地实现）**：模型转发与协议归一化、API Key 与限流、Token 计量与 Usage 持久化/聚合/计费、上下文 Token 估算与预算控制。
- **Mentorly 只允许**：通过标准 `llm:` 配置（`base_url`、`api_key`、`model`）调用 `/v1/models` 与 `/v1/chat/completions`；原样透传响应中的标准 `usage` 与可选目录元数据（观测日志、界面展示、SSE `context` 事件、`GET /conversations/{id}/context`）；对标准错误（`context_length_exceeded`、`finish_reason=length`、429 等）做错误归类与提示。
- **严禁在 Mentorly 新增或恢复**：本地 tokenizer/Token 计数、中英文字符数→Token 估算（包括兜底估算）；上下文窗口或输入预算的本地计算；阈值/比例配置（如 `agent.context.*`）；清理/摘要/压缩中间件（如 `MainContextMiddleware`、`compaction.py`）；Usage/Token 的本地累计、聚合或持久化（`AgentRun`/`Message` 不加 token/usage 列，`RunResp`/`MessageResp` 不加用量字段）；针对单一模型的硬编码优化。
- 需要 Token 预算或上下文控制时，在 ModelGate 侧实现；Mentorly 只消费其标准协议返回值。任何 Agent 修改都必须保持该边界。

## Commands

### Frontend (repo root)
```bash
npm run build       # tsc -b && vite build
npm run typecheck   # tsc --noEmit
npm test            # vitest run
npm run dev         # Vite dev server on :5173
```

### Backend (`server/`)
```bash
uv sync                                  # install Python deps (requires Python >=3.13)
uv run --no-sync python -m app.main      # 单进程启动，禁用文件监听与自动重载
uv run --no-sync pytest -q               # all tests
uv run --no-sync pytest -x               # stop on first failure
```

## Ports & Proxy

| Service | Port |
|---------|------|
| Vite dev server | 5173 |
| FastAPI backend | 9999 |

`vite.config.ts` proxies `/api`, `/healthz`, and `/readyz` → `http://127.0.0.1:9999`. Configurable via `VITE_API_TARGET`. Proxy mismatch → 500s.

## Testing

- Backend: `pytest` + `pytest-asyncio` under `server/tests/`. `conftest.py` adds `server/` to `sys.path`.
- Frontend: `vitest` (`npm test`) and TypeScript check (`npm run build` / `npm run typecheck`).

## Coding Style

- Frontend: React 19 functional components with hooks, TypeScript, Tailwind CSS, 2-space indent. Components `PascalCase.tsx`, hooks `useXxx.ts`.
- Backend: 4-space indent, type hints, snake_case modules.
- **全局架构与极简原则（必须严格遵守）**：
  - 开发任何新功能或改动前，必须先通读相关全链路代码并做**全局设计**，严禁局部打补丁或堆叠兼容性代码（需要改表结构时直接更新模型并重建表，不写过渡/兜底兼容层）。
  - **减少过度封装与边界样板**：拒绝无意义的 1 行透传包装、过度拆分的单函数子包、纯转发 `__all__` 样板及无关平台的防御规则；每次改动同步删除多余代码和文件。
- **工具声明规范（严格禁止违背）**：所有工具声明（包括 `@tool` 工具函数及工具客户端辅助函数）**严禁**将 `settings` 或子配置对象作为函数参数传入，必须直接导入使用全局配置对象（`from app.core.config import settings`）。
- **Function Contract & Docstrings**: 每个函数/方法（包括异步函数、内部辅助函数及闭包）**必须**具备完整的参数与返回值类型注解，并第一行提供精炼准确的中文 docstring 说明，格式规范如下：
  ```python
  async def build_messages(ctx: TutorInput) -> list[Message]:
      """构建完整的本轮消息列表（System + 历史 + 本轮 User）。"""
  ```
- No linter config is committed — validate with `npm run build` / `uv run pytest`.

## Architecture

### Startup & Routing
`server/app/main.py` owns lifespan, CORS/JWT middleware, exception handlers, and mounts `api_router` from `app/api/router.py`. Route aggregation and `/healthz` / `/readyz` probes live in `app/api/router.py`; shared FastAPI dependencies live in `app/api/deps.py`.

API prefixes (registered in `app/api/router.py`):
- `/api/v1/auth/*` — register/login
- `/api/v1/profile`, `/api/v1/learner-profile` — account/learner profile
- `/api/v1/conversations`, `/api/v1/runs`, `/api/v1/attachments` — chat and files
- `/api/v1/models` — configured LLM model catalog and per-user model selection

All responses use `{code, message, data}` via `app/api/response.py`, except native SSE/file transfers.

### Auth
`app/api/middleware/jwt.py` validates JWT and sets the request identity context; `app/core/security.py::get_current_user` reads it (exposed to routes via `app/api/deps.py::CurrentUser`). Auth helpers do not query the database. Business operations use request-scoped `get_session()` or background `session_scope()` as appropriate.

### Database
MySQL via `aiomysql`. Single source of truth:
- `server/app/models.py` — SQLModel definitions

`init_db()` runs `SQLModel.metadata.create_all` at startup, which creates missing tables but **never alters existing ones**. After changing a column or table layout, write no migration: drop and recreate the entire development database before starting the services.

Mentorly owns its own MySQL schema and identity system (`server/app/models.py`) and calls any OpenAI-compatible endpoint configured under `llm:` (`MENTORLY_LLM_BASE_URL`, `MENTORLY_LLM_API_KEY`, `MENTORLY_LLM_MODEL`). Before each run, `TutorAgent` discovers available models via standard `openai.AsyncOpenAI.models.list()` (optionally reading extended catalog metadata when provided by ModelGate) and instantiates a standard `ChatOpenAI` client (`ReasoningChatOpenAI`, adding only generic `reasoning_content` read/write and clean string normalization). Mentorly never estimates tokens, calculates context budgets, compacts history, or hardcodes model-specific logic; it only forwards standard usage and optional metadata for display and streams `context` SSE events. The main Agent uses a lean 4-layer middleware stack (`ModelCallLimitMiddleware`, `RunExecutionMiddleware`, `ToolErrorMiddleware`, optional `MCPToolsMiddleware`) with native workspace tools (`app/agent/tools/workspace.py`) backed by `sandbox.py`. Knowledge-base embeddings (`rag/store.py`) call OpenCode Go directly with `OPENCODE_API_KEY`.

MySQL-specific conventions:
- Time columns use `UtcDateTime` (`app/core/database.py`) — stored as UTC `DATETIME(6)`, read back as aware UTC
- JSON columns use `sqlalchemy.JSON`; they are **not indexed** (MySQL only indexes JSON via generated columns + JSON path)
- UUID primary keys are `String(36)` holding the standard hyphenated uuid string
- `pool_pre_ping` is intentionally disabled (SQLAlchemy 2.0.49 + aiomysql signature mismatch); `pool_recycle` covers stale connections

Session patterns:
- `get_session()` — FastAPI DI (`app/core/database.py`, exposed via `app/api/deps.py::DbSession`), `expire_on_commit=False`, no auto-commit
- `session_scope()` — context manager, auto-commit, for background tasks

### Configuration
`server/config.yaml` only (no `.env`). Loaded by `app/core/config.py`. Key groups: `app`, `database`, `jwt`, `agent`, `search`, `paths`, `logging`, `attachments`.

### Backend module pattern
Ordinary backend business follows `api/routes/{auth,profile,chat}.py` → `services/{conversation,messages,attachments,runs}.py` → `repositories/{conversation,messages,attachments,runs}.py` / `models.py`; knowledge-base use cases live in `rag/service.py` with their indexes and retrieval inside `rag/`.

Learner profile behavior: profiles are never initialized at registration or first GET; `GET /api/v1/learner-profile` returns `{"profile": null}` until generated, and there is no manual update route or hand-written memory notes. On a truly completed and persisted Run, `RunService` schedules `LearnerProfileUpdater` per user (single-flight with pending merge) with `reasoning="off"`; the updater resolves the user's active model spec through the same provider used by `TutorAgent`; it incrementally reads messages after `last_synced_message_id`, validates the structured profile + graph JSON, stores it in `LearnerProfile`, and renders the read-only memory projection `/memory/AGENTS.md`. `/memory/` is read-only for the main Agent; failed extraction keeps the previous profile and cursor. The frontend displays the read-only profile as a local-layout knowledge graph (React Flow + d3-force) without persisting coordinates.

Shared public infrastructure lives in `core/{config,database,logger,security}.py`; HTTP DTOs live in `schemas/`. API routes own HTTP/SSE transport; services own business rules, authorization and transactions. Do not add pass-through repository classes for simple existing queries.

`app/agent/` is an independent engine organized into `execution/` (`contracts.py`, `errors.py`, `history.py`, `middleware.py`, `stream.py`), `llm.py`, `mcp/` (`runtime.py`, `middleware.py`, `tools.py`), `sandbox.py`, `roles/tutor.py`, `tools/` (`workspace.py`, `attachments.py`, `knowledge_search.py`, `vision.py`, `web_fetch.py`, `web_search.py`), and `prompts/` (`loader.py` + `system.md` + `profile/extract.md`). Agent code must not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`. Services prepare messages and authorized paths, invoke Agent, then persist results and events. The single main-Agent module (`roles/tutor.py`) directly assembles its single plain-string system prompt, native tools, and 4-layer middleware stack. User context messages are built in `app/agent/execution/history.py` as standard plain-string / OpenAI multimodal messages without random block IDs, retaining `reasoning_content` only for the active turn's tool-calling loop.

Model access contract:
- Mentorly connects to any OpenAI-compatible endpoint via `llm.base_url`, `llm.api_key`, `llm.model`, `timeout_seconds`, `max_retries` in `server/config.yaml` (env overrides `MENTORLY_LLM_BASE_URL`, `MENTORLY_LLM_API_KEY`, `MENTORLY_LLM_MODEL`; defaults to ModelGate).
- `GET /api/v1/models` discovers models via standard `openai.AsyncOpenAI.models.list()` and overlays Mentorly's per-user selection; `POST /api/v1/models/select` saves that local selection and all chat requests send the selected model explicitly.
- Each run calls `app/agent/llm.py::create_chat_model` using standard `ChatOpenAI` (`model`, `base_url`, `api_key`, `stream_usage=True`, standard `reasoning_effort`, optional `X-Run-ID` header). A thin ~35-line generic transport subclass (`ReasoningChatOpenAI`) preserves `reasoning_content` in responses/stream chunks and round-trips it only within the active turn's tool-call loop.
- ModelGate owns all token estimation, context budget enforcement and usage accounting; Mentorly does not maintain local token estimators, context thresholds, compactions or summaries. Usage and budget fields are only forwarded for display and SSE `context` events.

Upload parsing/storage, document retrieval, and shared workspace file operations live in `storage/{files,documents,workspace}.py`; attachment message assembly and per-run history construction live in `app/agent/execution/history.py`. There are no compatibility shims or forwarding modules for removed legacy paths.

## Commit Convention
Short conventional prefixes: `feat:`, `fix:`, `refactor:`. Chinese or English summaries. Keep commits focused.
