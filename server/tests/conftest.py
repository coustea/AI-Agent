"""Pytest 共享测试夹具：内存异步 SQLite、隔离工作区与可注入测试客户端。"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from pathlib import Path
import sys
from typing import Any

from httpx import ASGITransport, AsyncClient
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app import db as db_mod  # noqa: E402
from app import models as _models  # noqa: E402, F401
from app.chat.attachments import pipeline  # noqa: E402
from app.chat.tools.vision import get_vision_client  # noqa: E402
from app.chat.model import build_chat_model, clear_image_capability_cache  # noqa: E402
from app.chat.tools.search import get_search_client  # noqa: E402
from app.config import AppSettings  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture(autouse=True)
def isolate_auxiliary_models(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """隔离附件默认模型入口并清理缓存，防止外部调用与跨事件循环复用。"""
    build_chat_model.cache_clear()
    clear_image_capability_cache()
    get_vision_client.cache_clear()
    get_search_client.cache_clear()

    def no_planner(_cfg: AppSettings) -> None:
        """默认不启用文档规划，专项测试自行替换加载入口。"""
        return None

    monkeypatch.setattr(pipeline, "build_chat_model", no_planner)
    yield
    build_chat_model.cache_clear()
    clear_image_capability_cache()
    get_vision_client.cache_clear()
    get_search_client.cache_clear()


@pytest_asyncio.fixture()
async def test_engine(tmp_path: Path) -> AsyncGenerator[AsyncEngine, None]:
    """创建独立 SQLite 文件，允许后台任务使用不同连接并模拟连接取消。"""
    eng = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite'}", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    db_mod.set_engine(eng)
    try:
        yield eng
    finally:
        await eng.dispose()


@pytest_asyncio.fixture()
async def db_session(test_engine: AsyncEngine) -> AsyncGenerator[AsyncSession, None]:
    """提供独立异步数据库会话。"""
    async with AsyncSession(test_engine, expire_on_commit=False) as session:
        yield session


@pytest.fixture()
def temp_roots(tmp_path: Path) -> tuple[Path, Path]:
    """为每个测试提供隔离的工作区目录与记忆目录。"""
    ws = tmp_path / "chat"
    mem = tmp_path / "memory"
    ws.mkdir(parents=True, exist_ok=True)
    mem.mkdir(parents=True, exist_ok=True)
    return ws, mem


def make_test_client(
    *,
    agent: Any,
    workspace_root: Path,
    memory_root: Path,
) -> AsyncClient:
    """构造绑定测试 FastAPI 实例的异步 HTTP 客户端。"""
    application = create_app(
        agent=agent,
        workspace_root=workspace_root,
        memory_root=memory_root,
        init_database=False,
    )
    transport = ASGITransport(app=application)
    return AsyncClient(transport=transport, base_url="http://testserver")


async def run_to_end(client: AsyncClient, url: str, **kwargs: Any) -> Any:
    """通过真实新接口启动任务并消费最终事件流，供业务回归测试复用。"""
    kwargs.setdefault("json", {})
    response = await client.post(url, **kwargs)
    if response.status_code != 202:
        return response
    return await client.get(f"/api/v1/runs/{response.json()['data']['id']}/events", headers=kwargs.get("headers"))


@pytest.fixture()
def guard(tmp_path: Path) -> Any:
    """为命令与冲突预检测试提供真实原生路由后端。"""
    from app.chat.middleware.tool_guard import ToolGuardMiddleware
    from app.chat.workspace import ChatPrincipal, build_backend
    backend = build_backend(ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
                            skills_dir=tmp_path / "skills", shell_timeout=2, role="tutor")
    return ToolGuardMiddleware(backend=backend, file_locks={})
