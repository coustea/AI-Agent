"""Pytest 共享测试夹具：内存异步 SQLite、隔离工作区与可注入测试客户端。"""

from __future__ import annotations

from collections.abc import AsyncGenerator, Iterator
from dataclasses import replace
import os
from pathlib import Path
import sys
from typing import Any
from unittest.mock import patch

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
                         skills_dir=root / "test-skills", shell_timeout=2)


@pytest.fixture(autouse=True)
def default_model_runtime() -> Iterator[Any]:
    """为 API 测试夹具安装模型运行时替身；生产路径始终要求服务层显式传入运行时。"""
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
def isolate_model_selection() -> Iterator[None]:
    """清理进程内用户模型选择状态，防止测试间互相干扰。"""
    from app.services.models import clear_selected_models

    clear_selected_models()
    yield
    clear_selected_models()


@pytest.fixture(autouse=True)
def disable_default_mcp_config(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """默认将 MCP 配置指向不存在路径，测试不隐式拉起真实 npx 服务。"""
    from app.agent.mcp import runtime as mcp_mod
    monkeypatch.setattr(mcp_mod, "DEFAULT_MCP_CONFIG", tmp_path / "disabled-mcp.json")


@pytest_asyncio.fixture()
async def test_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[AsyncEngine, None]:
    """创建独立 SQLite 文件，允许后台任务并发访问并模拟连接取消。"""
    eng = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.sqlite'}",
        echo=False,
        connect_args={"timeout": 30},
    )
    async with eng.begin() as conn:
        await conn.run_sync(SQLModel.metadata.create_all)
    monkeypatch.setattr(db_mod, "engine", eng)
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
    from app.core.config import ModelSpecSettings

    base_cfg = getattr(agent, "cfg", settings)
    default_runtime = get_default_model_runtime()
    default_caps = default_runtime.capabilities
    models = base_cfg.llm.models
    if not any(spec.id == default_runtime.model for spec in models):
        models = (
            ModelSpecSettings(
                id=default_runtime.model,
                provider=default_caps.provider,
                vision=default_caps.vision,
                context_window=default_caps.context_window,
                max_output_tokens=default_caps.max_output_tokens,
                input_budget=default_caps.input_budget,
            ),
            *models,
        )
    agent.cfg = replace(
        base_cfg,
        chat_workspace_dir=workspace_root,
        memory_dir=memory_root,
        personal_kb_dir=workspace_root.parent / "knowledge",
        chroma_dir=workspace_root.parent / "chroma",
        llm=replace(
            base_cfg.llm,
            default=default_runtime.model,
            base_url=default_runtime.base_url or base_cfg.llm.base_url or "http://test.local/v1",
            api_key=base_cfg.llm.api_key or default_runtime.api_key,
            models=models,
        ),
    )

    async def test_resolve_runtime(_user_id: str) -> Any:
        """供测试桩返回预置的默认模型运行时。"""
        return get_default_model_runtime()

    if not hasattr(agent, "resolve_runtime"):
        agent.resolve_runtime = test_resolve_runtime

    with (
        patch("app.main.settings", agent.cfg),
        patch("app.main.TutorAgent", return_value=agent),
        patch(
            "app.main.LearnerProfileUpdater",
            return_value=profile_updater or _NoopProfileUpdater(),
        ),
    ):
        application = create_app()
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
