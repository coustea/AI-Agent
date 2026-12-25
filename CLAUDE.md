# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project Overview

Mentorly — multi-agent AI learning tutoring platform. Full-stack monorepo:
- `src/` — React 19 + TypeScript + Vite frontend (port 5173)
- `server/` — FastAPI + SQLModel + MySQL async backend (port 9999)

The backend exposes a tutor chat service (SSE streaming), auth, profile, and chat history. Domains that once existed (`resource`, `path`, `video-render`) have been removed — do not reference or recreate them.

## Common Commands

### Frontend (run from repo root)

```bash
npm install
npm run dev            # Vite dev server, port 5173
npm run build          # tsc -b && vite build — main frontend validation path
npm run preview
npm test               # vitest run src
npm run typecheck      # tsc -b --noEmit
```

`vite.config.ts` proxies `/api`, `/healthz`, `/readyz` to `http://127.0.0.1:9999` by default, overridable with `VITE_API_TARGET`. Path alias: `@` → `./src`.

Frontend tests live alongside components (e.g. `src/components/chat/__tests__/display.test.ts`) and run with `npm test`.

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
```

- Requires Python `>=3.13`.
- Service + skill execution use `"$SERVER_PYTHON" -m app.main` or `UV_PROJECT_ENVIRONMENT=myvenv uv run --no-sync` to avoid `uv run` syncing and deleting skill libraries outside the lockfile.
- FastAPI docs/Swagger UI at `http://127.0.0.1:9999/docs`.
- Health checks: `/healthz`, `/readyz`.

### System-level dependencies (install before starting the service)

Agent-generated artifacts (PPT, DOCX, XLSX, PDF, video, audio, TTS) call system commands directly. Install per OS from `script/` (macOS Homebrew / Ubuntu apt) before launching:

```bash
bash script/install_system_deps.sh        # macOS / Ubuntu (do not run with sudo; it elevates per package)
```

Key commands: `ffmpeg`, `ffprobe`, `soffice` (LibreOffice), `pdftoppm`, `pdftotext`, `qpdf`, `pandoc`, `zip`, `curl`. macOS `soffice` is not on default `PATH` — add `/Applications/LibreOffice.app/Contents/MacOS` to `PATH`.

The scripts also install: root `node_modules` via `npm ci` (`pptxgenjs`, `react-icons`, `sharp` for the pptx skill), Playwright Chromium (ppt-master visual review), ppt-master extras outside `uv.lock` (`skia-pathops`, `uharfbuzz`, `cairosvg`, `edge-tts` via `uv pip install`; kept by `--inexact`), and the HyperFrames CLI.

### Database

```bash
cd server && docker compose up -d mysql   # start MySQL
```

Tables are created by `SQLModel.metadata.create_all` at startup via `init_db()` — it creates missing tables but never alters existing ones. After changing a column type/length, drop and recreate the database.

## High-Level Architecture

### Frontend (`src/`)

React 19 + TypeScript + Vite. Organized by feature domain:
- `src/App.tsx` — app shell
- `src/components/{auth,chat,files,layout,profile,ui,workspace}` — feature components
- `src/hooks/` — shared hooks
- `src/lib/` — shared utilities
- `src/types/` — TypeScript types
- `src/main.tsx` — entry

Routing/proxy: Vite dev server proxies API to the backend. No global component hierarchy — components are split by feature domain.

### Backend (`server/app/`)

