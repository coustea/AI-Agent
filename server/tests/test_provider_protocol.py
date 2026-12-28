"""配置加载的字段绑定、多模型 llm 配置解析与应用策略默认值。"""

from __future__ import annotations

import pytest

from app.core import config as config_mod
from app.core.config import AgentSettings, load_settings, settings


def test_config_loads_declared_fields_and_ignores_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置按已声明字段绑定，不存在的字段不影响启动。"""
    monkeypatch.setattr(config_mod, "_RAW", {
        "llm": {
            "default": "gpt-4o",
            "base_url": "https://api.openai.test/v1",
            "api_key": "sk-test",
        },
        "app": {"port": 0},
        "agent": {
            "context": {"tool_results_keep": 7},
            "supports_vision": False,
            "unknown_flag": True,
        },
        "database": {"pool_sz": 10},
    })
    loaded = load_settings()
    assert loaded.llm.default == "gpt-4o"
    assert loaded.llm.base_url == "https://api.openai.test/v1"
    assert loaded.llm.enabled is True
    assert len(loaded.llm.models) == 1
    assert loaded.llm.models[0].id == "gpt-4o"
    assert loaded.port == 0
    assert loaded.agent.context.tool_results_keep == 7
    assert not hasattr(loaded.agent, "supports_vision")


def test_llm_requires_base_url_and_api_key_and_supports_per_model_override() -> None:
    """默认模型需具备 base_url 与 api_key 才启用；单模型可覆盖自己的连接配置。"""
    without_key = load_settings({
        "llm": {"default": "demo", "base_url": "https://api.example/v1"},
    })
    assert without_key.llm.base_url == "https://api.example/v1"
    assert not without_key.llm.enabled

    with_override = load_settings({
        "llm": {
            "default": "deepseek-chat",
            "models": [
                {
                    "id": "deepseek-chat",
                    "provider": "deepseek",
                    "base_url": "https://api.deepseek.com/v1",
                    "api_key": "sk-ds-secret",
                    "vision": False,
                    "context_window": 65536,
                    "max_output_tokens": 8192,
                },
            ],
        },
    })
    assert with_override.llm.enabled
    spec = with_override.llm.find_model("deepseek-chat")
    assert spec is not None
    assert with_override.llm.effective_connection(spec) == ("https://api.deepseek.com/v1", "sk-ds-secret")
    assert "sk-ds-secret" not in repr(with_override.llm)
    assert "sk-ds-secret" not in repr(spec)


def test_llm_rejects_duplicate_model_ids() -> None:
    """llm.models 出现重复模型 ID 时启动校验直接报错。"""
    with pytest.raises(ValueError, match="重复模型 ID"):
        load_settings({
            "llm": {
                "models": [
                    {"id": "dup-model"},
                    {"id": "dup-model"},
                ],
            },
        })


def test_deployment_config_declares_llm_v1_base_url_and_models() -> None:
    """仓库默认配置声明了 llm 段、标准 /v1 基地址与默认模型。"""
    assert settings.llm.base_url.rstrip("/").endswith("/v1")
    assert settings.llm.default
    assert settings.llm.find_model(settings.llm.default) is not None


def test_agent_settings_keep_application_policies_only() -> None:
    """Agent 默认配置只保留应用层策略（含动态压缩阈值）。"""
    default = AgentSettings()
    assert default.context.tool_results_keep == 5
    assert default.context.clear_tools_ratio == 0.72
    assert default.context.summarize_ratio == 0.85
    assert default.context.summarize_keep_messages == 8
    assert default.context.target_ratio == 0.5
    assert default.execution.max_model_calls == 200
    assert not hasattr(default.execution, "worker_max_model_calls")
    assert not hasattr(default.execution, "explorer_max_model_calls")
    for removed in ("context_window", "max_output_tokens", "supports_vision", "supports_tools"):
        assert not hasattr(default, removed)
        assert not hasattr(settings.agent, removed)
