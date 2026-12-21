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
# 测试只访问本机临时 HTTP 服务；隔离系统代理，避免回环请求被送到用户代理。
for _proxy_env in ("NO_PROXY", "no_proxy"):
    _hosts = [item.strip() for item in os.environ.get(_proxy_env, "").split(",") if item.strip()]
    for _host in ("127.0.0.1", "localhost", "::1"):
        if _host not in _hosts:
            _hosts.append(_host)
    os.environ[_proxy_env] = ",".join(_hosts)

from httpx import ASGITransport, AsyncClient
import pytest
from deepagents.backends import CompositeBackend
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
from app.agent.sandbox import build_backend
from app.agent.execution.contracts import ChatPrincipal
from tests.token_support import (  # noqa: E402
    clear_default_model_runtime,
    get_default_model_runtime,
    set_default_model_runtime,
)
from app.agent.tools.web_search import get_search_client  # noqa: E402
from app.main import create_app  # noqa: E402
from app.core.config import settings  # noqa: E402


def workspace_backend(root: Path) -> CompositeBackend:
    """按测试提供的会话目录装配 Tutor 的真实文件挂载。"""
    return build_backend(ChatPrincipal("u", "c", root, root / "private-memory"),
                         skills_dir=root / "test-skills", shell_timeout=2, role="tutor")


@pytest.fixture(autouse=True)
def default_model_runtime() -> Iterator[Any]:
    """为 API 测试夹具安装模型运行时替身；生产 require_runtime 始终要求显式入参。"""
    from tests.token_support import make_runtime

    runtime = make_runtime(model="test/model")
    set_default_model_runtime(runtime)
    try:
        yield runtime
    finally:
        clear_default_model_runtime()


@pytest.fixture(autouse=True)
def isolate_auxiliary_models(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """清理搜索客户端缓存，防止测试跨配置复用连接。"""
    get_search_client.cache_clear()
    yield
    get_search_client.cache_clear()


@pytest.fixture(autouse=True)
def disable_default_mcp_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """默认将 MCP 配置指向不存在路径，测试不隐式拉起真实 npx 服务。"""
    from app.agent.mcp import runtime as mcp_mod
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


class _NoopProfileUpdater:
    """API 测试默认禁用后台画像模型调用，专项测试单独注入替身。"""

    def schedule(self, **kwargs: Any) -> None:
        """忽略运行完成通知。"""
        return None

    async def close(self) -> None:
        """无后台任务需要关闭。"""
        return None


def make_test_client(
    *,
    agent: Any,
    workspace_root: Path,
    memory_root: Path,
    profile_updater: Any = None,
) -> AsyncClient:
    """构造绑定测试 FastAPI 实例的异步 HTTP 客户端并注入测试模型访问夹具。"""
    agent.cfg = replace(
        getattr(agent, "cfg", settings),
        chat_workspace_dir=workspace_root,
        memory_dir=memory_root,
        personal_kb_dir=workspace_root.parent / "knowledge",
        chroma_dir=workspace_root.parent / "chroma",
    )
    async def resolve_runtime(_user_id: str, _conversation_id: str) -> Any:
        return get_default_model_runtime()

    with (
        patch("app.main.settings", agent.cfg),
        patch("app.main.TutorAgent", return_value=agent),
        patch(
            "app.main.LearnerProfileUpdater",
            return_value=profile_updater or _NoopProfileUpdater(),
        ),
    ):
        application = create_app()
        application.state.run_service._runtime_for = resolve_runtime
    transport = ASGITransport(app=application)
    return AsyncClient(transport=transport, base_url="http://testserver")


async def run_to_end(client: AsyncClient, url: str, **kwargs: Any) -> Any:
    """通过真实新接口启动任务并消费最终事件流，供业务回归测试复用。"""
    kwargs.setdefault("json", {"action": "regenerate", "reasoning": "off"})
    response = await client.post(url, **kwargs)
    if response.status_code != 202:
        return response
    return await client.get(f"/api/v1/runs/{response.json()['data']['id']}/events", headers=kwargs.get("headers"))


@pytest.fixture
def rag_embeddings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    """离线测试替换嵌入请求并隔离 Chroma 与个人知识库目录，其余文件与检索走真实实现。"""
    from app.core import config as app_config
    from app.rag import store as rag_store

    def embed(texts: list[str]) -> list[list[float]]:
        """按关键词返回确定性二维测试向量。"""
        return [[1.0, 0.0] if "TCP" in text or "银行家" in text else [0.0, 1.0] for text in texts]

    isolated = replace(
        app_config.settings,
        personal_kb_dir=tmp_path / "knowledge",
        chroma_dir=tmp_path / "chroma",
    )
    monkeypatch.setattr(app_config, "settings", isolated)
    monkeypatch.setattr(rag_store, "embed", embed)
    rag_store._client.cache_clear()
    try:
        yield
    finally:
        rag_store._client.cache_clear()
