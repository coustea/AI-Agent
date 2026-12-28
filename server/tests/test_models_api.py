"""配置驱动的模型目录与用户级切换服务测试：零外部网关控制面依赖。"""

from __future__ import annotations

import pytest

from app.agent.llm import ModelCapabilities, ModelError, ModelRuntime, build_model_runtime
from app.core.config import LLMSettings, ModelSpecSettings
from app.services import models as model_service


def _sample_llm_cfg() -> LLMSettings:
    """构造含两个不同提供方模型的测试 LLM 配置。"""
    return LLMSettings(
        default="deepseek-chat",
        base_url="https://api.default.test/v1",
        api_key="sk-default",
        models=(
            ModelSpecSettings(
                id="deepseek-chat",
                provider="deepseek",
                vision=False,
                context_window=65536,
                max_output_tokens=8192,
            ),
            ModelSpecSettings(
                id="gpt-4o",
                provider="openai",
                base_url="https://api.openai.test/v1",
                api_key="sk-openai",
                vision=True,
                context_window=128000,
                max_output_tokens=16384,
            ),
        ),
    )


def test_list_and_select_models_from_config() -> None:
    """模型目录直接从 llm 配置生成，按用户隔离切换且可随时切回其他模型。"""
    cfg = _sample_llm_cfg()
    catalog = model_service.list_models("u-1", cfg)
    assert catalog["object"] == "list"
    assert catalog["current"] == "deepseek-chat"
    assert [item["id"] for item in catalog["data"]] == ["deepseek-chat", "gpt-4o"]
    assert catalog["data"][1]["owned_by"] == "openai"
    assert catalog["data"][1]["image_inputs"] is True

    assert model_service.select_model("u-1", "gpt-4o", cfg) == {"current": "gpt-4o"}
    assert model_service.list_models("u-1", cfg)["current"] == "gpt-4o"
    # 不同用户选择互不影响
    assert model_service.list_models("u-2", cfg)["current"] == "deepseek-chat"


def test_select_model_rejects_unknown_or_unconfigured_model() -> None:
    """切换不存在或缺少凭据的模型时抛出 ModelError。"""
    cfg = _sample_llm_cfg()
    with pytest.raises(ModelError, match="不存在模型"):
        model_service.select_model("u-1", "unknown-model", cfg)

    no_key_cfg = LLMSettings(
        default="m1",
        base_url="https://api.example/v1",
        api_key="",
        models=(ModelSpecSettings(id="m1"),),
    )
    with pytest.raises(ModelError, match="未配置有效"):
        model_service.select_model("u-1", "m1", no_key_cfg)


def test_build_model_runtime_resolves_selected_model_and_connection() -> None:
    """build_model_runtime 按选中模型固定连接与目录能力快照。"""
    cfg = _sample_llm_cfg()
    rt_default = build_model_runtime(cfg)
    assert rt_default.model == "deepseek-chat"
    assert rt_default.base_url == "https://api.default.test/v1"
    assert rt_default.api_key == "sk-default"
    assert rt_default.capabilities.vision is False

    rt_openai = build_model_runtime(cfg, selected_model="gpt-4o")
    assert rt_openai.model == "gpt-4o"
    assert rt_openai.base_url == "https://api.openai.test/v1"
    assert rt_openai.api_key == "sk-openai"
    assert rt_openai.capabilities.vision is True
    assert rt_openai.capabilities_for("deepseek-chat").vision is False


def test_build_model_runtime_rejects_empty_or_missing_credentials() -> None:
    """未配置模型或缺少 API Key 时抛出明确 ModelError。"""
    with pytest.raises(ModelError, match="未在 server/config.yaml"):
        build_model_runtime(LLMSettings())

    with pytest.raises(ModelError, match="API Key"):
        build_model_runtime(LLMSettings(default="m1", base_url="https://api.test/v1", api_key=""))


def test_resolve_review_model_prefers_override_then_current_then_first_vision() -> None:
    """review 模型解析按显式覆盖 -> 当前视觉模型 -> 目录首个视觉模型依次回退。"""
    def caps(vision: bool) -> ModelCapabilities:
        return ModelCapabilities(vision=vision, context_window=1000, max_output_tokens=100, input_budget=850)

    catalog = {"a-text": caps(False), "b-vision": caps(True), "c-vision": caps(True)}
    text_runtime = ModelRuntime(model="a-text", api_key="k", base_url="https://api.test/v1", catalog=catalog)
    assert text_runtime.resolve_review_model("") == "b-vision"
    assert text_runtime.resolve_review_model("c-vision") == "c-vision"
    with pytest.raises(ModelError, match="未开启图像输入能力"):
        text_runtime.resolve_review_model("a-text")

    vision_runtime = ModelRuntime(model="b-vision", api_key="k", base_url="https://api.test/v1", catalog=catalog)
    assert vision_runtime.resolve_review_model("") == "b-vision"
    with pytest.raises(ModelError, match="没有开启图像输入能力的模型"):
        ModelRuntime(model="a-text", api_key="k", base_url="https://api.test/v1", catalog={"a-text": caps(False)}).resolve_review_model("")
