# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Mentorly — single-agent AI learning/tutoring platform. Three services in one repo:
- `src/` — React 19 + TypeScript + Vite frontend (port 5173)
- `server/` — FastAPI + SQLModel + MySQL async backend (port 9999)
- `model-gate/` — Go 1.26 "ModelGate" OpenAI-compatible, user-scoped LLM gateway (port 9998)

Request path: browser → backend → ModelGate → upstream LLM providers. Backend and ModelGate share one MySQL schema; Redis is used only by ModelGate (per-user rate limiting and current-model selection); backend run events live in process memory. ModelGate owns provider connections, the explicit answer-model catalog with per-model capabilities and request params, token budgets, Usage, rate limiting and API key management. Backend owns auth/JWT, agents, conversations, attachments, knowledge base and learner profile.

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

### ModelGate (run from `model-gate/`)

Requires Go 1.26+. ModelGate reads `config.yaml`, `model.json` and `provider.json` from the process cwd.

```bash
cp config.example.yaml config.yaml        # gitignored
cp provider.example.json provider.json    # gitignored; fill in provider credentials
go run ./cmd/server                       # port 9998; needs MySQL + Redis
go test ./...                             # tests live under test/, not beside source
go test -race ./...
go test ./test/model -run TestGatewayRoutesLlamaModelBaseURLs -v   # single test
go vet ./...
gofmt -l .
go build ./...
```

Before starting, export `MODELGATE_JWT_SECRET` (must match backend `MENTORLY_JWT_SECRET`), `MODELGATE_KEY_ENCRYPTION_KEY` (>=32 bytes, read by ModelGate only), and provider credentials referenced by `provider.json` (`${ENV}` expansion).

### All services together

```bash
./script/dev-services.sh start     # ModelGate 9998 → backend 9999 → Vite 5173, waits for health
./script/dev-services.sh stop      # reverse order; append gateway | backend | frontend for one
./script/dev-services.sh restart
./script/dev-services.sh status
```

Logs/PIDs live in untracked `.dev-services/`; the script builds ModelGate into `.dev-services/modelgate` and starts the backend with `server/myvenv/bin/python -m app.main`.

### System-level dependencies (install before starting the service)

Agent-generated artifacts (PPT, DOCX, XLSX, PDF, video, audio, TTS) call system commands directly. Install per OS from `script/` (macOS Homebrew / Ubuntu apt) before launching:

```bash
bash script/install_system_deps.sh        # macOS / Ubuntu (do not run with sudo; it elevates per package)
```

Key commands: `ffmpeg`, `ffprobe`, `soffice` (LibreOffice), `pdftoppm`, `pdftotext`, `qpdf`, `pandoc`, `zip`, `curl`. macOS `soffice` is not on default `PATH` — add `/Applications/LibreOffice.app/Contents/MacOS` to `PATH`.

The scripts also install: root `node_modules` via `npm ci` (`pptxgenjs`, `react-icons`, `sharp` for the pptx skill), Playwright Chromium (ppt-master visual review), ppt-master extras outside `uv.lock` (`skia-pathops`, `uharfbuzz`, `cairosvg`, `edge-tts` via `uv pip install`; kept by `--inexact`), and the HyperFrames CLI.

### Database

```bash
cd server && docker compose up -d mysql redis   # MySQL 8.4 + Redis 7.4 (Redis is required by ModelGate)
```

Tables are created at startup: backend `init_db()` runs `SQLModel.metadata.create_all`; ModelGate creates `api_keys`/`usage_records` in the same schema. Neither alters existing tables. After changing a column type/length, drop and recreate the database (no migration scripts).

## High-Level Architecture

### Frontend (`src/`)

