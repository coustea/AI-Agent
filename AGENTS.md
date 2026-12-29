# AGENTS.md

React 19 + TypeScript + Vite frontend (`src/`) + FastAPI + SQLModel backend (`server/`). Model providers and models are registered in `server/models.json` (per provider: `base_url`, literal `api_key`, `models[]` with capabilities and reasoning parameter mapping). Mentorly owns model routing, input token estimation and usage tracking in-process; no external model gateway.

## 模型接入与 Token 管理（硬性规范）

- **模型注册**：仅通过受 Git 跟踪的 `server/models.json` 声明厂商（`base_url`、`api_key` 字面量）与模型（`id`、`upstream_model`、`inputs`、`context_window`、`max_output_tokens`、`output_limit_field`、`stream_usage`、`reasoning` 档位参数映射）。系统主模型与视觉模型在 `server/config.yaml` 的 `agent.model`、`agent.vision.model` 中声明并启动校验（视觉模型必须支持 `image`）。所有字段必须显式配置，代码不提供默认值也不读取环境变量；`server/config.yaml` 不包含厂商或模型能力定义；不调用 `/v1/models` 动态发现；禁止在代码中硬编码模型能力、厂商列表或单一模型特判。
- **模型调用**：`app/agent/llm.py` 只用标准 `ChatOpenAI`（及通用 `ReasoningChatOpenAI`）按 `ModelSpec` 连接对应厂商并编译模型声明的参数。用户模型选择持久化在 `users.selected_model`。
- **Token 管理**：`app/agent/token.py::estimate_input` 在运行开始时一次性估算输入 Token 与消息类型构成（system/tools/user/assistant/tool），不逐次重估；`RunExecutionMiddleware` 读取响应标准 `usage`，累计输出 Token 写入 `agent_runs`，上下文快照写入 `conversations.context_snapshot` 并经 SSE `context` 事件与 `GET /conversations/{id}/context` 展示；输入估算超过 `input_budget` 或 usage 超过 `context_window` 时以 `context_overflow` 终止。
- 禁止重新引入外部模型网关、历史压缩/摘要中间件、本地调用外部目录接口或 Usage 外部服务；不做每用户 API Key 管理与限流。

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
- **工具声明规范（严格禁止违背）**：所有工具声明（包括 `@tool` 工具函数及工具客户端辅助函数）**严禁**将 `settings` 或子配置对象作为函数参数传入，必须直接导入使用全局配置对象（`from app.config.config import settings`）。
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

Mentorly owns its own MySQL schema and identity system (`server/app/models.py`) and calls any OpenAI-compatible endpoint registered in `server/models.json` (`app/config/models.py`), including model selection (`users.selected_model`), standard `ChatOpenAI` client creation (`ReasoningChatOpenAI`), one-shot input token estimation (`app/agent/token.py`), response `usage` accounting and context snapshots (`conversations.context_snapshot`, `agent_runs` token columns). The main Agent uses a lean 4-layer middleware stack (`ModelCallLimitMiddleware`, `RunExecutionMiddleware`, `ToolErrorMiddleware`, optional `MCPToolsMiddleware`) with native workspace tools (`app/agent/tools/workspace.py`) backed by `sandbox.py`. Knowledge-base embeddings (`rag/store.py`) call OpenCode Go directly with `config.yaml` `rag.api_key`.

MySQL-specific conventions:
- Time columns use `UtcDateTime` (`app/core/database.py`) — stored as UTC `DATETIME(6)`, read back as aware UTC
- JSON columns use `sqlalchemy.JSON`; they are **not indexed** (MySQL only indexes JSON via generated columns + JSON path)
- UUID primary keys are `String(36)` holding the standard hyphenated uuid string
- `pool_pre_ping` is intentionally disabled (SQLAlchemy 2.0.49 + aiomysql signature mismatch); `pool_recycle` covers stale connections

Session patterns:
- `get_session()` — FastAPI DI (`app/core/database.py`, exposed via `app/api/deps.py::DbSession`), `expire_on_commit=False`, no auto-commit
- `session_scope()` — context manager, auto-commit, for background tasks

### Configuration
`server/config.yaml` (app settings) + `server/models.json` (model providers/models), no `.env`, no environment-variable overrides or expansion, and no code defaults — every field must be present in the config files. Loaded by `app/config/config.py` and `app/config/models.py`. `config.yaml` groups: `app`, `database`, `jwt`, `security`, `agent`, `search`, `paths`, `logging`, `attachments`, `rag`; `agent.model` and `agent.vision.model` are required model IDs from `models.json`. `models.json`: `timeout_seconds`, `max_retries`, `providers.<id>.{base_url, api_key, models[]}`; no `default` field.

