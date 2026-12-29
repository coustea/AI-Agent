# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Mentorly — single-agent AI learning/tutoring platform. Two services in this repo:
- `src/` — React 19 + TypeScript + Vite frontend (port 5173)
- `server/` — FastAPI + SQLModel + MySQL async backend (port 9999)

Request path: browser → backend → any OpenAI-compatible LLM endpoint registered in `server/models.json` (providers with `base_url`/`api_key` + models; supports OpenAI / DeepSeek / OpenRouter / Ollama / vLLM or any compatible service) → model endpoint. Mentorly owns model registration, routing, token estimation and usage tracking in-process; no external model gateway. Backend run events live in process memory. Backend owns auth/JWT, agents, conversations, attachments, knowledge base and learner profile.

## 模型接入与 Token 管理规范（硬性）

Mentorly 自己实现模型接入与 Token 管理，禁止引入任何外部模型网关或把模型调用/用量统计外包：

- **模型注册**：厂商连接与模型规格只在受 Git 跟踪的 `server/models.json` 中维护（`providers.<id>.base_url`、`api_key` 字面量、`models[]` 声明 `id`、`upstream_model`、`inputs`、`context_window`、`max_output_tokens`、`output_limit_field`、`stream_usage`、`reasoning` 档位请求参数映射）。系统主模型与视觉模型在 `server/config.yaml` 的 `agent.model`、`agent.vision.model` 中声明，启动时校验存在（视觉模型还必须支持 `image`）。所有字段必须显式配置，代码不提供默认值，也不读取环境变量。`server/config.yaml` 不包含厂商或模型能力定义；不调用 `/v1/models` 动态发现；不得在代码中硬编码模型能力、厂商列表或针对单一模型的特判。
- **模型调用**：`app/agent/llm.py` 只使用标准 `ChatOpenAI`（及通用 `ReasoningChatOpenAI` 做 `reasoning_content` 透传与纯字符串归一化），按 `ModelSpec` 连接对应厂商并编译模型声明的 `reasoning` 档位参数、输出上限字段与 `stream_usage`。用户模型选择持久化在 `users.selected_model`，切换不影响已开始运行。
- **Token 管理**：`app/agent/token.py` 在每次运行开始时**只估算一次**输入 Token，并按消息类型（`system` / `tools` / `user` / `assistant` / `tool`）给出构成；运行期间不逐次重估。模型响应的标准 `usage` 由 `RunExecutionMiddleware` 读取并累计输出 Token，写入 `agent_runs`（`input_tokens` 为输入估算，另有 `output_tokens` / `reasoning_tokens` / `cached_tokens`）；会话最近一次上下文快照保存到 `conversations.context_snapshot`，经 `context` SSE 事件与 `GET /conversations/{id}/context` 展示。输入估算超过 `input_budget = context_window - max_output_tokens` 或响应 usage 超过 `context_window` 时以 `context_overflow` 终止。
- 不做历史清理/摘要/压缩中间件；模型能力与请求参数全部来自 `models.json` 配置。

The backend exposes a tutor chat service (SSE streaming), auth, profile, and chat history. Domains that once existed (`resource`, `path`, `video-render`) have been removed — do not reference or recreate them. There is no `project` concept or project token anywhere.

## Common Commands

### Frontend (run from repo root)

```bash
npm install
npm run dev            # Vite dev server, port 5173
npm run build          # tsc -b && vite build — main frontend validation path
npm run preview
npm test               # vitest run src
npm run typecheck      # tsc -b --noEmit
npx vitest run src/lib/__tests__/sse.test.ts   # single test file
```

`vite.config.ts` proxies `/api`, `/healthz`, `/readyz` to `http://127.0.0.1:9999` by default, overridable with `VITE_API_TARGET`. Path alias: `@` → `./src`. Frontend tests live in `__tests__/` directories under `src/lib`, `src/stores`, and `src/components/**`.

### Backend (run from `server/`)

Project venv is `server/myvenv` (not `.venv`). Prefix uv commands with `UV_PROJECT_ENVIRONMENT=myvenv` (or `export UV_PROJECT_ENVIRONMENT=myvenv` once per shell).