React 19 + TypeScript + Vite 7 + Tailwind CSS 4 + Radix UI; state via zustand + TanStack Query. Feature-domain folders:
- `src/App.tsx` — app shell; `src/components/layout/WorkspaceShell.tsx` — workspace layout
- `src/components/{api-keys,auth,chat,files,knowledge,layout,profile,ui,workspace}`
- `src/stores/{authStore,chatStore,workspaceStore}.ts` — client state
- `src/lib/{api,sse,queryClient,...}.ts` — HTTP/SSE clients and shared utilities
- `src/hooks/`, `src/types/`, `src/main.tsx`

No global component hierarchy — components are split by feature domain. `src/lib/sse.ts` parses incremental SSE events; `chatStore` tracks run state. `components/api-keys/ApiKeySecretDialog.tsx` only displays the one-time default API key returned on registration; there is no API-key management panel.

### Backend (`server/app/`)

Layered architecture plus an independent Agent engine:
- `main.py` — FastAPI app construction (`create_app()`), lifespan, CORS/JWT middleware, exception mapping, mounts `api_router`
- `core/` — shared infrastructure (`config.py`, `database.py`, `cancellation.py`, `logger.py`, `security.py`)
- `api/` — HTTP/SSE layer (`router.py`, `deps.py`, `response.py`, `middleware/jwt.py`, `routes/{auth,chat,knowledge,models,profile}.py`)
- `schemas/` — HTTP DTOs (`auth.py`, `chat.py`, `knowledge.py`, `models.py`, `profile.py`)
- `services/` — business rules & transactions:
  - `account.py` — register/login and default gateway API-key acquisition
  - `conversation.py` — conversations and output files
  - `messages.py` — message/turn persistence, history snapshot and message list
  - `attachments.py` — attachment upload, dedupe, download and extraction
  - `runs.py` — sole run orchestrator; `run_events.py` — `RunEventBus` in-process event hook
  - `learner_profile.py` — auto-generated read-only learner profile + background updater
  - `models.py` — ModelGate catalog/selection proxy; `TutorAgent` creates each run's LLM and runtime snapshot via `load_model_runtime`
- `repositories/{conversation,messages,attachments,runs}.py` — domain queries; services own transactions
- `models.py` — SQLModel schema for Mentorly tables (`api_keys`/`usage_records` owned by ModelGate, not mirrored)
- `rag/` — knowledge-base domain (`service.py`, `store.py`, `ingest.py`)
- `storage/` — disk files, document extraction/chunking, workspace utilities (`files.py`, `documents.py`, `workspace.py`)
- `agent/` — independent single-agent engine:
  - `compaction.py` — main-Agent `MainContextMiddleware` compaction, short anchors, 4-section summary and character-estimate fallback
  - `execution/` — `contracts.py`, `errors.py`, `stream.py`, `history.py`, `middleware/{observability,skill_read,tool_scope}.py`
  - `llm.py` — ModelGate catalog snapshot (`ModelRuntime`/`ModelCapabilities`) and thin standard `ChatOpenAI` factory
  - `mcp/` — `runtime.py`, `middleware.py`, `tools.py`
  - `sandbox.py` — virtual mounts, path/shell sandbox, process tracking
  - `roles/tutor.py` — assembles the single main Agent's prompt, tools, limits and middleware stack
  - `tools/` — `attachments.py`, `knowledge_search.py`, `vision.py`, `web_fetch.py`, `web_search.py`
  - `prompts/` — `loader.py`, `system.md`, `middleware/{skills,todo}.md`, `profile/extract.md`

### ModelGate (`model-gate/`)

