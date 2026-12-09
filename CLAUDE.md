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

```bash
uv sync --locked
uv sync --locked --inexact   # keep skill libraries not in uv.lock
uv run --no-sync python -m app.main
uv run --no-sync pytest -q              # all tests (tests/)
uv run --no-sync pytest tests/test_auth.py -q   # single file
uv run --no-sync pytest -k "chat" -q   # single test by keyword
uv run --no-sync pytest -x             # stop on first failure
```

- Requires Python `>=3.13`.
- Service + skill execution use `"$SERVER_PYTHON" -m app.main` or `uv run --no-sync` to avoid `uv run` syncing and deleting skill libraries outside the lockfile.
- FastAPI docs/Swagger UI at `http://127.0.0.1:9999/docs`.
- Health checks: `/healthz`, `/readyz`.

### System-level dependencies (install before starting the service)

Agent-generated artifacts (PPT, DOCX, XLSX, PDF, video, audio, TTS) call system commands directly. Install per OS from `script/` (macOS Homebrew / Debian apt) before launching:

```bash
bash script/install_system_deps.sh        # macOS (Homebrew)
sudo bash script/install_system_deps.sh   # Debian / Ubuntu
```

Key commands: `ffmpeg`, `ffprobe`, `soffice` (LibreOffice), `pdftoppm`, `pdftotext`, `qpdf`, `pandoc`, `zip`, `curl`. macOS `soffice` is not on default `PATH` — add `/Applications/LibreOffice.app/Contents/MacOS` to `PATH`.

The scripts also install: root `node_modules` via `npm ci` (`pptxgenjs`, `react-icons`, `sharp` for the pptx skill), Playwright Chromium (ppt-master visual review), ppt-master extras outside `uv.lock` (`skia-pathops`, `uharfbuzz`, `cairosvg`, `edge-tts` via `uv pip install`; kept by `--inexact`), the HyperFrames CLI, and prefetch the AntV MCP npm package (`@antv/mcp-server-chart`, version pinned in `server/config/mcp.json`).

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
- `services/` — business rules & transactions (`auth.py`, `profile.py`, `chat.py`, `attachments.py`, `inputs.py`, `runs.py`)
- `models.py` & `repositories/chat.py` — SQLModel schema & complex queries
- `storage/` — disk files, document extraction/chunking, workspace utilities (`files.py`, `documents.py`, `workspace.py`)
- `agent/` — independent multi-agent engine: `runtime/` (`backend.py`, `model.py`, `stream.py`, `contracts.py`, `errors.py`), `harness/` (`metrics.py`, `context/`, `middleware/`), `roles/` (`tutor.py`, `explorer.py`, `worker.py`), `tools/`, `prompts/` (`loader.py` + templates)

### API boundaries

Route grouping (defined in `server/app/api/router.py` and `server/app/api/routes/*.py`):
- `/api/v1/auth/*`, `/api/v1/profile` — register, login, user profile (`api/routes/auth.py`)
- `/api/v1/learner-profile` — learner profile & memory (`api/routes/profile.py`)
- `/api/v1/conversations`, `/api/v1/runs`, `/api/v1/attachments` — chat, SSE streaming, uploads (`api/routes/chat.py`)
- System: `/healthz`, `/readyz` (`api/router.py`)

Unified response envelope: success `{"code": 0, "message": "ok", "data": ...}`; failure `code` is HTTP status × 100. Except register/login and health checks, all endpoints require `Authorization: Bearer <JWT>`.

## Persistence, Config, and Conventions

### Configuration

Backend runtime configuration comes from the tracked `server/config.yaml`. Required: `database.url` (`mysql+aiomysql://...`), `jwt.secret_key`, `agent.llm` connection fields. MCP servers declared in `server/config/mcp.json`.

### Database and schema source of truth

MySQL via `aiomysql`.

`server/app/models.py` is the single source of truth for schema. `init_db()` runs `SQLModel.metadata.create_all` at startup — creates missing tables but never alters existing ones. After changing a column type or length, drop and recreate the database.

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
- Ordinary business uses `api/routes/` → `services/` → `repositories/chat.py` / `models.py`; HTTP DTOs live in `schemas/`.
- Independent `app/agent/` owns `runtime/`, `harness/`, `roles/`, `tools/`, and `prompts/`. It does not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`.
- Services prepare inputs, invoke Agent and persist events/results; middleware is explicitly assembled per Agent.
- Upload storage, document retrieval, and shared workspace operations live in `storage/{files,documents,workspace}.py`; input preparation lives in `services/inputs.py`; model image encoding lives in `agent/harness/context/images.py`.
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
