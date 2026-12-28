"""网关配置加载的字段绑定、应用策略默认值与部署模型一致性。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.core import config as config_mod
from app.core.config import AgentSettings, load_settings, settings


def test_config_loads_declared_fields_and_ignores_extras(monkeypatch: pytest.MonkeyPatch) -> None:
    """配置按已声明字段绑定，不存在的字段不影响启动；模型能力不再来自本地配置。"""
    monkeypatch.setattr(config_mod, "_RAW", {
        "model_gate": {"base_url": "http://gateway.test"},
        "app": {"port": 0},
        "agent": {
            "context": {"tool_results_keep": 7},
            "supports_vision": False,
            "unknown_flag": True,
        },
        "database": {"pool_sz": 10},
    })
    loaded = load_settings()
    assert loaded.model_gate.base_url == "http://gateway.test"
    assert loaded.port == 0
    assert loaded.agent.context.tool_results_keep == 7
    assert not hasattr(loaded.agent, "supports_vision")


def test_model_gate_root_url_removes_v1_suffix() -> None:
    """控制面根地址由 SDK 基地址去掉 /v1 后缀派生。"""
    loaded = load_settings({"model_gate": {"base_url": "http://gateway.test/v1/"}})
    assert loaded.model_gate.base_url == "http://gateway.test/v1/"
    assert loaded.model_gate.root_url == "http://gateway.test"


def test_deployment_config_matches_gateway_contract() -> None:
    """本地部署配置必须与 Plan-A model.json 一致；可选视觉模型覆写若非空则必须已登记。"""
    assert settings.model_gate.base_url.rstrip("/").endswith("/v1")
    assert settings.model_gate.root_url == settings.model_gate.base_url.rstrip("/").removesuffix("/v1")
    model_config = Path(__file__).resolve().parents[2] / "model-gate" / "model.json"
    if not model_config.exists():
        pytest.skip("本地未提供 model-gate/model.json")
    catalog = json.loads(model_config.read_text(encoding="utf-8")) or {}
    ids = {
        model_id
        for group in (catalog.get("providers") or {}).values()
        for model_id in (group or {})
    }
    assert catalog.get("default") in ids
    if settings.agent.vision.model:
        assert settings.agent.vision.model in ids


@pytest.mark.asyncio
async def test_gateway_http_client_reuses_and_closes() -> None:
    """同一事件循环内重复获取网关 HTTP 客户端会复用实例，关闭后重建新实例。"""
    from app.agent.llm import close_gateway_http_clients, gateway_http_client

    first = gateway_http_client()
    second = gateway_http_client()
    assert first is second
    assert not first.is_closed
    await close_gateway_http_clients()
    assert first.is_closed
    third = gateway_http_client()
    assert third is not first
    await close_gateway_http_clients()


def test_agent_settings_keep_application_policies_only() -> None:
    """Agent 默认配置只保留应用层策略（含动态压缩阈值），静态模型能力与预算字段已删除。"""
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