Go 1.26 + Gin + GORM/MySQL + go-redis. Dependency direction is fixed: `router → handler → service → repository → mysql/redis`.
- `internal/router` — Gin engine, global middleware, routes (`/health`, `/api-keys/*` JWT, `/v1/*`).
- `internal/handler` — endpoint handlers, bounded JSON request parsing (rejects non-identity `Content-Encoding` and trailing JSON), DTOs; no repository access.
- `internal/middleware` — lifecycle/recovery, access log, CORS, optional `X-Run-ID` validation (not echoed), JWT/API-key auth, per-`user_id` rate limiting, identity context.
- `internal/service` — orchestration only: `ModelService` resolves the model → `protocol.Compile` (standard request parameters) → `token` budget check → `usage.Run` wrapping `protocol.Forward`; also `Auth`, `APIKey`, and `Usage` query services.
- `internal/protocol` — protocol and transport layer with three files: `provider.go`'s `Compile(spec, req)` turns the canonical `ChatRequest` into upstream JSON using the model's `model.json` `params` (`extra`, `reasoning[<mode>]`, `tool_choice`, `temperature`/`top_p` ranges) and validates reasoning/vision/output limits (request assembly only; no upstream call); `proxy.go`'s `Build` creates one reverse-proxy handler per model from `provider.json` connection config (shared per provider + base URL) and `Forward` constructs the outbound request (clears trailers/GetBody), injects provider credentials and optional session header, streams SSE, normalizes upstream non-2xx, and returns the transport result (`Completed`/`Err`/`Aborted`) (no token/usage logic); `response.go` provides the `{code,message,data}` envelope (`Success`/`Error`) for ordinary JSON endpoints plus `OpenAIError` and `NormalizeUpstreamError` for standard OpenAI endpoints (chat and model catalog/retrieve), shared by handler/middleware/router/usage. Provider differences live only in config (`base_url`, `api_key`, optional `session_header`, `model_base_urls`) and model params.
- `internal/token` — pure token management: context budget (`input_budget = int(context_window * (1 - safety_ratio)) - max_output_tokens`), configurable input/output estimation, provider usage normalization and standard OpenAI usage payload construction.
- `internal/usage` — stateless Usage recording: `Recorder.Run` wraps a forwarding callback with an observing response writer, normalizes/estimates usage, and inserts exactly one `completed` or `unknown` record per finished call; no pending rows, leases, heartbeats, replay, or recovery. It does not build outbound requests.
- `internal/repository` — persistence interfaces (`repository.go`); `internal/repository/{mysql,redis}` implements MySQL schema/CRUD and Redis fixed-window rate limit/current-model selection (`model:selection:<userID>`). Redis failures → 503 (`model selection unavailable` on select).
- `internal/config`, `internal/logger`, `internal/model` — config loading/validation, logging, shared structs/schema tags.

`protocol.Build` creates one forwarding handler per model (handlers with the same provider + base URL are shared) over one shared `http.Transport`. `provider.json` `session_header` (e.g. `x-opencode-session` for OpenCode Go) makes the proxy send a generated session header (`X-Run-ID` if present, else random). `model_base_urls` lets models under one provider listen on different ports; llama.cpp requires `llama-server --jinja` (multimodal also `--mmproj`).

### Request and run flow