### Backend module pattern
Ordinary backend business follows `api/routes/{auth,profile,chat}.py` → `services/{conversation,messages,attachments,runs}.py` → `repositories/{conversation,messages,attachments,runs}.py` / `models.py`; knowledge-base use cases live in `rag/service.py` with their indexes and retrieval inside `rag/`.

Learner profile behavior: profiles are never initialized at registration or first GET; `GET /api/v1/learner-profile` returns `{"profile": null}` until generated, and there is no manual update route or hand-written memory notes. On a truly completed and persisted Run, `RunService` schedules `LearnerProfileUpdater` per user (single-flight with pending merge) with `reasoning="off"`; the updater resolves the user's active model spec through the same provider used by `TutorAgent`; it incrementally reads messages after `last_synced_message_id`, validates the structured profile + graph JSON, stores it in `LearnerProfile`, and renders the read-only memory projection `/memory/AGENTS.md`. `/memory/` is read-only for the main Agent; failed extraction keeps the previous profile and cursor. The frontend displays the read-only profile as a local-layout knowledge graph (React Flow + d3-force) without persisting coordinates.

Config loaders live in `config/` (`config.py` for `server/config.yaml`, `models.py` for `server/models.json`); shared public infrastructure lives in `core/{database,logger,security}.py`; HTTP DTOs live in `schemas/`. API routes own HTTP/SSE transport; services own business rules, authorization and transactions. Do not add pass-through repository classes for simple existing queries.

`app/agent/` is an independent engine organized into `execution/` (`contracts.py`, `errors.py`, `history.py`, `middleware.py`, `stream.py`), `llm.py`, `token.py`, `mcp/` (`runtime.py`, `middleware.py`, `tools.py`), `sandbox.py`, `roles/tutor.py`, `tools/` (`workspace.py`, `attachments.py`, `knowledge_search.py`, `vision.py`, `web_fetch.py`, `web_search.py`), and `prompts/` (`loader.py` + `system.md` + `profile/extract.md`). Agent code must not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database` (shared read-only records live in `app/chat_records.py`; config comes from `config/config.py` and `config/models.py`). Services prepare messages and authorized paths, invoke Agent, then persist results and events. The single main-Agent module (`roles/tutor.py`) directly assembles its single plain-string system prompt, native tools, and 4-layer middleware stack. User context messages are built in `app/agent/execution/history.py` as standard plain-string / OpenAI multimodal messages without random block IDs, retaining `reasoning_content` only for the active turn's tool-calling loop.

Model access contract:
- Providers and models come from `server/models.json` (`providers.<id>.base_url`, literal `api_key`, `models[]`). `app/config/models.py` validates and loads it at startup (`REGISTRY`), requiring every field explicitly; any missing or invalid field fails startup.
- `app/agent/llm.py` exposes `resolve_model(model_id)`, `resolve_user_model(selected, default_model)` (valid user selection wins, otherwise `config.yaml` `agent.model`) and `validate_model_config(cfg)` (called by `create_app()`; `agent.model` must exist and `agent.vision.model` must exist with `vision=True`). Vision `review` always uses `agent.vision.model`; there is no fallback chain.
- `GET /api/v1/models` returns the configured catalog (`id`, `provider`, `owned_by`, `vision`, `context_window`, `max_output_tokens`, `input_budget`, `reasoning_modes`) plus the user's current selection; `POST /api/v1/models/select` persists `users.selected_model`.
- Each run calls `app/agent/llm.py::create_chat_model(spec, streaming=..., reasoning=..., run_id=...)` using standard `ChatOpenAI` (`model=upstream_model`, provider `base_url`/`api_key`, `stream_usage`, reasoning parameter mapping, `output_limit_field`, optional `X-Run-ID`). A thin generic subclass (`ReasoningChatOpenAI`) preserves `reasoning_content` in responses/stream chunks and round-trips it only within the active turn's tool-call loop.
- Token management is local: `token.py::estimate_input` estimates input once per run with a message-type breakdown; `RunExecutionMiddleware` reads response `usage`, accumulates run token totals, emits `context` SSE events and blocks with `context_overflow` when input estimate exceeds `input_budget` or usage exceeds `context_window`. No re-estimation, compaction or summarization.

Upload parsing/storage, document retrieval, and shared workspace file operations live in `storage/{files,documents,workspace}.py`; attachment message assembly and per-run history construction live in `app/agent/execution/history.py`. There are no compatibility shims or forwarding modules for removed legacy paths.

## Commit Convention
Short conventional prefixes: `feat:`, `fix:`, `refactor:`. Chinese or English summaries. Keep commits focused.
