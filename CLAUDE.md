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

Agent-generated artifacts (PPT, DOCX, XLSX, PDF, video, audio, TTS, BGM) call system commands directly. Install per OS from `script/` (macOS Homebrew / Debian apt) before launching:

```bash
bash script/install_system_deps_macos.sh        # macOS
sudo bash script/install_system_deps.sh   # Debian / Ubuntu
```

Key commands: `ffmpeg`, `ffprobe`, `soffice` (LibreOffice), `pdftoppm`, `pdftotext`, `qpdf`, `pandoc`, `zip`, `curl`. macOS `soffice` is not on default `PATH` — add `/Applications/LibreOffice.app/Contents/MacOS` to `PATH`.

The scripts also install: root `node_modules` via `npm ci` (`pptxgenjs`, `react-icons`, `sharp` for the pptx skill), Playwright Chromium (ppt-master visual review), ppt-master extras outside `uv.lock` (`skia-pathops`, `uharfbuzz`, `cairosvg`, `edge-tts` via `uv pip install`; kept by `--inexact`), the HyperFrames CLI, and prefetch the AntV MCP npm package (`@antv/mcp-server-chart`, version pinned in `server/config/mcp.json`).

### Database

```bash
docker compose up -d mysql   # start MySQL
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

Modular by feature area under `server/app/`. Current domains:
- `auth/` — registration, login, JWT, current-user resolution (`api.py`, `schemas.py`, `security.py`, `service.py`)
- `chat/` — SSE tutor conversation, uploads, attachments, workspace, prompts, model, streaming, tools (`api.py`, `service.py`, `stream.py`, `model.py`, `context.py`, `repo.py`, `workspace.py`, `agent/`, `tools/`, `middleware/`, `attachments/`, `prompts/`)
- `profile/` — learner profile retrieval (`api.py`, `schemas.py`, `service.py`)
- `middleware/` — JWT auth middleware

Application startup is centered on `server/app/main.py`:
- `create_app()` configures CORS, exception handlers, JWT middleware, and includes routers (`auth_router`, `profile_router`, `chat_router`) under `/api/v1`. There is no separate `routes.py` — router mounting happens directly in `main.py`.
- Lifespan warms the database, MCP tools, chat service, and runs health checks.

### API boundaries

Route grouping (trust `server/app/main.py` and each domain `api.py`):
- `/api/v1/auth/*` — register, login, profile (auth domain)
- `/api/v1/*` chat routes under `server/app/chat/api.py`
- System: `/healthz`, `/readyz`

Unified response envelope: success `{"code": 0, "message": "ok", "data": ...}`; failure `code` is HTTP status × 100. Except register/login and health checks, all endpoints require `Authorization: Bearer <JWT>`.

## Persistence, Config, and Conventions

### Configuration

Backend runtime configuration comes from `server/config.yaml` (gitignored; copy from `config.example.yaml`), not `.env`. Required: `database.url` (`mysql+aiomysql://...`), `jwt.secret_key`, `agent.llm` connection fields. MCP servers declared in `server/config/mcp.json`.

### Database and schema source of truth

MySQL via `aiomysql`.

`server/app/models.py` is the single source of truth for schema. `init_db()` runs `SQLModel.metadata.create_all` at startup — creates missing tables but never alters existing ones. After changing a column type or length, drop and recreate the database.

MySQL-specific conventions:
- Time columns use `UtcDateTime` (`server/app/infra/types.py`): stored as UTC `DATETIME(6)`, read back as aware UTC.
- JSON columns use `sqlalchemy.JSON` and are not indexed — MySQL only indexes JSON through generated columns on a JSON path.
- UUID primary keys are `String(36)` holding the standard hyphenated uuid string.
- `pool_pre_ping` is intentionally off: SQLAlchemy's pymysql dialect calls `ping()` without arguments on PyMySQL >= 1.1, while aiomysql's async adapter requires the `reconnect` argument. `pool_recycle` handles stale connections instead.

### Session and auth conventions

Database session usage is intentionally split:
- `get_session()` — FastAPI dependency injection for request handlers (`server/app/db.py`)
- `session_scope()` — background tasks / manual async context manager with commit/rollback handling

Auth resolution in `server/app/auth/security.py` depends on the request-scoped `AsyncSession` from `get_session()`. Avoid swapping auth dependencies over to `session_scope()`. Auth is JWT-based and checked against the `ActiveToken` whitelist table.

### Shared backend conventions

- API responses use the `ok`/`fail` helpers in `server/app/response.py`, producing the `{code, message, data}` envelope.
- Prompt loading is centralized and warmed during app startup.
- LLM access through the LLM singleton; uses OpenAI-compatible API.
- Chat uploads and generated working files live under paths derived from `server/config.yaml`.
- Python code: 4-space indent, type hints, snake_case modules, Google Python Style Guide.
- Frontend `.tsx` files: React functional components with hooks, TypeScript.

## Files worth reading first

1. `README.md` — system-level dependencies and deployment overview
2. `server/README.md` — backend system libraries, configuration, startup, API & test commands
3. `server/app/main.py` — FastAPI app construction, lifespan, router mounting
4. `server/app/db.py` — database session dependencies
5. `server/app/auth/security.py` — JWT auth resolution
6. `server/app/chat/api.py` — chat SSE entrypoint
7. `server/app/chat/service.py` — chat service orchestration
8. `server/app/response.py` — response envelope helpers
9. `vite.config.ts` — frontend dev server, proxy, aliases
10. `server/app/models.py` — database schema source of truth