- **Chat submission**: `POST /api/v1/conversations/{conversation_id}/runs` creates the user message and returns a run ID with status 202 after a single transaction; backend executes in a background task. Submission has no backend user/conversation lock; the frontend serializes per-conversation actions.
- **SSE**: `GET /api/v1/runs/{run_id}/events?after=N` reads `RunEventBus` (in-process memory) with integer event IDs; terminal `end` frame; late subscribers get a terminal frame reconstructed from the DB. `GET /api/v1/runs/stream` is a user-level queue. Single-process only — a backend restart does not replay interrupted shell commands.
- **Main agent**: There is a single main Agent with full workspace read/write and Shell access, business tools (knowledge search, web fetch/search, attachment tools, `review`), skills, MCP and context compaction. Shared public permissions live in `prompts/system.md`. Shell gets a minimal environment (no secrets).
- **Context compaction**: the main Agent mounts `MainContextMiddleware` (`agent/compaction.py`). It uses the standard `usage_metadata.input_tokens` observed from the most recent main-model response together with the catalog `input_budget` (a character-based estimate is used as the trigger fallback only before any usage is observed and is never pushed to SSE watermarks), applies `agent.context.{clear_tools_ratio,summarize_ratio,tool_results_keep,summarize_keep_messages,target_ratio}`, preserves short tool-call anchors and 4-section summaries, writes compacted state back via `Command` when modified, and reacts to a standard `context_length_exceeded` error with bounded clear/summarize retries; never persisted. The main Agent uses `agent.execution.max_model_calls` (`exit_behavior="error"`). All model calls (`review`, summaries, learner-profile extraction) are metered by ModelGate with no skip switch.
- **Agent workspace**: `sandbox.py` exposes the session workspace with relative paths (`attachments/`, `.temp/`, `output/`), mounts read-only `/skills/` (from `server/.agents/skills/`), and read-only `/memory/`. `SkillReadMiddleware` returns full content for `/skills/**/SKILL.md`; image/vision guidance uses `review`.
- **Learner profile**: never initialized at registration or first GET (`GET /api/v1/learner-profile` returns `{"profile": null}` until generated); no manual update route. After a truly completed and persisted run, `LearnerProfileUpdater` (per-user single-flight with pending merge) incrementally extracts a structured profile + graph and renders read-only `/memory/AGENTS.md`. Failed extraction keeps the previous profile/cursor.
- **Knowledge base**: personal collections + public corpus; embeddings call OpenCode Go directly (`OPENCODE_API_KEY`, outside chat Run Usage) and store in local ChromaDB. Public corpus manifest: `server/knowledge_base/manifest.json`; ingest command above.
- **MCP**: optional servers declared in `server/config/mcp.json`; absent file → no MCP loaded. Authorization via the flat `agent.mcp.allow` pattern list (empty by default).

### API boundaries

Backend route groups (`server/app/api/router.py`, `routes/*.py`):
- `/api/v1/auth/*`, `/api/v1/profile` — register, login, user profile (`routes/auth.py`)
- `/api/v1/learner-profile` — read-only structured learner profile with graph (`routes/profile.py`, `services/learner_profile.py`)
- `/api/v1/conversations`, `/api/v1/runs`, `/api/v1/attachments` — chat, SSE streaming, uploads, outputs, `GET /conversations/{id}/context` (`routes/chat.py`)
- `/api/v1/knowledge-bases` — personal knowledge-base collections, uploads and search (`routes/knowledge.py`)
- `/api/v1/models`, `/api/v1/models/select` — ModelGate catalog proxy and per-user model selection (`routes/models.py`)
- System: `/healthz`, `/readyz` (`api/router.py`)

Backend envelope: success `{"code": 0, "message": "ok", "data": ...}`; failure `code` is HTTP status × 100 (`api/response.py::fail`). Except register/login and health checks, all endpoints require `Authorization: Bearer <JWT>`.

ModelGate endpoints:
- JWT (`sub` = `user_id`, user must exist with `status=1`): `POST/GET /api-keys`, `GET/DELETE /api-keys/:id`, `PATCH /api-keys/:id/name`, `POST /api-keys/default`, `GET /v1/usage/runs/:run`, `POST /v1/usage/query` (max 100 `run_ids`).
- API Key (`mg_...`): `POST /v1/chat/completions` (rate-limited, SSE supported; full standard Chat Completions fields including `response_format`, penalties, `seed`, logprobs, `n`, `metadata`, `store`, `service_tier`, `stream_options`, `max_completion_tokens`, `stop`, `user`, `parallel_tool_calls`, plus extra passthrough), `GET /v1/models`, `GET /v1/models/*model` (standard OpenAI error body on all standard endpoints), `POST /v1/models/select`. There is no custom context estimate endpoint or context response header.
- ModelGate ordinary JSON envelope: success `code=0`, failure `code` is the HTTP status code (not ×100); `data=null`. Chat completions keeps OpenAI JSON/SSE on success and OpenAI error body `{"error":{"message":...,"type":...}}` (optional stable `code`) on failure; upstream non-2xx is normalized (3xx → 502 `upstream_error`).
- Model list items follow OpenAI `/v1/models` plus profile fields: `id/object/created/owned_by/max_input_tokens/max_output_tokens/image_inputs/image_tool_message/input_budget`, with top-level `current`.

