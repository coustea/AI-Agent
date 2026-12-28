# AGENTS.md

React 19 + TypeScript + Vite frontend (`src/`) + FastAPI + SQLModel backend (`server/`). Calls any OpenAI-compatible LLM endpoint configured directly in `server/config.yaml` (`llm:` section, e.g. OpenAI, DeepSeek, ModelGate, OpenRouter, Ollama, vLLM).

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

Mentorly owns its own MySQL schema (`server/app/models.py`) and has zero dependency on any external model gateway's control plane, database, or JWT. All models, capabilities (`vision`, `context_window`, `max_output_tokens`, optional `input_budget`), default `base_url`/`api_key`, and per-model overrides are configured directly under `llm:` in `server/config.yaml` (env overrides: `MENTORLY_LLM_BASE_URL`, `MENTORLY_LLM_API_KEY`, `MENTORLY_LLM_DEFAULT_MODEL`). Before each run, `TutorAgent` builds an immutable `ModelRuntime` snapshot from `settings.llm` and the user's selected model: `vision: true` uses multimodal messages with image blocks; `vision: false` uses a text-only message builder that directs the Agent to call `review`; `review` resolves its visual model from `agent.vision.model` or the configured catalog's vision-capable models. Mentorly does not persist or locally aggregate Usage: `AgentRun` and `Message` have no usage/token columns, and `RunResp` / `MessageResp` carry no usage fields. The single main Agent mounts `MainContextMiddleware` (`agent/compaction.py`), which uses standard response `usage_metadata.input_tokens` plus catalog `input_budget` (with a character-estimate trigger fallback only before any usage is observed; estimates are never pushed to SSE watermarks) to apply backend-configured `agent.context.{clear_tools_ratio,summarize_ratio,tool_results_keep,summarize_keep_messages,target_ratio}` in memory (no DB context snapshot or checkpoint), preserves short anchors and 4-section summaries, writes compacted state back via `Command` when modified, reacts to standard `context_length_exceeded` errors with bounded compaction retries, and streams `context` SSE events; latest snapshot is kept in process memory and exposed by `GET /api/v1/conversations/{conversation_id}/context` (0 when no matching snapshot). The main Agent uses `agent.execution.max_model_calls` with `exit_behavior="error"`. Knowledge-base embeddings (`rag/store.py`) call OpenCode Go directly with `OPENCODE_API_KEY`.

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

Learner profile behavior: profiles are never initialized at registration or first GET; `GET /api/v1/learner-profile` returns `{"profile": null}` until generated, and there is no manual update route or hand-written memory notes. On a truly completed and persisted Run, `RunService` schedules `LearnerProfileUpdater` per user (single-flight with pending merge) with explicit `reasoning`; the updater resolves the user's model runtime through the same provider used by `TutorAgent`; it incrementally reads messages after `last_synced_message_id`, validates the structured profile + graph JSON, stores it in `LearnerProfile`, and renders the read-only memory projection `/memory/AGENTS.md`. `/memory/` is read-only for the main Agent; failed extraction keeps the previous profile and cursor. The frontend displays the read-only profile as a local-layout knowledge graph (React Flow + d3-force) without persisting coordinates.

Shared public infrastructure lives in `core/{config,database,logger,security}.py`; HTTP DTOs live in `schemas/`. API routes own HTTP/SSE transport; services own business rules, authorization and transactions. Do not add pass-through repository classes for simple existing queries.

`app/agent/` is an independent engine organized into `compaction.py`, `execution/` (`contracts.py`, `errors.py`, `history.py`, `stream.py`, `middleware/`), `llm.py`, `mcp/` (`runtime.py`, `middleware.py`, `tools.py`), `sandbox.py`, `roles/tutor.py`, `tools/`, and `prompts/` (`loader.py` + `system.md`, `middleware/`, and `profile/` templates). Agent code must not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`. Services prepare messages and authorized paths, invoke Agent, then persist results and events. The single main-Agent module (`roles/tutor.py`) directly assembles its complete prompt, tools, limits and middleware stack. User context messages are built in `app/agent/execution/history.py` after `TutorAgent` creates the run's LLM, using that LLM's catalog capabilities, standard LangChain content blocks, and framework media offload/filtering in `model.profile`; the Service only prepares the capability-agnostic conversation snapshot.

Model access contract:
- Mentorly calls any OpenAI-compatible endpoint configured under `llm:` in `server/config.yaml` (`default`, `base_url`, `api_key`, `timeout_seconds`, `max_retries`, and `models[]` with optional per-model `base_url`/`api_key`/`provider`/`vision`/`context_window`/`max_output_tokens`/`input_budget`). Env overrides: `MENTORLY_LLM_BASE_URL`, `MENTORLY_LLM_API_KEY`, `MENTORLY_LLM_DEFAULT_MODEL`.
- `GET /api/v1/models` serves the configured `llm.models` catalog and the current user's selected model; `POST /api/v1/models/select` switches the active model in memory for subsequent runs.
- Each run builds one immutable `ModelRuntime` snapshot via `app/agent/llm.py::build_model_runtime` and calls the target endpoint strictly through standard `ChatOpenAI` (`model`, `messages`, `stream_usage=True`, `reasoning_effort` when `reasoning != "off"`, optional `X-Run-ID` header).
- Usage is never persisted or aggregated by Mentorly; the backend only consumes standard OpenAI response `usage` / LangChain `usage_metadata` in memory for `MainContextMiddleware` context watermarks and SSE `context` events.

Upload parsing/storage, document retrieval, and shared workspace file operations live in `storage/{files,documents,workspace}.py`; attachment message assembly and per-run history construction live in `app/agent/execution/history.py`. There are no compatibility shims or forwarding modules for removed legacy paths.

## Commit Convention
Short conventional prefixes: `feat:`, `fix:`, `refactor:`. Chinese or English summaries. Keep commits focused.
