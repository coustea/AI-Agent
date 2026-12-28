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
go run ./cmd/server                      # starts on :9998, reads config.yaml, model.json and provider.json from cwd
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
- `/api/v1/models` — ModelGate model catalog and per-user model selection

All responses use `{code, message, data}` via `app/api/response.py`, except native SSE/file transfers.

### Auth
`app/api/middleware/jwt.py` validates JWT and sets the request identity context; `app/core/security.py::get_current_user` reads it (exposed to routes via `app/api/deps.py::CurrentUser`). Auth helpers do not query the database. Business operations use request-scoped `get_session()` or background `session_scope()` as appropriate.

### Database
MySQL via `aiomysql`. Single source of truth:
- `server/app/models.py` — SQLModel definitions

`init_db()` runs `SQLModel.metadata.create_all` at startup, which creates missing tables but **never alters existing ones**. After changing a column or table layout, write no migration: drop and recreate the entire development database before starting the services.

ModelGate is the sole owner of Provider connections, the explicit answer-model registry (`model.json`) with per-model capabilities, `default_reasoning`, `estimate` parameters and request parameters, current-model selection, token counting, Usage records, rate limiting and API Key management; each run reads one catalog snapshot and pins the gateway's current model. Mentorly owns agent execution and UI settings and never decides vision support from static config. `GET /v1/models` returns registered models, `current`, and each model's profile capabilities (`id/object/owned_by/max_input_tokens/max_output_tokens/image_inputs/image_tool_message/input_budget`). Mentorly reads this catalog snapshot before each run to branch message construction: `image_inputs: true` uses multimodal messages with image blocks; `image_inputs: false` uses a text-only message builder that directs the Agent to call `review`; `review` resolves its visual model from `agent.vision.model` or the catalog's vision-capable models. ModelGate and Mentorly use the same MySQL schema: ModelGate owns schema for `api_keys` and `usage_records`; each user's API Key belongs only to that user. Mentorly obtains the current user's gateway-issued default credential through the JWT management endpoint instead of reading or decrypting `api_keys`. Both gateway authentication paths check `users.status`. ModelGate `/api-keys` and `/v1/usage/*` use JWT (`sub` = `user_id`); `/v1/chat/completions`, `/v1/models` and `/v1/models/select` use user API Keys; there is no `project` concept (rate limiting and Usage aggregation are `user_id`-scoped; `api_key_id` is kept for call-level correlation and audit). Mentorly does not persist, locally aggregate, or query Usage through ModelGate endpoints: `AgentRun` and `Message` have no usage/token columns, `RunResp` / `MessageResp` carry no usage fields, and ModelGate owns `usage_records`. All model calls are metered by ModelGate with no skip switch. The single main Agent mounts `MainContextMiddleware` (`agent/compaction.py`), which uses standard response `usage_metadata.input_tokens` plus catalog `input_budget` (with a character-estimate trigger fallback only before any usage is observed; estimates are never pushed to SSE watermarks) to apply backend-configured `agent.context.{clear_tools_ratio,summarize_ratio,tool_results_keep,summarize_keep_messages,target_ratio}` in memory (no DB context snapshot or checkpoint), preserves short anchors and 4-section summaries, writes compacted state back via `Command` when modified, reacts to standard `context_length_exceeded` errors with bounded compaction retries, and streams `context` SSE events; latest snapshot is kept in process memory and exposed by `GET /api/v1/conversations/{conversation_id}/context` (0 when no matching snapshot). The main Agent uses `agent.execution.max_model_calls` with `exit_behavior="error"`. Knowledge-base embeddings (`rag/store.py`) call OpenCode Go directly with `OPENCODE_API_KEY` and are outside chat Run Usage.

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
- `POST /v1/chat/completions` accepts standard OpenAI Chat Completions fields (`model` optional, `messages`, `stream`, `stream_options`, `tools`, `tool_choice`, `parallel_tool_calls`, `max_tokens` / `max_completion_tokens`, `temperature`, `top_p`, `stop`, `reasoning_effort`, `user`) and forwards other standard/extra fields (`response_format`, penalties, `seed`, logprobs, `n`, `metadata`, `store`, `service_tier`, etc.) verbatim; invalid types return 400. ModelGate resolves only explicitly registered models, compiles parameters through that model's own `model.json` configuration, enforces its limits, and emits standard OpenAI JSON/SSE responses and errors. Streaming `include_usage` requests upstream provider usage and guarantees a standard final usage chunk before `[DONE]` (injected from provider usage or output estimation when upstream omits valid usage). Standard OpenAI endpoints including `GET /v1/models` and `GET /v1/models/*model` return OpenAI error bodies on auth/rate/request failures. Context budget errors use standard `code=context_length_exceeded`; overall upstream timeout returns standard 504 `type/code=timeout`.
- `GET /v1/models` returns registered answer models with profile fields (`max_input_tokens`, `max_output_tokens`, `image_inputs`, `image_tool_message`, `input_budget`) and `current`; `GET /v1/models/*model` returns a single standard model object; `POST /v1/models/select` saves the selection in ModelGate Redis. Switching affects only later runs. A run reads one catalog snapshot when `TutorAgent` creates its run/LLM and pins `current` for that run; the backend calls ModelGate strictly through standard `ChatOpenAI` (`model`, `messages`, `stream_usage=True`, `reasoning_effort`, standard `default_headers`) with no custom model adapter, response hooks, or local token estimation.
- ModelGate is an independent, user-scoped gateway with **no project concept**: `/api-keys` and `/v1/usage/*` use JWT (`sub` = `user_id`), while `/v1/chat/completions`, `/v1/models` and `/v1/models/select` authenticate with a user API Key. Provider connection settings (`base_url`, `api_key`, optional `session_header` / `model_base_urls`) stay in `provider.json` and must never appear in a response, log, prompt, or frontend. `api_keys` (metadata, hash and optional `encrypted_api_key`) and `usage_records` live in the MySQL schema; ModelGate owns their schema and all Key mutations, and every Key is scoped to its own `user_id`. JWT-authenticated clients create, rename and revoke their own keys.
- Mentorly commits the user before calling JWT-authenticated `POST /api-keys/default`. ModelGate locks the active user row, atomically stores the hash and encrypted Key, and returns the active default Key plaintext in the management response. `services/account.py::resolve_user_api_key` calls that idempotent endpoint with a temporarily generated user JWT using the existing validity period and returns the API Key only in memory; it is injected into `TutorAgent` as the credential provider, which reads the API Key only in memory when creating that run's LLM. Mentorly never reads or decrypts `api_keys`. JWT is management-only and never passed to chat/model clients. `model_gate` settings hold `base_url` (SDK base ending in `/v1`, with root URL derived by stripping `/v1` for `/api-keys/default`), `timeout_seconds` and `max_retries`; only ModelGate reads env-only `MODELGATE_KEY_ENCRYPTION_KEY` for default Key encryption/decryption. TutorAgent resolves each run's model runtime (user `mg_` API Key plus one ModelGate catalog snapshot) while creating that run's LLM; rate limiting is per `user_id` only, never per API Key, and Mentorly has no `/api/v1/api-keys` management routes or panel.
- Chat requests carry the optional standard header `X-Run-ID` (via `ChatOpenAI(default_headers=...)`) for run correlation; ModelGate generates `call_id` internally per physical upstream call. Every physical chat request is metered and ModelGate echoes no custom call headers; there is no `X-Call-ID` or `X-Usage-Mode` contract.
- Usage is never persisted, aggregated, or queried via ModelGate usage endpoints by Mentorly; the backend only consumes standard OpenAI response `usage` / LangChain `usage_metadata` in memory for `MainContextMiddleware` context watermarks and SSE `context` events. ModelGate owns usage recording and query APIs.

Upload parsing/storage, document retrieval, and shared workspace file operations live in `storage/{files,documents,workspace}.py`; attachment message assembly and per-run history construction live in `app/agent/execution/history.py`. There are no compatibility shims or forwarding modules for removed legacy paths.

## Commit Convention
Short conventional prefixes: `feat:`, `fix:`, `refactor:`. Chinese or English summaries. Keep commits focused.