```bash
export UV_PROJECT_ENVIRONMENT=myvenv
uv sync --locked
uv sync --locked --inexact   # keep skill libraries not in uv.lock
uv run --no-sync python -m app.main
uv run --no-sync pytest -q              # all tests (tests/)
uv run --no-sync pytest tests/test_auth.py -q   # single file
uv run --no-sync pytest -k "chat" -q   # single test by keyword
uv run --no-sync pytest -x             # stop on first failure
uv run --no-sync python -m app.rag.ingest             # public corpus: knowledge_base/manifest.json + corpus/
uv run --no-sync python -m app.rag.ingest <path>...   # local files/dirs into the public collection
uv run --no-sync python scripts/eval_agent.py         # end-to-end TutorAgent eval (--cases E01,E08, --concurrency N)
```

- Requires Python `>=3.13`; pytest uses `asyncio_mode = "auto"`. Tests run on in-memory async SQLite (`tests/conftest.py`, `aiosqlite` dev dep), not MySQL.
- Service + skill execution use `"$SERVER_PYTHON" -m app.main` or `UV_PROJECT_ENVIRONMENT=myvenv uv run --no-sync` to avoid `uv run` syncing and deleting skill libraries outside the lockfile.
- FastAPI docs/Swagger UI at `http://127.0.0.1:9999/docs`.
- Health checks: `/healthz`, `/readyz` (`/readyz` checks MySQL).

### All services together

```bash
./script/dev-services.sh start     # backend 9999 → Vite 5173, waits for health
./script/dev-services.sh stop      # reverse order; append backend | frontend for one
./script/dev-services.sh restart
./script/dev-services.sh status
```

Logs/PIDs live in untracked `.dev-services/`; the script starts the backend with `server/.venv/bin/python` (falling back to `server/myvenv/bin/python`). Register model providers and models in `server/models.json`.

### System-level dependencies (install before starting the service)

Agent-generated artifacts (PPT, DOCX, XLSX, PDF, video, audio, TTS) call system commands directly. Install per OS from `script/` (macOS Homebrew / Ubuntu apt) before launching:

```bash
bash script/install_system_deps.sh        # macOS / Ubuntu (do not run with sudo; it elevates per package)
```

Key commands: `ffmpeg`, `ffprobe`, `soffice` (LibreOffice), `pdftoppm`, `pdftotext`, `qpdf`, `pandoc`, `zip`, `curl`. macOS `soffice` is not on default `PATH` — add `/Applications/LibreOffice.app/Contents/MacOS` to `PATH`.

The scripts also install: root `node_modules` via `npm install --include=dev --include=optional` (checks `docx`, `pptxgenjs`, `react-icons`, `sharp` for the document/pptx skills), Playwright Chromium (ppt-master visual review), ppt-master extras outside `uv.lock` (`skia-pathops`, `uharfbuzz`, `cairosvg`, `edge-tts` via `uv pip install`; kept by `--inexact`), Kokoro TTS, and the HyperFrames CLI globally under `$HOME/.local` plus its browser.

### Database

```bash
cd server && docker compose up -d mysql   # MySQL 8.4
```

Tables are created at startup: backend `init_db()` runs `SQLModel.metadata.create_all`, which creates missing tables and never alters existing ones. After changing a column type/length, drop and recreate the database (no migration scripts).

## High-Level Architecture

### Frontend (`src/`)

React 19 + TypeScript + Vite 7 + Tailwind CSS 4 + Radix UI; state via zustand + TanStack Query. Feature-domain folders:
- `src/App.tsx` — app shell; `src/components/layout/WorkspaceShell.tsx` — workspace layout
- `src/components/{auth,chat,files,knowledge,layout,profile,ui,workspace}`
- `src/stores/{authStore,chatStore,workspaceStore}.ts` — client state
- `src/lib/{api,sse,queryClient,...}.ts` — HTTP/SSE clients and shared utilities
- `src/hooks/`, `src/types/`, `src/main.tsx`

No global component hierarchy — components are split by feature domain. `src/lib/sse.ts` parses incremental SSE events; `chatStore` tracks run state. There is no API-key management panel in Mentorly.

### Backend (`server/app/`)

