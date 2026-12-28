"""配置加载：通用 OpenAI 兼容 llm 配置段与应用策略默认值。"""

from __future__ import annotations

import pytest

from app.core import config as config_mod
from app.core.config import AgentSettings, load_settings, settings


def test_config_loads_declared_fields_and_ignores_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置按已声明字段绑定，未知扩展字段不影响启动。"""
    monkeypatch.setattr(config_mod, "_RAW", {
        "llm": {
            "base_url": "http://127.0.0.1:9998/v1",
            "api_key": "sk-test",
            "model": "deepseek-chat",
        },
        "app": {"port": 0},
        "agent": {
            "execution": {"max_model_calls": 50},
            "supports_vision": False,
            "unknown_flag": True,
        },
        "database": {"pool_sz": 10},
    })
    loaded = load_settings()
    assert loaded.llm.base_url == "http://127.0.0.1:9998/v1"
    assert loaded.llm.api_key == "sk-test"
    assert loaded.llm.model == "deepseek-chat"
    assert loaded.llm.enabled is True
    assert loaded.port == 0
    assert loaded.agent.execution.max_model_calls == 50
    assert not hasattr(loaded.agent, "supports_vision")
    assert not hasattr(loaded, "model_gate")


def test_llm_requires_base_url_and_api_key() -> None:
    """接口地址与 API Key 任一缺失时不启用模型调用，repr 不泄露密钥。"""
    without_key = load_settings({"llm": {"base_url": "http://127.0.0.1:9998/v1"}})
    assert without_key.llm.base_url == "http://127.0.0.1:9998/v1"
    assert not without_key.llm.enabled
    assert "sk-secret" not in repr(load_settings({
        "llm": {"base_url": "http://127.0.0.1:9998/v1", "api_key": "sk-secret"},
    }).llm)


def test_deployment_config_declares_openai_v1_base_url() -> None:
    """仓库默认配置声明标准 /v1 基地址，不绑定特定网关私有字段。"""
    assert settings.llm.base_url.rstrip("/").endswith("/v1")
    assert not hasattr(settings, "model_gate")


def test_agent_settings_keep_application_policies_only() -> None:
    """Agent 配置只保留执行与图片分析策略，不拥有上下文预算或 Token 阈值。"""
    default = AgentSettings()
    assert default.execution.max_model_calls == 200
    assert not hasattr(default, "context")
    for removed in ("context_window", "max_output_tokens", "supports_vision", "supports_tools"):
        assert not hasattr(default, removed)
        assert not hasattr(settings.agent, removed)