Standard layered architecture + independent Agent engine under `server/app/`:
- `main.py` — FastAPI app construction (`create_app()`), lifespan, CORS/JWT middleware, exception handlers, mounts `api_router`
- `core/` — shared infrastructure (`config.py`, `database.py`, `logger.py`, `security.py`)
- `api/` — HTTP/SSE layer (`router.py`, `deps.py`, `response.py`, `middleware/jwt.py`, `routes/{auth,chat,profile}.py`)
- `schemas/` — HTTP request/response DTOs (`auth.py`, `chat.py`, `profile.py`)
- `services/` — business rules & transactions (`account.py`, `chat.py`, `runs.py`)
- `rag/` — knowledge-base domain package (`service.py`, `store.py`, `ingest.py`)
- `models.py` & `repositories/chat.py` — SQLModel schema and chat queries. ModelGate signs all API keys and checks active users.
- `storage/` — disk files, document extraction/chunking, workspace utilities (`files.py`, `documents.py`, `workspace.py`)
- `agent/` — independent multi-agent engine: `execution/` (`contracts.py`, `errors.py`, `stream.py`, `middleware/`), `llm.py` (ModelGate snapshot, model client, context estimate & protocol adaptation), `mcp/` (`runtime.py`, `middleware.py`, `tools.py`), `sandbox.py`, `roles/` (`tutor.py`, `explorer.py`, `worker.py`), `tools/`, `prompts/` (`loader.py` + `roles/`, `middleware/`, `profile/` templates)

### API boundaries

Route grouping (defined in `server/app/api/router.py` and `server/app/api/routes/*.py`):
- `/api/v1/auth/*`, `/api/v1/profile` — register, login, user profile (`api/routes/auth.py`)
- `/api/v1/learner-profile` — read-only structured learner profile with graph, auto-generated from completed chats (`api/routes/profile.py`, `services/learner_profile.py`); no manual update route or default initialization
- `/api/v1/conversations`, `/api/v1/runs`, `/api/v1/attachments` — chat, SSE streaming, uploads (`api/routes/chat.py`)
- `/api/v1/knowledge-bases` — personal knowledge base collections, uploads and search (`api/routes/knowledge.py`)
- `/api/v1/models`, `/api/v1/models/select` — ModelGate catalog proxy and user model selection (`api/routes/models.py`)
- System: `/healthz`, `/readyz` (`api/router.py`)

Unified response envelope: success `{"code": 0, "message": "ok", "data": ...}`; failure `code` is HTTP status × 100. Except register/login and health checks, all endpoints require `Authorization: Bearer <JWT>`.

## Persistence, Config, and Conventions

### Configuration

Backend runtime configuration comes from the tracked `server/config.yaml`. Required: `database.url` (`mysql+aiomysql://...`, pointing to the same MySQL schema as ModelGate), `jwt.secret_key`, and `model_gate.base_url` (SDK base ending in `/v1`; the root URL for `/api-keys/default` is derived by stripping `/v1`). ModelGate alone reads `MODELGATE_KEY_ENCRYPTION_KEY` (set on ModelGate only) to encrypt and decrypt each user's default API Key stored in its `api_keys` table; each Key is scoped to its own user. Mentorly obtains only the current user's default Key plaintext through the JWT-authenticated `POST /api-keys/default` endpoint. ModelGate alone owns the registered answer-model catalog, per-model capabilities, current-model selection, context/output limits and each model's own request parameters in `model.json`; `GET /v1/models` returns configured models, `current`, and each model's `vision`/`context_window`/`max_output_tokens`/`input_budget`, and `POST /v1/models/select` updates the selection. Each run reads one catalog snapshot before building history, pins the gateway's current model and capabilities at submit time, selects the multimodal or text-only message builder from `vision`, builds `model.profile` from the same capabilities, and sends one canonical request (`messages`, `stream`, `tools`, optional `tool_choice`, explicit `reasoning`); text-only models receive image paths plus `review` guidance, while multimodal models receive standard image blocks and may still call `review`; ModelGate compiles per-model output limits and parameters from `model.json`, and local `llm_options`/capability switches do not exist. ModelGate owns provider connections (`provider.json`), model catalog and per-model request parameters (`model.json`), Usage, rate limiting and API Key management, and there is no project token. `/api-keys` and `/v1/usage/*` authenticate with JWT; `/v1/chat/completions`, `/v1/models` and `/v1/models/select` authenticate with the user's API Key. The LLM client always receives that user's `mg_` API key; JWT is never used as a model credential. Optional MCP servers are declared in `server/config/mcp.json`; no MCP is loaded while that file is absent.