Layered architecture plus an independent Agent engine:
- `main.py` — FastAPI app construction (`create_app()`), lifespan, CORS/JWT middleware, exception mapping, mounts `api_router`
- `config/` — config file loaders (`config.py` reads `server/config.yaml`, `models.py` reads `server/models.json`)
- `core/` — shared infrastructure (`database.py`, `cancellation.py`, `logger.py`, `security.py`)
- `api/` — HTTP/SSE layer (`router.py`, `deps.py`, `response.py`, `middleware/jwt.py`, `routes/{auth,chat,knowledge,models,profile}.py`)
- `schemas/` — HTTP DTOs (`auth.py`, `chat.py`, `knowledge.py`, `models.py`, `profile.py`)
- `services/` — business rules & transactions:
  - `account.py` — register/login and user account management
  - `conversation.py` — conversations and output files
  - `messages.py` — message/turn persistence, history snapshot and message list
  - `attachments.py` — attachment upload, dedupe, download and extraction
  - `runs.py` — sole run orchestrator; `run_events.py` — `RunEventBus` in-process event hook
  - `learner_profile.py` — auto-generated read-only learner profile + background updater
  - `models.py` — reads the `server/models.json` registry (`app/config/models.py`) and persists per-user model selection in `users.selected_model`
- `repositories/{conversation,messages,attachments,runs}.py` — domain queries; services own transactions
- `models.py` — SQLModel schema for Mentorly tables
- `rag/` — knowledge-base domain (`service.py`, `store.py`, `ingest.py`)
- `storage/` — disk files, document extraction/chunking, workspace utilities (`files.py`, `documents.py`, `workspace.py`)
- `chat_records.py` — shared read-only records (`MessageRow`, `AttachmentRecord`, `MessageHistory`, `blocks_text`) used by both services/repositories and the agent engine
- `agent/` — independent single-agent engine:
  - `execution/` — `contracts.py` (`AgentRunContext`, `ChatPrincipal`, tool scope), `errors.py`, `stream.py` (`stream_graph`), `history.py` (`build_history`), `middleware.py` (`RunExecutionMiddleware`)
  - `llm.py` — `resolve_model()` / `resolve_user_model()` / `validate_model_config()` and `create_chat_model(spec, ...)` factory (thin generic `ReasoningChatOpenAI`)
  - `token.py` — one-shot input token estimate (`estimate_input`: total + breakdown by `system`/`tools`/`user`/`assistant`/`tool`), tiktoken `o200k_base` with character fallback
  - `mcp/` — `runtime.py`, `middleware.py`, `tools.py`
  - `sandbox.py` — virtual mounts, path/shell sandbox, process tracking
  - `roles/tutor.py` — assembles the single main Agent through LangChain `create_agent` (LangGraph graph): plain-string prompt, native tools, limits and the 4-layer middleware stack (`ModelCallLimitMiddleware`, `RunExecutionMiddleware`, `ToolErrorMiddleware`, optional `MCPToolsMiddleware`). Tool exposure is conditional: `review` only when a vision model resolves, `web_search` only when `search.api_key` is set, attachment tools only when the history carries attachments.
  - `tools/` — `workspace.py`, `attachments.py`, `knowledge_search.py`, `vision.py`, `web_fetch.py`, `web_search.py`
  - `prompts/` — `loader.py`, `system.md`, `profile/extract.md`

### Request and run flow