### Model access contract (backend ↔ ModelGate)

- Each run reads one `GET /v1/models` snapshot and pins `current` + capabilities into an immutable `ModelRuntime`; switching models affects only later runs. `vision` chooses `build_multimodal_user_message` or `build_text_user_message` and builds `model.profile`; text-only models send image paths plus `review` guidance (`review` resolves its visual model from `agent.vision.model`, else the current model if vision-capable, else the first vision-capable catalog model).
- Backend calls ModelGate strictly through standard `ChatOpenAI` (standard fields such as `model`, `messages`, `stream`, `stream_usage=True`, `stream_options.include_usage`, `reasoning_effort`, `tools`, `temperature`, `top_p`, `max_completion_tokens`). Frontend `reasoning` modes `off`/`low`/`high`/`max` map to standard `reasoning_effort` `none`/`low`/`high`/`xhigh`. Model differences live only in ModelGate `model.json` `params`, never in backend code.
- Every physical chat request is metered. The backend sends the optional standard header `X-Run-ID` (default headers) for run correlation; ModelGate generates `call_id` internally per physical upstream call and echoes no custom call headers. There is no `X-Call-ID`/`X-Usage-Mode` contract; all previously custom headers and endpoints are removed.
- Backend never persists, aggregates or queries Usage; `AgentRun`/`Message` have no usage/token columns and `RunResp`/`MessageResp` carry no usage fields. ModelGate owns `usage_records`.
- Default user key: registration commits the user, then backend calls `POST /api-keys/default` with a user JWT (`services/account.py::resolve_user_api_key`); ModelGate locks the user row, atomically stores hash + AES-256-GCM ciphertext (`api_keys.encrypted_api_key`) and returns the plaintext default key. Backend keeps it in memory only for model clients and never reads/decrypts `api_keys`. Registration still succeeds if the gateway write fails; the first model request retries default-key creation.

## Persistence, Config, and Conventions

### Configuration

Backend runtime config comes from tracked `server/config.yaml` (no `.env` loading). Key groups: `app`, `database`, `jwt`, `security`, `model_gate`, `rag`, `agent`, `search`, `paths`, `logging`, `attachments`. Non-empty env overrides: `MENTORLY_DB_URL`, `MENTORLY_JWT_SECRET`, `MENTORLY_CORS_ORIGINS`, `MENTORLY_SEARCH_API_KEY`, `OPENCODE_API_KEY` (RAG embeddings). `paths.*` are relative to `server/`.

- `model_gate.base_url` is the SDK base ending in `/v1` (e.g. `http://127.0.0.1:9998/v1`); the root URL for `/api-keys/default` is derived by stripping `/v1`. `database.url` must point to the same MySQL schema as ModelGate.
- `agent.context.*` controls main-Agent compaction thresholds (`target_ratio` is the re-summarize cooldown); `agent.execution.{max_model_calls,max_concurrency,shell_timeout}`; `agent.vision.model` is the optional `review` override.
- `rag.*` configures embeddings (default `https://opencode.ai/inference/go/openai/v1`, `qwen3-embedding-8b`, local ChromaDB under `paths.workspace`).

