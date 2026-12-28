# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Mentorly — single-agent AI learning/tutoring platform. Two services in this repo:
- `src/` — React 19 + TypeScript + Vite frontend (port 5173)
- `server/` — FastAPI + SQLModel + MySQL async backend (port 9999)

Request path: browser → backend → any OpenAI-compatible LLM endpoint configured in `server/config.yaml` under `llm:` (supports OpenAI / DeepSeek / OpenRouter / Ollama / vLLM or any self-hosted compatible service) → model endpoint. Mentorly has no embedded model gateway code. Backend run events live in process memory. Backend owns auth/JWT, agents, conversations, attachments, knowledge base and learner profile.

## 模型调用边界（硬性规范，禁止违背）

Mentorly 只负责**使用标准 OpenAI 协议调用模型**：通过标准 `openai.AsyncOpenAI`（模型目录发现）与 `ChatOpenAI`（对话流式/非流式调用）发送标准 OpenAI 请求，并原样消费响应中的标准字段。**Token 的管理与统计、上下文估算与预算控制全部由上游 OpenAI 兼容模型服务负责，不是 Mentorly 的职责。**

- **上游模型服务负责（Mentorly 不得在本地实现）**：模型转发与协议归一化、API Key 与限流、Token 计量与 Usage 持久化/聚合/计费、上下文 Token 估算与预算控制。
- **Mentorly 只允许**：通过标准 `llm:` 配置（`base_url`、`api_key`、`model`）调用 `/v1/models` 与 `/v1/chat/completions`；原样透传响应中的标准 `usage` 与可选目录元数据（观测日志、界面展示、SSE `context` 事件、`GET /conversations/{id}/context`）；对标准错误（`context_length_exceeded`、`finish_reason=length`、429 等）做错误归类与提示。
- **严禁在 Mentorly 新增或恢复**：本地 tokenizer/Token 计数、中英文字符数→Token 估算（包括兜底估算）；上下文窗口或输入预算的本地计算；阈值/比例配置（如 `agent.context.*`）；清理/摘要/压缩中间件（如 `MainContextMiddleware`、`compaction.py`）；Usage/Token 的本地累计、聚合或持久化（`AgentRun`/`Message` 不加 token/usage 列，`RunResp`/`MessageResp` 不加用量字段）；针对单一模型的硬编码优化。
- 需要 Token 预算或上下文控制时，在上游模型服务侧实现；Mentorly 只消费其标准协议返回值。任何 Agent 修改都必须保持该边界。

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
uv run --no-sync python -m app.rag.ingest   # ingest public corpus from knowledge_base/manifest.json
```

- Requires Python `>=3.13`; pytest uses `asyncio_mode = "auto"`.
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

Logs/PIDs live in untracked `.dev-services/`; the script starts the backend with `server/.venv/bin/python` (falling back to `server/myvenv/bin/python`). Configure the OpenAI-compatible LLM endpoint under `llm:` in `server/config.yaml`.

### System-level dependencies (install before starting the service)

Agent-generated artifacts (PPT, DOCX, XLSX, PDF, video, audio, TTS) call system commands directly. Install per OS from `script/` (macOS Homebrew / Ubuntu apt) before launching:

```bash
bash script/install_system_deps.sh        # macOS / Ubuntu (do not run with sudo; it elevates per package)
```

Key commands: `ffmpeg`, `ffprobe`, `soffice` (LibreOffice), `pdftoppm`, `pdftotext`, `qpdf`, `pandoc`, `zip`, `curl`. macOS `soffice` is not on default `PATH` — add `/Applications/LibreOffice.app/Contents/MacOS` to `PATH`.

The scripts also install: root `node_modules` via `npm ci` (`pptxgenjs`, `react-icons`, `sharp` for the pptx skill), Playwright Chromium (ppt-master visual review), ppt-master extras outside `uv.lock` (`skia-pathops`, `uharfbuzz`, `cairosvg`, `edge-tts` via `uv pip install`; kept by `--inexact`), and the HyperFrames CLI.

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
- `core/` — shared infrastructure (`config.py`, `database.py`, `cancellation.py`, `logger.py`, `security.py`)
- `api/` — HTTP/SSE layer (`router.py`, `deps.py`, `response.py`, `middleware/jwt.py`, `routes/{auth,chat,knowledge,models,profile}.py`)
- `schemas/` — HTTP DTOs (`auth.py`, `chat.py`, `knowledge.py`, `models.py`, `profile.py`)
- `services/` — business rules & transactions:
  - `account.py` — register/login and user account management
  - `conversation.py` — conversations and output files
  - `messages.py` — message/turn persistence, history snapshot and message list
  - `attachments.py` — attachment upload, dedupe, download and extraction
  - `runs.py` — sole run orchestrator; `run_events.py` — `RunEventBus` in-process event hook
  - `learner_profile.py` — auto-generated read-only learner profile + background updater
  - `models.py` — discovers models via standard `/v1/models` (`fetch_model_catalog`) and manages per-user model selection
- `repositories/{conversation,messages,attachments,runs}.py` — domain queries; services own transactions
- `models.py` — SQLModel schema for Mentorly tables
- `rag/` — knowledge-base domain (`service.py`, `store.py`, `ingest.py`)
- `storage/` — disk files, document extraction/chunking, workspace utilities (`files.py`, `documents.py`, `workspace.py`)
- `agent/` — independent single-agent engine:
  - `execution/` — `contracts.py`, `errors.py`, `stream.py`, `history.py`, `middleware.py` (`RunExecutionMiddleware`)
  - `llm.py` — standard `openai.AsyncOpenAI.models.list()` catalog discovery and `ChatOpenAI` factory (`create_chat_model`, thin generic `ReasoningChatOpenAI`)
  - `mcp/` — `runtime.py`, `middleware.py`, `tools.py`
  - `sandbox.py` — virtual mounts, path/shell sandbox, process tracking
  - `roles/tutor.py` — assembles the single main Agent's plain-string prompt, native tools, limits and 4-layer middleware stack
  - `tools/` — `workspace.py`, `attachments.py`, `knowledge_search.py`, `vision.py`, `web_fetch.py`, `web_search.py`
  - `prompts/` — `loader.py`, `system.md`, `profile/extract.md`

### Request and run flow

- **Chat submission**: `POST /api/v1/conversations/{conversation_id}/runs` creates the user message and returns a run ID with status 202 after a single transaction; backend executes in a background task. Submission has no backend user/conversation lock; the frontend serializes per-conversation actions.
- **SSE**: `GET /api/v1/runs/{run_id}/events?after=N` reads `RunEventBus` (in-process memory) with integer event IDs; terminal `end` frame; late subscribers get a terminal frame reconstructed from the DB. `GET /api/v1/runs/stream` is a user-level queue. Single-process only — a backend restart does not replay interrupted shell commands.
- **Main agent**: There is a single main Agent with full workspace read/write and Shell access, business tools (knowledge search, web fetch/search, attachment tools, `review`), skills and MCP. Shared public permissions live in `prompts/system.md`. Shell gets a minimal environment (no secrets).
- **Token & context boundary**: The upstream OpenAI-compatible LLM service owns token estimation, context budget enforcement (`context_length_exceeded`) and usage accounting; Mentorly never estimates tokens, calculates budgets, or compacts/summarizes history. Mentorly only forwards standard response `usage` and catalog `input_budget`/`context_window` for logs, display and SSE `context` events, and classifies standard errors (`context_length_exceeded`, `finish_reason=length`) for user-facing messages. The main Agent uses `agent.execution.max_model_calls` (`exit_behavior="error"`). All model calls (`review`, learner-profile extraction) go through the same configured upstream service with no skip switch.
- **Agent workspace**: `sandbox.py` exposes the session workspace with relative paths (`attachments/`, `.temp/`, `output/`), mounts read-only `/skills/` (from `server/.agents/skills/`), and read-only `/memory/`. Native workspace tools (`app/agent/tools/workspace.py`) return up to 500 lines by default (1000 lines for `/skills/**`); image/vision guidance uses `review`.
- **Learner profile**: never initialized at registration or first GET (`GET /api/v1/learner-profile` returns `{"profile": null}` until generated); no manual update route. After a truly completed and persisted run, `LearnerProfileUpdater` (per-user single-flight with pending merge) calls the user's active model with `reasoning="off"` to incrementally extract a structured profile + graph and render read-only `/memory/AGENTS.md`. Failed extraction keeps the previous profile/cursor.
- **Knowledge base**: personal collections + public corpus; embeddings call OpenCode Go directly (`OPENCODE_API_KEY`, outside chat Run Usage) and store in local ChromaDB. Public corpus manifest: `server/knowledge_base/manifest.json`; ingest command above.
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

- Mentorly connects to any OpenAI-compatible endpoint via `llm.{base_url,api_key,model,timeout_seconds,max_retries}` in `server/config.yaml` (env overrides `MENTORLY_LLM_BASE_URL`, `MENTORLY_LLM_API_KEY`, `MENTORLY_LLM_MODEL`).
- `GET /api/v1/models` discovers models via standard `openai.AsyncOpenAI.models.list()` and overlays Mentorly's per-user model selection; `POST /api/v1/models/select` saves that local selection and all chat requests send the selected model explicitly.
- Each run calls `app/agent/llm.py::create_chat_model` using standard `ChatOpenAI` (`model`, `base_url`, `api_key`, `stream_usage=True`, standard `reasoning_effort`, optional `X-Run-ID` header). A thin ~35-line generic subclass (`ReasoningChatOpenAI`) preserves `reasoning_content` in responses/stream chunks, normalizes plain-text blocks to strings, and round-trips `reasoning_content` only within the active turn's tool-call loop.
- The upstream OpenAI-compatible LLM service owns all token estimation, context budget enforcement and usage accounting; Mentorly does not maintain local token estimators, context thresholds, compactions or summaries. Usage and budget fields are only forwarded for display and SSE `context` events.

## Persistence, Config, and Conventions

### Configuration

Backend runtime config comes from tracked `server/config.yaml` (no `.env` loading). Key groups: `app`, `database`, `jwt`, `security`, `llm`, `rag`, `agent`, `search`, `paths`, `logging`, `attachments`. Non-empty env overrides: `MENTORLY_DB_URL`, `MENTORLY_JWT_SECRET`, `MENTORLY_CORS_ORIGINS`, `MENTORLY_LLM_BASE_URL`, `MENTORLY_LLM_API_KEY`, `MENTORLY_LLM_MODEL`, `MENTORLY_SEARCH_API_KEY`, `OPENCODE_API_KEY` (RAG embeddings). `paths.*` are relative to `server/`.

- `llm` configures any OpenAI-compatible endpoint (`base_url`, `api_key`, `model`, `timeout_seconds`, `max_retries`); the model catalog and all token/context policy live on the upstream OpenAI-compatible LLM service.
- `agent.execution.{max_model_calls,max_concurrency,shell_timeout}`; `agent.vision.model` is the optional `review` override; `agent.mcp.allow` is the MCP authorization pattern list.
- `rag.*` configures embeddings (default `https://opencode.ai/inference/go/openai/v1`, `qwen3-embedding-8b`, local ChromaDB under `paths.workspace`).

### Database and schema source of truth

MySQL via `aiomysql`.

`server/app/models.py` is the single source of truth for Mentorly tables. `init_db()` runs `SQLModel.metadata.create_all` at startup — creates missing tables but never alters existing ones. No migration scripts exist; drop and recreate the database after changing a column/table.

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
- Independent `app/agent/` owns `execution/`, `llm.py`, `mcp/`, `sandbox.py`, `roles/`, `tools/`, and `prompts/`. It does not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`.
- Services prepare inputs, invoke Agent and persist events/results; `roles/tutor.py` directly assembles the single main Agent's complete middleware stack instead of sharing a middleware assembly helper.
- Upload storage, document retrieval, and shared workspace operations live in `storage/{files,documents,workspace}.py`; attachment message assembly and per-run LangChain history construction live in `app/agent/execution/history.py` as standard plain-string / OpenAI multimodal messages without random block IDs, retaining `reasoning_content` only for the active turn's tool-call loop.
- Chat uploads and generated working files live under paths derived from `server/config.yaml`. Agent skills are in `server/.agents/skills/` (mounted read-only at `/skills/`).

### Coding rules (from AGENTS.md — follow strictly)

- **Global design first**: before any change, read the full related end-to-end chain and design globally; no local patches or compatibility layers. When schema changes are needed, update the model and recreate the DB — no migration scripts.
- **Minimalism**: reject meaningless one-line pass-through wrappers, over-split single-function packages, and forwarding `__all__` boilerplate; delete redundant code/files as part of each change.
- **Tool declarations**: never pass `settings` or sub-config objects as function parameters to tools/tool clients; import the global config directly (`from app.core.config import settings`).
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
10. `server/app/agent/llm.py` & `server/app/agent/roles/tutor.py` — standard OpenAI client factory and 4-layer main agent assembly
11. `server/app/agent/execution/middleware.py` — unified `RunExecutionMiddleware` (scope, progress SSE, usage log, concurrent mutation guard, length truncation guard)
12. `vite.config.ts` — frontend dev server, proxy, aliases
13. `server/app/models.py` — database schema source of truth