- **Chat submission**: `POST /api/v1/conversations/{conversation_id}/runs` creates the user message and returns a run ID with status 202 after a single transaction; backend executes in a background task. Submission has no backend user/conversation lock; the frontend serializes per-conversation actions.
- **SSE**: `GET /api/v1/runs/{run_id}/events?after=N` reads `RunEventBus` (in-process memory) with integer event IDs; terminal `end` frame; late subscribers get a terminal frame reconstructed from the DB. `GET /api/v1/runs/stream` is a user-level queue. Single-process only — a backend restart does not replay interrupted shell commands.
- **Main agent**: There is a single main Agent with full workspace read/write and Shell access, business tools (knowledge search, web fetch/search, attachment tools, `review`), skills and MCP. Shared public permissions live in `prompts/system.md`. Shell gets a minimal environment (no secrets).
- **Token & context boundary**: Mentorly owns token accounting. `token.py::estimate_input` runs once at run start (system prompt, tools, initial history) and produces the message-type breakdown; `TutorAgent.create_run` rejects the run with `context_overflow` if the estimate exceeds `input_budget`. Per model response, `RunExecutionMiddleware` reads standard `usage` (`input_tokens`, `output_tokens`, reasoning, cached), accumulates output tokens onto `agent_runs`, emits `usage` (internal) and `context` (SSE) events, and blocks the next model call with `context_overflow` once the last response exceeds `context_window`. Upstream standard errors (`context_length_exceeded`, `finish_reason=length`, 429) stay classified. No repeated re-estimation, no history compaction/summarization. `review` and learner-profile extraction calls are auxiliary and not part of the session snapshot.
- **Agent workspace**: `sandbox.py` exposes the session workspace with relative paths (`attachments/`, `.temp/`, `output/`), mounts read-only `/skills/` (from `server/.agents/skills/`), and read-only `/memory/`. Native workspace tools (`app/agent/tools/workspace.py`) return up to 500 lines by default (1000 lines for `/skills/**`); image/vision guidance uses `review`.
- **Learner profile**: never initialized at registration or first GET (`GET /api/v1/learner-profile` returns `{"profile": null}` until generated); no manual update route. After a truly completed and persisted run, `LearnerProfileUpdater` (per-user single-flight with pending merge) calls the user's active model with `reasoning="off"` to incrementally extract a structured profile + graph and render read-only `/memory/AGENTS.md`. Failed extraction keeps the previous profile/cursor.
- **Knowledge base**: personal collections + public corpus; embeddings call OpenCode Go directly (`config.yaml` `rag.api_key`, outside chat Run Usage) and store in local ChromaDB. Public corpus (`manifest.json` + `corpus/`) is git-ignored; tracked inputs are `server/knowledge_base/README.md` and `sources.yaml`; ingest command above.
- **MCP**: optional servers declared in `server/config/mcp.json`; absent file → no MCP loaded. Authorization via the flat `agent.mcp.allow` pattern list (empty by default).

### API boundaries

Backend route groups (`server/app/api/router.py`, `routes/*.py`):
- `/api/v1/auth/*`, `/api/v1/profile` — register, login, user profile (`routes/auth.py`)
- `/api/v1/learner-profile` — read-only structured learner profile with graph (`routes/profile.py`, `services/learner_profile.py`)
- `/api/v1/conversations`, `/api/v1/runs`, `/api/v1/attachments` — chat, SSE streaming, uploads, outputs, `GET /conversations/{id}/context` (`routes/chat.py`)
- `/api/v1/knowledge-bases` — personal knowledge-base collections, uploads and search (`routes/knowledge.py`)
- `/api/v1/models`, `/api/v1/models/select` — OpenAI-compatible model catalog discovery and per-user model selection (`routes/models.py`)
- System: `/healthz`, `/readyz` (`api/router.py`)

Backend envelope: success `{"code": 0, "message": "ok", "data": ...}`; failure `code` is HTTP status × 100 (`api/response.py::fail`). Except register/login and health checks, all endpoints require `Authorization: Bearer <JWT>`.

### Model access contract

- Model providers and models live in `server/models.json` (`providers.<id>.base_url`, literal `api_key`, `models[]`); `app/config/models.py` validates and loads it at startup (`REGISTRY`); any missing or invalid required field fails startup. No `/v1/models` discovery; no `default` field in `models.json`; no `llm` section in `server/config.yaml`.
- `server/config.yaml` declares `agent.model` (system main model, used when the user has no valid selection) and `agent.vision.model` (required vision model for `review`); `create_app()` calls `validate_model_config(cfg)` so unknown models or a non-vision vision model fail startup. There is no fallback chain for the vision model.
- `GET /api/v1/models` returns the catalog (`id`, `provider`, `owned_by`, `vision`, `context_window`, `max_output_tokens`, `input_budget = context_window - max_output_tokens`, `reasoning_modes`) plus the user's current selection; `POST /api/v1/models/select` validates and persists `users.selected_model`.
- Each run resolves the user's model via `TutorAgent.resolve_model` (valid `users.selected_model`, otherwise `agent.model`), calls `create_chat_model(spec, streaming=True, reasoning=..., run_id=...)` using standard `ChatOpenAI` (`model=upstream_model`, provider `base_url`/`api_key`, `stream_usage`, `reasoning` mapping from `models.json`, `output_limit_field`, optional `X-Run-ID`). `ReasoningChatOpenAI` preserves `reasoning_content` in responses/stream chunks, normalizes plain-text blocks to strings, and round-trips `reasoning_content` only within the active turn's tool-call loop.
- Context snapshot shape: `model`, `phase` (`estimate` | `usage`), `estimated`, `input_tokens`, `output_tokens`, `input_budget`, `context_window`, `overflow`, `breakdown[]` (`type`, `tokens`). Stored on `conversations.context_snapshot`; `GET /conversations/{id}/context` returns the stored snapshot when its model matches the current selection, otherwise an empty estimate snapshot for the current model.

