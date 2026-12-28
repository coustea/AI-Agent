"""标准 OpenAI 模型目录发现、用户切换与视觉回退测试。"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from app.agent import llm as llm_module
from app.agent.llm import ModelCatalog, ModelError, ModelSpec, fetch_model_catalog, invalidate_model_cache
from app.core.config import LLMSettings
from app.services import models as model_service


def _catalog() -> ModelCatalog:
    """构造测试用模型目录，包含能力与可选推理档位。"""
    return ModelCatalog(
        models=(
            ModelSpec(
                id="deepseek-chat",
                owned_by="deepseek",
                vision=False,
                context_window=65536,
                max_output_tokens=8192,
                input_budget=54000,
                reasoning_modes=("none", "low", "high"),
            ),
            ModelSpec(
                id="gpt-4o",
                owned_by="openai",
                vision=True,
                context_window=128000,
                max_output_tokens=16384,
                input_budget=105000,
                reasoning_modes=("none",),
            ),
        ),
        default_model="deepseek-chat",
    )


@pytest.mark.asyncio
async def test_list_and_select_models_from_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型目录来自标准 /v1/models，用户切换只保存在本地选择表并覆盖 current。"""
    async def fake_catalog(_cfg: Any = None) -> ModelCatalog:
        """返回固定模型目录。"""
        return _catalog()

    monkeypatch.setattr(model_service, "fetch_model_catalog", fake_catalog)
    model_service.clear_selected_models()
    catalog = await model_service.list_models("u-1")
    assert catalog["object"] == "list"
    assert catalog["current"] == "deepseek-chat"
    assert [item["id"] for item in catalog["data"]] == ["deepseek-chat", "gpt-4o"]
    assert catalog["data"][1]["reasoning_modes"] == ["none"]

    assert await model_service.select_model("u-1", "gpt-4o") == {"current": "gpt-4o"}
    assert (await model_service.list_models("u-1"))["current"] == "gpt-4o"
    assert (await model_service.list_models("u-2"))["current"] == "deepseek-chat"
    model_service.clear_selected_models()


@pytest.mark.asyncio
async def test_select_model_rejects_unknown_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """目录中不存在的模型在本地选择前被拒绝。"""
    async def fake_catalog(_cfg: Any = None) -> ModelCatalog:
        """返回固定模型目录。"""
        return _catalog()

    monkeypatch.setattr(model_service, "fetch_model_catalog", fake_catalog)
    with pytest.raises(ModelError, match="不存在模型"):
        await model_service.select_model("u-1", "unknown-model")


@pytest.mark.asyncio
async def test_fetch_model_catalog_supports_standard_openai_models_without_extra_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """标准 OpenAI/DeepSeek/Ollama /v1/models 仅返回 id/owned_by 时也能正常工作不报错。"""
    invalidate_model_cache()

    class _FakeModels:
        async def list(self) -> Any:
            return SimpleNamespace(
                data=[
                    SimpleNamespace(id="gpt-4o-mini", owned_by="openai", model_extra={}),
                    SimpleNamespace(
                        id="gateway-model",
                        owned_by="custom",
                        model_extra={
                            "image_inputs": False,
                            "max_input_tokens": 32768,
                            "max_output_tokens": 4096,
                            "input_budget": 28000,
                            "reasoning_modes": ["none", "high"],
                        },
                    ),
                ],
                model_extra={"current": "gateway-model"},
            )

    class _FakeClient:
        def __init__(self, **_kwargs: Any) -> None:
            self.models = _FakeModels()

        async def close(self) -> None:
            return None

    monkeypatch.setattr(llm_module.openai, "AsyncOpenAI", _FakeClient)
    cfg = LLMSettings(base_url="http://standard.local/v1", api_key="sk-test")
    catalog = await fetch_model_catalog(cfg)
    assert catalog.default_model == "gateway-model"
    plain = catalog.get("gpt-4o-mini")
    assert plain is not None and plain.vision is True and plain.input_budget == 0 and plain.reasoning_modes is None
    enriched = catalog.get("gateway-model")
    assert enriched is not None and enriched.vision is False and enriched.input_budget == 28000
    assert enriched.reasoning_modes == ("none", "high")
    invalidate_model_cache()


def test_resolve_review_model_prefers_override_then_current_then_first_vision() -> None:
    """review 模型解析按显式覆盖 -> 当前视觉模型 -> 目录首个视觉模型依次回退。"""
    text_spec = ModelSpec(id="a-text", vision=False)
    vision_b = ModelSpec(id="b-vision", vision=True)
    vision_c = ModelSpec(id="c-vision", vision=True)
    catalog = ModelCatalog(models=(text_spec, vision_b, vision_c), default_model="a-text")

    assert catalog.resolve_review_model(text_spec, "") == "b-vision"
    assert catalog.resolve_review_model(text_spec, "c-vision") == "c-vision"
    with pytest.raises(ModelError, match="未开启图像输入能力"):
        catalog.resolve_review_model(text_spec, "a-text")
    assert catalog.resolve_review_model(vision_b, "") == "b-vision"
    with pytest.raises(ModelError, match="没有开启图像输入能力的模型"):
        ModelCatalog(models=(text_spec,), default_model="a-text").resolve_review_model(text_spec, "")
