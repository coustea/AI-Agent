"""Pytest 共享测试夹具：内存异步 SQLite、隔离工作区与可注入测试客户端。"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from dataclasses import replace
import os
from pathlib import Path
import sys
from typing import Any
from unittest.mock import patch

# 在首次导入 app.core.config 前锁定测试专用 Redis DB /15，杜绝污染开发库 /0。
TEST_REDIS_URL = "redis://127.0.0.1:6379/15"
os.environ["MENTORLY_REDIS_URL"] = TEST_REDIS_URL

from httpx import ASGITransport, AsyncClient
import pytest
from deepagents.backends import CompositeBackend
from langchain_core.tools import BaseTool
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlmodel import SQLModel
from sqlmodel.ext.asyncio.session import AsyncSession

SERVER_ROOT = Path(__file__).resolve().parents[1]
if str(SERVER_ROOT) not in sys.path:
    sys.path.insert(0, str(SERVER_ROOT))

from app.core import database as db_mod  # noqa: E402
from app.core.redis import close_redis, init_redis  # noqa: E402
from app import models as _models  # noqa: E402, F401
from app.agent.runtime.backend import build_backend
from app.agent.runtime.contracts import ChatPrincipal
from app.agent.tools.vision import build_review_tool, get_vision_client  # noqa: E402
from app.agent.runtime.model import clear_model_client_cache  # noqa: E402
from app.agent.runtime.model_gate import (  # noqa: E402
    clear_default_model_runtime,
    get_default_model_runtime,
    set_default_model_runtime,
)
from app.agent.tools.search import get_search_client  # noqa: E402
from app.main import create_app  # noqa: E402
from app.core.config import settings  # noqa: E402


def workspace_backend(root: Path) -> CompositeBackend:
    """按测试提供的会话目录装配 Tutor 的真实文件挂载。"""
    return build_backend(ChatPrincipal("u", "c", root, root / "private-memory"),
                         skills_dir=root / "test-skills", shell_timeout=2, role="tutor")


@pytest.fixture()
def review(tmp_path: Path) -> BaseTool:
    """为独立视觉调用绑定本次测试的工作区。"""
    return build_review_tool(workspace_backend(tmp_path))


@pytest.fixture(autouse=True)
def default_model_runtime(monkeypatch: pytest.MonkeyPatch) -> Iterator[Any]:
    """为测试安装 ModelGate 运行时替身，生产路径仍强制通过远程 Token API。"""
    from tests.token_support import make_runtime

    runtime = make_runtime(model=settings.agent.llm.model)
    set_default_model_runtime(runtime)

    async def _load(_cfg: Any) -> Any:
        return get_default_model_runtime()

    monkeypatch.setattr("app.agent.runtime.model_gate.load_model_runtime", _load)
    monkeypatch.setattr("app.agent.roles.tutor.load_model_runtime", _load)
    try:
        yield runtime
    finally:
        clear_default_model_runtime()


@pytest.fixture(autouse=True)
def isolate_auxiliary_models() -> Iterator[None]:
    """清理实际模型客户端缓存，防止测试跨配置和事件循环复用。"""
    clear_model_client_cache()
    get_vision_client.cache_clear()
    get_search_client.cache_clear()

    yield
    clear_model_client_cache()
    get_vision_client.cache_clear()
    get_search_client.cache_clear()


@pytest.fixture(autouse=True)
def disable_default_mcp_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """默认将 MCP 配置指向不存在路径，测试不隐式拉起真实 npx 服务。"""
    from app.agent.runtime import mcp as mcp_mod
    monkeypatch.setattr(mcp_mod, "DEFAULT_MCP_CONFIG", tmp_path / "disabled-mcp.json")


@pytest_asyncio.fixture()
async def test_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[AsyncEngine, None]:
    """创建独立 SQLite 文件并隔离 Redis 测试库 /15，允许后台任务并发访问并模拟连接取消。"""
    eng = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite'}",
        echo=False,
        connect_args={"timeout": 30},
    )
    async with eng.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    monkeypatch.setattr(db_mod, "engine", eng)
    redis_client = await init_redis(TEST_REDIS_URL)
    await redis_client.flushdb()
    try:
        yield eng
    finally:
        await redis_client.flushdb()
        await close_redis()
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
    agent.cfg = replace(
        getattr(agent, "cfg", settings),
        chat_workspace_dir=workspace_root,
        memory_dir=memory_root,
        personal_kb_dir=workspace_root.parent / "knowledge",
    )
    with patch("app.main.settings", agent.cfg), patch("app.main.TutorAgent", return_value=agent):
        application = create_app()
    transport = ASGITransport(app=application)
    return AsyncClient(transport=transport, base_url="http://testserver")


async def run_to_end(client: AsyncClient, url: str, **kwargs: Any) -> Any:
    """通过真实新接口启动任务并消费最终事件流，供业务回归测试复用。"""
    kwargs.setdefault("json", {"action": "regenerate"})
    response = await client.post(url, **kwargs)
    if response.status_code != 202:
        return response
    return await client.get(f"/api/v1/runs/{response.json()['data']['id']}/events", headers=kwargs.get("headers"))


@pytest.fixture()
def guard(tmp_path: Path) -> Any:
    """为命令与冲突预检测试提供真实原生路由后端。"""
    from app.agent.harness.middleware.filesystem import FileMutationMiddleware
    from app.agent.runtime.contracts import ChatPrincipal
    from app.agent.runtime.backend import build_backend
    backend = build_backend(ChatPrincipal("u", "c", tmp_path, tmp_path / "memory"),
                            skills_dir=tmp_path / "skills", shell_timeout=2, role="tutor")
    return FileMutationMiddleware(backend=backend)