## Persistence, Config, and Conventions

### Configuration

Backend runtime config comes from `server/config.yaml` (no `.env` loading); model providers and models come from `server/models.json`. Both loaders read only their config files: no environment-variable overrides or expansion and no code defaults — every field must be present in the config file. Key groups in `config.yaml`: `app`, `database`, `jwt`, `security`, `rag`, `agent`, `search`, `paths`, `logging`, `attachments`. `paths.*` are relative to `server/`.

- `models.json` (tracked, validated by `app/config/models.py`): top-level `timeout_seconds`, `max_retries`, `providers` map. Provider: `base_url`, literal `api_key`, `models` array. Model: `id`, `upstream_model`, `inputs` (`text`/`image`), `context_window`, `max_output_tokens`, `output_limit_field` (`""`/`max_tokens`/`max_completion_tokens`), `stream_usage`, `reasoning` (`off`/`low`/`high`/`max` → request params; `reasoning_effort` goes to ChatOpenAI, other keys go to `extra_body`). All fields are required with no defaults; invalid JSON/schema fails startup.
- `agent.model` and `agent.vision.model` select the system main and vision models from `models.json`; `agent.execution.{max_model_calls,max_concurrency,shell_timeout}`; `agent.mcp.allow` is the MCP authorization pattern list; `agent.mcp.{max_loaded,max_schema_bytes}` bound MCP tool loading.
- `rag.*` configures embeddings (`rag.api_key`, `rag.base_url`, `rag.model`, local ChromaDB under `paths.workspace`).

### Database and schema source of truth

MySQL via `aiomysql`.

`server/app/models.py` is the single source of truth for Mentorly tables. `init_db()` runs `SQLModel.metadata.create_all` at startup — creates missing tables but never alters existing ones. No migration scripts exist; drop and recreate the database after changing a column/table. Model-owned columns: `users.selected_model` (model id), `conversations.context_snapshot` (JSON context snapshot), `agent_runs.{input_tokens,output_tokens,reasoning_tokens,cached_tokens}`.

MySQL-specific conventions:
- Time columns use `UtcDateTime` (`server/app/core/database.py`): stored as UTC `DATETIME(6)`, read back as aware UTC.
- JSON columns use `sqlalchemy.JSON` and are not indexed — MySQL only indexes JSON through generated columns on a JSON path.
- UUID primary keys are `String(36)` holding the standard hyphenated uuid string.
- `pool_pre_ping` is intentionally off: SQLAlchemy's pymysql dialect calls `ping()` without arguments on PyMySQL >= 1.1, while aiomysql's async adapter requires the `reconnect` argument. `pool_recycle` handles stale connections instead.

### Session and auth conventions

Database session usage is intentionally split:
- `get_session()` — FastAPI dependency injection for request handlers (`server/app/core/database.py`, exposed via `server/app/api/deps.py::DbSession`), no auto-commit.
- `session_scope()` — background tasks / manual async context manager with auto-commit/rollback handling.

JWT middleware (`server/app/api/middleware/jwt.py`) validates the token and sets a request identity context. `server/app/core/security.py::get_current_user` reads that identity without querying the database (exposed via `server/app/api/deps.py::CurrentUser`). Business services use request-scoped sessions or background `session_scope()`.

### Shared conventions