### Database and schema source of truth

MySQL via `aiomysql`.

`server/app/models.py` is the single source of truth for Mentorly tables; `api_keys` and `usage_records` are owned by ModelGate in the MySQL schema and are not mirrored by Mentorly models; every API Key is isolated by `user_id`. `init_db()` runs `SQLModel.metadata.create_all` at startup — creates missing tables but never alters existing ones. After changing a column type or length, drop and recreate the database.

MySQL-specific conventions:
- Time columns use `UtcDateTime` (`server/app/core/database.py`): stored as UTC `DATETIME(6)`, read back as aware UTC.
- JSON columns use `sqlalchemy.JSON` and are not indexed — MySQL only indexes JSON through generated columns on a JSON path.
- UUID primary keys are `String(36)` holding the standard hyphenated uuid string.
- `pool_pre_ping` is intentionally off: SQLAlchemy's pymysql dialect calls `ping()` without arguments on PyMySQL >= 1.1, while aiomysql's async adapter requires the `reconnect` argument. `pool_recycle` handles stale connections instead.

### Session and auth conventions

Database session usage is intentionally split:
- `get_session()` — FastAPI dependency injection for request handlers (`server/app/core/database.py`, exposed via `server/app/api/deps.py::DbSession`)
- `session_scope()` — background tasks / manual async context manager with commit/rollback handling

JWT middleware (`server/app/api/middleware/jwt.py`) validates the token and sets a request identity context. `server/app/core/security.py::get_current_user` reads that identity without querying the database (exposed via `server/app/api/deps.py::CurrentUser`). Business services use request-scoped sessions or background `session_scope()`.

### Shared backend conventions

- API responses use the `ok`/`fail` helpers in `server/app/api/response.py`, producing the `{code, message, data}` envelope.
- Ordinary business uses `api/routes/` → `services/` → `repositories/chat.py` / `models.py`; HTTP DTOs live in `schemas/`; knowledge-base use cases, indexes, and retrieval live in `rag/`.
- Independent `app/agent/` owns `execution/`, `model/`, `mcp/`, `sandbox.py`, `roles/`, `tools/`, and `prompts/`. It does not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`.
- Services prepare inputs, invoke Agent and persist events/results; each role module (`roles/tutor.py`, `roles/explorer.py`, `roles/worker.py`) directly assembles its complete middleware stack instead of sharing a middleware assembly helper.
- Upload storage, document retrieval, and shared workspace operations live in `storage/{files,documents,workspace}.py`; attachment message assembly lives in `services/chat.py` using standard LangChain content blocks, with framework media offload/filtering and catalog capabilities in `model.profile`.
- Chat uploads and generated working files live under paths derived from `server/config.yaml`.
- Python code: 4-space indent, type hints, snake_case modules, Google Python Style Guide.
- Frontend `.tsx` files: React functional components with hooks, TypeScript.

## Files worth reading first

1. `README.md` — system-level dependencies and deployment overview
2. `server/README.md` — backend system libraries, configuration, startup, API & test commands
3. `server/app/main.py` — FastAPI app construction, lifespan, middleware & router mounting
4. `server/app/api/router.py` & `server/app/api/deps.py` — route aggregation, probes & shared dependencies
5. `server/app/core/database.py` — database session dependencies
6. `server/app/core/security.py` — JWT auth resolution
7. `server/app/api/routes/chat.py` — chat SSE entrypoint
8. `server/app/services/runs.py` & `server/app/services/chat.py` — run lifecycle & chat service orchestration
9. `server/app/api/response.py` — response envelope helpers
10. `vite.config.ts` — frontend dev server, proxy, aliases
11. `server/app/models.py` — database schema source of truth