ModelGate config (read from cwd):
- `config.yaml` (gitignored; from `config.example.yaml`): `app.server.host/port`, `app.jwt.secret_key` (`${MODELGATE_JWT_SECRET}`; missing → startup fails), `app.api_key.user_requests_per_minute`, `app.token.safety_ratio`, `app.upstream.request_timeout_seconds` (default 300), `database.mysql.*` (same schema as backend), `database.redis.*`. `MODELGATE_KEY_ENCRYPTION_KEY` (>=32 bytes, env only, validated at startup) encrypts/decrypts the default key and exists on ModelGate only.
- `model.json` (tracked): top-level `default`; `providers.<vendor>.<model-id>` with `context`, `output`, optional `vision` (default false), `default_reasoning` (used when `reasoning_effort` is omitted), optional `estimate` (`ascii_chars_per_token`, `non_ascii_tokens_per_char`, `image_tokens`, `message_overhead_tokens`; defaults `4`, `1.5`, `1024`, `12`), and unified `params`. Public model ID is sent upstream as `model` (no alias/upstream override). `params` supports `extra` (static top-level fields added to every request), `reasoning` (maps each standard `reasoning_effort` mode to fields; missing mode adds nothing), `tool_choice: false` (omit `auto`, remove `tools` for `none`, reject forced tool choices), and `temperature`/`top_p` clamp ranges (defaults `[0,2]`, `[0,1]`). Startup validates modes/ranges/types/estimate values and rejects overriding core request fields.
- `provider.json` (gitignored; from `provider.example.json`): `base_url`, `api_key` (empty allowed for local unauthenticated endpoints), optional `session_header` (valid HTTP header name; proxy generates value from `X-Run-ID` or random), optional `model_base_urls` (per-model `base_url` override). `base_url`/`api_key`/`model_base_urls` support `${ENV}`; only providers referenced by `model.json` are validated/expanded; `model_base_urls` referencing an unknown model fails startup.
- Current registered catalog: `opencode-go` (`deepseek-v4.1-flash` default, `deepseek-v4.1-flash-fast`), `nvidia` (`nvidia/nemotron-3.5-super-vl-120b-a12b`, `minimaxai/minimax-m3.1-flash`, `stepfun-ai/step-5-preview`), `llama` (`gemma4` vision, `qwen3-coder-30b` text). NVIDIA's `nvidia/nemotron-3-ultra-550b-a55b` is not registered (NIM schema lacks `tools`/`tool_choice`).

### Database and schema source of truth

MySQL via `aiomysql` (backend) / GORM (ModelGate).

`server/app/models.py` is the single source of truth for Mentorly tables; `api_keys` and `usage_records` are owned by ModelGate in the same MySQL schema and are not mirrored by Mentorly models; every API Key is isolated by `user_id`. `init_db()` runs `SQLModel.metadata.create_all` at startup — creates missing tables but never alters existing ones. No migration scripts exist; drop and recreate the database after changing a column/table.

MySQL-specific conventions:
- Time columns use `UtcDateTime` (`server/app/core/database.py`): stored as UTC `DATETIME(6)`, read back as aware UTC.
- JSON columns use `sqlalchemy.JSON` and are not indexed — MySQL only indexes JSON through generated columns on a JSON path.
- UUID primary keys are `String(36)` holding the standard hyphenated uuid string.
- `pool_pre_ping` is intentionally off: SQLAlchemy's pymysql dialect calls `ping()` without arguments on PyMySQL >= 1.1, while aiomysql's async adapter requires the `reconnect` argument. `pool_recycle` handles stale connections instead.

ModelGate tables:
- `api_keys`: `user_id` varchar(191), `name` varchar(100), `key_prefix` varchar(20), `key_hash` char(64) unique, `encrypted_api_key`, `status` (1 active/0 revoked), `expires_at` nullable, `created_at`; index `(user_id, status)`. Keys look like `mg_` + 32 random bytes, base64url; only prefix + SHA-256 hash stored.
- `usage_records`: append-only terminal records written once after each call: `user_id` + `api_key_id`, `run_id`, `call_id` (plain correlation field, not unique), `request_id`, `model`, `provider`, `status` completed/unknown, `usage_source` provider/estimated/unknown, `streaming`, token columns (`input_tokens`, `output_tokens`, `total_tokens`, `cached_tokens`, `reasoning_tokens`), `created_at`; index `(user_id, run_id)`. No pending status, lease, request hash, or replay snapshot.
- `users` is owned by Mentorly; ModelGate only reads `status`.