- API responses use the `ok`/`fail` helpers in `server/app/api/response.py`, producing the `{code, message, data}` envelope.
- Ordinary business uses `api/routes/` → `services/{conversation,messages,attachments,runs}.py` → `repositories/{conversation,messages,attachments,runs}.py` / `models.py`; HTTP DTOs live in `schemas/`; knowledge-base use cases, indexes, and retrieval live in `rag/`. Do not add pass-through repository classes for simple existing queries.
- Independent `app/agent/` owns `execution/`, `llm.py`, `mcp/`, `sandbox.py`, `roles/`, `tools/`, and `prompts/`. It never imports `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`; allowed outside imports are `app/chat_records.py`, `config/{config,models}`, `core/{cancellation,logger}`, `storage/*`, and `rag/store.py`.
- Services prepare inputs, invoke Agent and persist events/results; `roles/tutor.py` directly assembles the single main Agent's complete middleware stack instead of sharing a middleware assembly helper.
- Upload storage, document retrieval, and shared workspace operations live in `storage/{files,documents,workspace}.py`; attachment message assembly and per-run LangChain history construction live in `app/agent/execution/history.py` as standard plain-string / OpenAI multimodal messages without random block IDs, retaining `reasoning_content` only for the active turn's tool-call loop.
- Chat uploads and generated working files live under paths derived from `server/config.yaml`. Agent skills are in `server/.agents/skills/` (mounted read-only at `/skills/`).

### Coding rules (from AGENTS.md — follow strictly)

- **Global design first**: before any change, read the full related end-to-end chain and design globally; no local patches or compatibility layers. When schema changes are needed, update the model and recreate the DB — no migration scripts.
- **Minimalism**: reject meaningless one-line pass-through wrappers, over-split single-function packages, and forwarding `__all__` boilerplate; delete redundant code/files as part of each change.
- **Tool declarations**: never pass `settings` or sub-config objects as function parameters to tools/tool clients; import the global config directly (`from app.config.config import settings`).
- **Function contracts**: every function/method (including async functions, internal helpers, closures) must have complete parameter/return type annotations and a concise Chinese docstring as its first line, e.g.:
  ```python
  async def build_messages(ctx: TutorInput) -> list[Message]:
      """构建完整的本轮消息列表（System + 历史 + 本轮 User）。"""
  ```
  Go code follows the same Chinese function-comment convention.
- **Commit convention**: short conventional prefixes (`feat:`, `fix:`, `refactor:`) with Chinese or English summaries; keep commits focused.
- Python: 4-space indent, type hints, snake_case modules, Google Python Style Guide.
- Frontend: `.tsx` functional components with hooks, TypeScript, Tailwind CSS, 2-space indent, PascalCase components, `useXxx.ts` hooks.
- No linter config is committed — validate with `npm run build` and `uv run --no-sync pytest -q`.

## Files worth reading first

1. `README.md` — quick start, system architecture, config reference, API examples
2. `AGENTS.md` — full coding/architecture rules and agent boundaries
3. `server/README.md` — backend system libraries, deployment and workspace details
4. `server/app/main.py` — FastAPI app construction, lifespan, middleware & router mounting
5. `server/app/api/router.py` & `server/app/api/deps.py` — route aggregation, probes & shared dependencies
6. `server/app/core/database.py` — database session dependencies
7. `server/app/core/security.py` — JWT auth resolution
8. `server/app/api/routes/chat.py` — chat SSE entrypoint
9. `server/app/services/runs.py`, `messages.py`, `conversation.py`, `attachments.py` — run lifecycle & chat domain services
10. `server/app/config/models.py` & `server/models.json` — model provider registry (strict validation, no defaults/env)
11. `server/app/agent/llm.py`, `token.py` & `server/app/agent/roles/tutor.py` — model catalog/client factory, one-shot input token estimate, 4-layer main agent assembly
12. `server/app/agent/execution/middleware.py` — unified `RunExecutionMiddleware` (scope, progress SSE, usage/context events, concurrent mutation guard, length truncation guard)
13. `server/app/chat_records.py` — shared read-only message/attachment records crossing the service ↔ agent boundary
14. `vite.config.ts` — frontend dev server, proxy, aliases
15. `server/app/models.py` — database schema source of truth
