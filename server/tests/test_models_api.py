"""models.json 模型目录、配置主模型解析与用户选择持久化测试。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.llm import ModelError, resolve_user_model
from app.config.config import settings
from app.models import User
from app.services import models as model_service
from tests.token_support import make_model_spec, make_registry


def _registry() -> Any:
    """构造测试用模型注册表。"""
    return make_registry(
        make_model_spec(
            model="deepseek-chat",
            provider="deepseek",
            vision=False,
            context_window=65536,
            max_output_tokens=8192,
        ),
        make_model_spec(
            model="gpt-4o",
            provider="openai",
            vision=True,
            context_window=128000,
            max_output_tokens=16384,
            reasoning={"off": {"reasoning_effort": "none"}},
        ),
    )


def _patch_service(monkeypatch: pytest.MonkeyPatch) -> None:
    """将模型服务切换到测试注册表与测试主模型。"""
    monkeypatch.setattr(model_service.models, "REGISTRY", _registry())
    monkeypatch.setattr(
        model_service,
        "settings",
        replace(settings, agent=replace(settings.agent, model="deepseek-chat")),
    )


@pytest.mark.asyncio
async def test_list_and_select_models_persist_in_user_row(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录来自 models.json 注册表，用户选择持久化在 users.selected_model。"""
    _patch_service(monkeypatch)
    db_session.add(User(id="u-1", email="u1@example.com", username="u-1", password_hash="x"))
    db_session.add(User(id="u-2", email="u2@example.com", username="u-2", password_hash="x"))
    await db_session.commit()

    catalog = await model_service.list_models("u-1")
    assert catalog["object"] == "list"
    assert catalog["current"] == "deepseek-chat"
    assert [item["id"] for item in catalog["data"]] == ["deepseek-chat", "gpt-4o"]
    assert catalog["data"][0]["provider"] == "deepseek"
    assert catalog["data"][0]["input_budget"] == 57344
    assert catalog["data"][0]["reasoning_modes"] == ["low", "high", "max"]
    assert catalog["data"][1]["reasoning_modes"] == []

    assert await model_service.select_model(db_session, "u-1", "gpt-4o") == {"current": "gpt-4o"}
    assert (await model_service.list_models("u-1"))["current"] == "gpt-4o"
    assert (await model_service.list_models("u-2"))["current"] == "deepseek-chat"


@pytest.mark.asyncio
async def test_list_models_falls_back_when_saved_selection_missing(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """用户保存的模型已不在目录时回退到配置主模型。"""
    _patch_service(monkeypatch)
    db_session.add(User(
        id="u-3", email="u3@example.com", username="u-3", password_hash="x",
        selected_model="removed-model",
    ))
    await db_session.commit()
    assert (await model_service.list_models("u-3"))["current"] == "deepseek-chat"


@pytest.mark.asyncio
async def test_select_model_rejects_unknown_model(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """目录中不存在的模型在保存选择前被拒绝。"""
    _patch_service(monkeypatch)
    with pytest.raises(ModelError, match="不存在模型"):
        await model_service.select_model(db_session, "u-1", "unknown-model")


def test_resolve_user_model_prefers_valid_selection_and_falls_back_to_config_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """有效用户选择优先，未选择或失效选择使用配置主模型。"""
    monkeypatch.setattr(model_service.models, "REGISTRY", _registry())
    assert resolve_user_model("gpt-4o", "deepseek-chat").id == "gpt-4o"
    assert resolve_user_model(None, "deepseek-chat").id == "deepseek-chat"
    assert resolve_user_model("removed-model", "deepseek-chat").id == "deepseek-chat"