### Session and auth conventions

Database session usage is intentionally split:
- `get_session()` — FastAPI dependency injection for request handlers (`server/app/core/database.py`, exposed via `server/app/api/deps.py::DbSession`), no auto-commit.
- `session_scope()` — background tasks / manual async context manager with auto-commit/rollback handling.

JWT middleware (`server/app/api/middleware/jwt.py`) validates the token and sets a request identity context. `server/app/core/security.py::get_current_user` reads that identity without querying the database (exposed via `server/app/api/deps.py::CurrentUser`). Business services use request-scoped sessions or background `session_scope()`.

### Shared conventions

- API responses use the `ok`/`fail` helpers in `server/app/api/response.py`, producing the `{code, message, data}` envelope. ModelGate uses `internal/protocol` equivalents.
- Ordinary business uses `api/routes/` → `services/{conversation,messages,attachments,runs}.py` → `repositories/{conversation,messages,attachments,runs}.py` / `models.py`; HTTP DTOs live in `schemas/`; knowledge-base use cases, indexes, and retrieval live in `rag/`. Do not add pass-through repository classes for simple existing queries.
- Independent `app/agent/` owns `compaction.py`, `execution/`, `llm.py`, `mcp/`, `sandbox.py`, `roles/`, `tools/`, and `prompts/`. It does not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`.
- Services prepare inputs, invoke Agent and persist events/results; `roles/tutor.py` directly assembles the single main Agent's complete middleware stack instead of sharing a middleware assembly helper.
- Upload storage, document retrieval, and shared workspace operations live in `storage/{files,documents,workspace}.py`; attachment message assembly and per-run LangChain history construction live in `app/agent/execution/history.py` using the run LLM's catalog capabilities, with framework media offload/filtering in `model.profile`.
- Chat uploads and generated working files live under paths derived from `server/config.yaml`. Agent skills are in `server/.agents/skills/` (mounted read-only at `/skills/`).
- ModelGate layering is strict: handlers never touch repositories; `internal/protocol` holds request assembly, forwarding and response protocol helpers; per-model request params live in `model.json`, never in code.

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
- No linter config is committed — validate with `npm run build`, `uv run --no-sync pytest -q`, and `go vet ./... && go test ./...`.

## Files worth reading first

1. `README.md` — quick start, system architecture, config reference, API examples
2. `AGENTS.md` — full coding/architecture rules and detailed ModelGate/agent boundaries
3. `server/README.md` — backend system libraries, deployment, workspace and history-compaction details
4. `model-gate/README.md` — ModelGate architecture, auth, DB contract, provider/model config, request behavior
5. `server/app/main.py` — FastAPI app construction, lifespan, middleware & router mounting
6. `server/app/api/router.py` & `server/app/api/deps.py` — route aggregation, probes & shared dependencies
7. `server/app/core/database.py` — database session dependencies
8. `server/app/core/security.py` — JWT auth resolution
9. `server/app/api/routes/chat.py` — chat SSE entrypoint
10. `server/app/services/runs.py`, `messages.py`, `conversation.py`, `attachments.py` — run lifecycle & chat domain services
11. `server/app/agent/llm.py` & `server/app/agent/roles/tutor.py` — ModelGate runtime snapshot/client and main agent assembly
12. `server/app/agent/compaction.py` — `MainContextMiddleware` compaction
13. `model-gate/internal/protocol/{provider,proxy,response}.go`, `internal/token/context.go`, `internal/usage/usage.go` & `response.go` — request assembly, forwarding, response protocol, token management, and stateless usage statistics
14. `model-gate/internal/service/model.go` — ModelService chat orchestration
15. `model-gate/model.json` & `provider.example.json` — model catalog/params and provider connections
16. `vite.config.ts` — frontend dev server, proxy, aliases
17. `server/app/models.py` — database schema source of truth
