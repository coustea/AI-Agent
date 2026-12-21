# Mentorly (多智能体个性化学习辅导平台)

An AI-powered learning platform leveraging DeepAgents / LangGraph multi-agent orchestration (Tutor, Worker, Explorer) to provide personalized tutoring, learner profiling, multimodal attachment memory, and workspace artifact generation.

## Project Overview

### Core Architecture
- **Multi-Agent Design**: Orchestrates `TutorAgent` with `Worker` and `Explorer` subagents via **DeepAgents / LangGraph** (`server/app/agent/`), supporting Skills, MCP tools, web search, workspace file/shell execution, and vision review.
- **Context & Multimodal Memory**: Persists chat history as `messages` (`user/assistant/tool`) plus attachment metadata and ordered send positions (`message_attachments`); context compaction runs in memory per request without database snapshots, and `/memory/AGENTS.md` is rendered read-only from the structured `learner_profiles` record.

### Tech Stack
- **Frontend**: React 19, TypeScript, Vite 7, Tailwind CSS, Vitest.
- **Backend**: FastAPI (Python 3.13+), SQLModel (MySQL with `aiomysql`), LangChain, LangGraph, DeepAgents.
- **AI/LLM**: OpenAI-compatible APIs (NVIDIA, DeepSeek, llama.cpp, MiniMax, OpenAI) and standalone vision review models.
- **Tools**: Tavily web search, optional MCP servers, Kokoro local TTS, HyperFrames video rendering, workspace document/attachment tools.

---

## Building and Running

### Prerequisites
- Python 3.13+ and [uv](https://docs.astral.sh/uv/)
- Node.js 22+ and npm
- MySQL 8.0+

### Backend Setup (in `server/`)
1. **Sync Dependencies**: `uv sync --locked --inexact`
2. **Configure**: Edit `server/config.yaml` (`config.yaml` is the authoritative source, not `.env`).
3. **Run Server**: `uv run --no-sync python -m app.main` (single process, no auto-reload; default port 9999)
4. **Test**: `uv run --no-sync pytest -q`

### Frontend Setup (at root)
1. **Install**: `npm ci`
2. **Run Dev Server**: `npm run dev` (Port 5173, proxies `/api`, `/healthz`, `/readyz` to 9999)
3. **Test & Build**: `npm test && npm run build`

---

## Development Conventions

### Backend (`server/app/` layered structure)
- **Layered Modules**: `api/routes/` → `services/` → `repositories/chat.py` / `models.py`; shared infrastructure in `core/`; HTTP DTOs in `schemas/`; disk files and workspace utilities in `storage/`; RAG domain in `rag/`.
- **Independent Agent Engine**: `server/app/agent/` (`execution/`, `model/`, `mcp/`, `sandbox.py`, `roles/`, `tools/`, `prompts/`) does not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`.
- **Unified Response**: Use `app.api.response.ok` / `fail` for all JSON responses: `{code, message, data}`.
- **Database**:
  - Single source of truth: `server/app/models.py` (auto-created by `init_db()` via `SQLModel.metadata.create_all`).
  - Use `get_session` (`app/api/deps.py::DbSession`) for HTTP requests and `session_scope()` for background tasks.

### Frontend (`src/` structure)
- React 19 functional components with hooks and TypeScript (`src/App.tsx`, `src/components/`, `src/hooks/`, `src/lib/`, `src/types/`).

---

## Key Files & Directories

### Backend Entry Points
- `server/app/main.py`: App initialization, lifespan, middleware, and router mounting.
- `server/app/api/router.py` & `server/app/api/deps.py`: Route aggregation, health probes, and shared dependencies.
- `server/config.yaml`: Centralized configuration.
- `server/app/models.py`: Authoritative database schema definitions.
- `server/app/services/runs.py`: Explicit run lifecycle (`RunService.start_run()` / `_execute()` / `_finalize()`).
- `server/app/agent/roles/tutor.py`: Core Tutor agent assembly and streaming entrypoint.

### Frontend Entry Points
- `src/main.tsx`: React application entry.
- `src/App.tsx`: Primary workspace layout shell.
- `src/hooks/useChat.ts`: Conversation, ordered multimodal draft, and SSE state management.
- `src/components/chat/Composer.tsx`: Ordered multimodal composer.
