# AGENTS.md

React 19 + TypeScript + Vite frontend (`src/`) + FastAPI + SQLModel backend (`server/`) + Go ModelGate gateway (`model-gate/`).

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

### ModelGate (`model-gate/`)
```bash
go run ./cmd/server                      # starts on :9998, reads config.yaml/provider.json/models.json from cwd
go test ./...                            # tests live in test/
go test -race ./...
```

## Ports & Proxy

| Service | Port |
|---------|------|
| Vite dev server | 5173 |
| FastAPI backend | 9999 |
| ModelGate gateway | 9998 |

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
- `/api/v1/models` — ModelGate model catalog and process-current model selection

All responses use `{code, message, data}` via `app/api/response.py`, except native SSE/file transfers.

### Auth
`app/api/middleware/jwt.py` validates JWT and sets the request identity context; `app/core/security.py::get_current_user` reads it (exposed to routes via `app/api/deps.py::CurrentUser`). Auth helpers do not query the database. Business operations use request-scoped `get_session()` or background `session_scope()` as appropriate.

### Database
MySQL via `aiomysql`. Single source of truth:
- `server/app/models.py` — SQLModel definitions

`init_db()` runs `SQLModel.metadata.create_all` at startup, which creates missing tables but **never alters existing ones**. After changing a column or table layout (for example removing `agent_runs.usage` / `messages.tokens`), write no migration: drop and recreate the entire development database before starting the services (`cd server && uv run python reset_chat.py --apply` only resets chat tables and does not rebuild ModelGate tables).

ModelGate is the sole owner of model specs, tokenization, input budget and Usage records; it keeps its own MySQL database (`modelgate`) and authenticates management requests with stateless HS256 JWTs (signature, required `exp`, non-empty `sub`) without reading Mentorly's `users` table. Mentorly never persists or locally aggregates Usage: `AgentRun` has no usage column, `Message` has no tokens column, and `RunResp.usage` / the final assistant `MessageResp.usage` are read on demand from ModelGate (`GET /v1/usage/runs/:run`, batched `POST /v1/usage/query`). `Conversation.context_tokens/context_breakdown` are gateway tokenize snapshots used for context display and checkpoint recovery — they are **not** call Usage. Optional knowledge-base embeddings (`storage/embeddings.py`) call an external `/embeddings` endpoint directly and are outside chat Run Usage.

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
Ordinary backend business follows `api/routes/{auth,profile,chat}.py` → `services/{auth,profile,chat,runs,attachments}.py` → `repositories/chat.py` / `models.py`. Shared public infrastructure lives in `core/{config,database,logger,security}.py`; HTTP DTOs live in `schemas/`. API routes own HTTP/SSE transport; services own business rules, authorization and transactions (`services/chat.py` owns conversations/history/outputs, `services/runs.py` owns `start_run()`/`execute_run()` lifecycle, `services/attachments.py` owns upload/query/analysis persistence). Do not add pass-through repository classes for simple existing queries.

`app/agent/` is an independent engine organized into `runtime/` (`backend.py`, `model.py`, `model_gate.py`, `stream.py`, `contracts.py`, `errors.py`), `harness/` (`metrics.py`, `context/{images,input,messages}.py`, `middleware/`), `roles/` (`tutor.py`, `explorer.py`, `worker.py`), `tools/`, and `prompts/` (`loader.py` + templates). Agent code must not import `api`, `schemas`, `services`, `repositories`, `models`, or `core/database`. Services prepare messages and authorized paths, invoke Agent, then persist results and events. Each Agent explicitly assembles its own middleware; do not extract shared assembly middleware.

Model access contract:
- `POST /v1/tokenize` and `GET /v1/models/spec` are the only token/budget source (`input_budget` and the six-bucket `breakdown` are returned by ModelGate; summary messages are sent with `category: "summary"` and any other category is a 400 hard failure); failures are hard failures with no local token estimate fallback.
- `GET /v1/models` is the authoritative ModelGate model/provider catalog for the UI; `GET /api/v1/models` + `POST /api/v1/models/select` switch the process-current model for subsequent runs. Switching is rejected with 409 while any run is active; the selected model client is built from the returned ModelSpec, and `thinking.supported=false` models never receive `reasoning_effort` (including `none`).
- Every physical `/v1/chat/completions` request carries real HTTP headers `X-Run-ID` (current run) and a unique `X-Call-ID`; each model-layer retry generates a new `X-Call-ID`, and response `X-Run-ID`/`X-Call-ID` are validated against the request. The request `call_id` is propagated to response metadata/exceptions so Usage events associate with the physical call.
- Usage is never accumulated or persisted by Mentorly and model responses' `usage`/`usage_source` are ignored: each physical model call emits only a `usage` notification `{type, agent, call_id}` (trace/summary/vision), `services/runs.py` then queries ModelGate (`GET /v1/usage/runs/:run`) for the Run aggregate and forwards SSE `usage` as `{agent, call_id, usage}` (skipped when the gateway has no record); `done` and cold replay query ModelGate per run. Gateway failures degrade to omitted/null usage with a warning, never fabricated numbers.

Upload parsing/storage, document retrieval, and shared workspace file operations live in `storage/{files,documents,workspace}.py`; ORM-based input preparation lives in `services/inputs.py`; ModelGate Usage query helpers live in `services/usage.py`. Model-request image encoding lives in `agent/harness/context/images.py`. There are no compatibility shims or forwarding modules for removed legacy paths.

## Commit Convention
Short conventional prefixes: `feat:`, `fix:`, `refactor:`. Chinese or English summaries. Keep commits focused.
