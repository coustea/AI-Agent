# AGENTS.md

Vue 3 + TypeScript frontend (`src/`) + FastAPI + SQLModel backend (`server/`).

**Critical constraint**: `resource` (standalone resource generation) and `path` (learning-path planning) share agent infrastructure but **do not** merge their records, detail pages, or persistence models.

## Commands

### Frontend (repo root)
```bash
npm run build    # vue-tsc -b && vite build — the only frontend check (no linter)
npm run dev      # Vite dev server on :5173
```

### Backend (`server/`)
```bash
uv sync                                  # install Python deps (requires Python >=3.13)
uv run python -m app.main                # 单进程启动，禁用文件监听与自动重载
uv run pytest                            # all tests
uv run pytest -x                         # stop on first failure
uv run pytest tests/chat/ -q             # single module
```

## Ports & Proxy

| Service | Port |
|---------|------|
| Vite dev server | 5173 |
| FastAPI backend | 9999 |

`vite.config.ts` proxies `/api` and `/static` → `http://127.0.0.1:9999`. Configurable via `VITE_API_PROXY_TARGET`. Proxy mismatch → 500s.

## Testing

Backend: `pytest` + `pytest-asyncio`. Tests in `server/tests/` mirror `server/app/`. `conftest.py` adds `server/` to `sys.path`.

Pre-existing failures (do not debug):
- `tests/chat/test_agent_single_module_refactor.py`
- `tests/chat/test_onboarding_api.py`
- `tests/chat/test_reasoning_agent.py`

Frontend has no tests.

## Coding Style

- Frontend: TypeScript, Vue SFCs `<script setup lang="ts">` + `<style scoped>`, 2-space indent, no semicolons. Components `PascalCase.vue`, composables `useXxx.ts`.
- Backend: 4-space indent, type hints, snake_case modules.
- **全局架构与极简原则（必须严格遵守）**：
  - 开发任何新功能或改动前，必须先通读相关全链路代码并做**全局设计**，严禁局部打补丁或堆叠兼容性代码（需要改表结构时直接更新模型并重建表，不写过渡/兜底兼容层）。
  - **减少过度封装与边界样板**：拒绝无意义的 1 行透传包装、过度拆分的单函数子包、纯转发 `__all__` 样板及无关平台的防御规则；每次改动同步删除多余代码和文件。
- **工具声明规范（严格禁止违背）**：所有工具声明（包括 `@tool` 工具函数及工具客户端辅助函数）**严禁**将 `settings` 或子配置对象作为函数参数传入，必须直接导入使用全局配置对象（`from app.config import settings`）。
- **Function Contract & Docstrings**: 每个函数/方法（包括异步函数、内部辅助函数及闭包）**必须**具备完整的参数与返回值类型注解，并第一行提供精炼准确的中文 docstring 说明，格式规范如下：
  ```python
  async def build_messages(ctx: TutorInput) -> list[Message]:
      """构建完整的本轮消息列表（System + 历史 + 本轮 User）。"""
  ```
- No linter config is committed — validate with `npm run build` / `uv run pytest`.

## Architecture

### Startup & Routing
`server/app/main.py` directly registers `controllers` routers and owns lifespan and dependency assembly. No separate `routes.py`, `app_factory.py` or `lifecycle.py`.

API prefixes (registered in `main.py`):
- `/api/v1/auth/*` — register/login
- `/api/v1/profile`, `/api/v1/learner-profile` — account/learner profile
- `/api/v1/conversations`, `/api/v1/runs`, `/api/v1/attachments` — chat and files

All responses use `{code, message, data}` via `app/response.py`, except native SSE/file transfers.

### Auth
`app/middleware/jwt.py` validates JWT and sets the request identity context; `app/security.py::get_current_user` reads it. Auth helpers do not query the database. Business operations use request-scoped `get_session()` or background `session_scope()` as appropriate.

### Database
MySQL via `aiomysql`. Single source of truth:
- `server/app/models.py` — SQLModel definitions

`init_db()` runs `SQLModel.metadata.create_all` at startup, which creates missing tables but **never alters existing ones**. After changing a column type or length, drop and recreate the database.

MySQL-specific conventions:
- Time columns use `UtcDateTime` (`app/db.py`) — stored as UTC `DATETIME(6)`, read back as aware UTC
- JSON columns use `sqlalchemy.JSON`; they are **not indexed** (MySQL only indexes JSON via generated columns + JSON path)
- UUID primary keys are `String(36)` holding the standard hyphenated uuid string
- `pool_pre_ping` is intentionally disabled (SQLAlchemy 2.0.49 + aiomysql signature mismatch); `pool_recycle` covers stale connections

Session patterns:
- `get_session()` — FastAPI DI, `expire_on_commit=False`, no auto-commit
- `session_scope()` — context manager, auto-commit, for background tasks

### Configuration
`server/config.yaml` only (no `.env`). Loaded by `app/config.py`. Key groups: `app`, `database`, `jwt`, `agent`, `search`, `chat`.

### Backend module pattern
Ordinary backend business follows `controllers/{auth,profile,chat}.py` → `services/{auth,profile,chat}.py` → `repositories/chat.py` / `models.py`. HTTP DTOs live in `schemas/`. Controllers own HTTP/SSE transport; services own business rules, authorization and transactions. Do not add pass-through repository classes for simple existing queries.

`app/agent/` is independent: Tutor/Worker/Explorer, model client, prompts, tools, execution backends, stream events and context middleware. Its contracts live in `agent/contracts.py`. Agent code must not import controllers, services, HTTP schemas, repositories, ORM models or database sessions. Services prepare messages and authorized paths, invoke Agent, then persist results and events. Each Agent explicitly assembles its own middleware; do not extract shared assembly middleware.

Upload parsing/storage lives in `attachments/storage.py`; ORM-based input preparation lives in `services/inputs.py`; shared path and file operations live in `workspace.py`. Model-request image encoding lives in `agent/images.py`. There are no compatibility packages under the removed `app/chat`, `app/auth` or `app/profile` paths.

## Commit Convention
Short conventional prefixes: `feat:`, `fix:`, `refactor:`. Chinese or English summaries. Keep commits focused.
