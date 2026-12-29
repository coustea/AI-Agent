"""models.json 模型注册表解析与 config.yaml 严格读取测试。"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from app.config import config as config_mod
from app.config import models
from app.config.config import load_settings, settings


def _raw() -> dict[str, Any]:
    """构造字段完整的 models.json 测试数据。"""
    return {
        "timeout_seconds": 12.5,
        "max_retries": 2,
        "providers": {
            "p1": {
                "base_url": "https://p1.example/v1",
                "api_key": "sk-secret",
                "models": [
                    {
                        "id": "m1",
                        "upstream_model": "upstream-m1",
                        "inputs": ["text", "image"],
                        "context_window": 100000,
                        "max_output_tokens": 10000,
                        "output_limit_field": "max_tokens",
                        "stream_usage": False,
                        "reasoning": {
                            "off": {"reasoning_effort": "none"},
                            "high": {"thinking": {"type": "enabled"}, "reasoning_effort": "high"},
                        },
                    }
                ],
            },
            "p2": {
                "base_url": "https://p2.example/v1",
                "api_key": "sk-other",
                "models": [
                    {
                        "id": "m2",
                        "upstream_model": "m2",
                        "inputs": ["text"],
                        "context_window": 8192,
                        "max_output_tokens": 1024,
                        "output_limit_field": "",
                        "stream_usage": True,
                        "reasoning": {},
                    }
                ],
            },
        },
    }


def test_parse_registry_reads_config_values_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型注册表按配置字面量加载，不读取环境变量替换 api_key。"""
    monkeypatch.setenv("TEST_MODEL_KEY", "sk-env")
    registry = models.parse_registry(_raw())
    assert [spec.id for spec in registry.models] == ["m1", "m2"]
    assert not hasattr(registry, "default")
    spec = registry.get("m1")
    assert spec is not None
    assert spec.provider == "p1" and spec.owned_by == "p1"
    assert spec.upstream_model == "upstream-m1"
    assert spec.vision is True
    assert spec.input_budget == 90000
    assert spec.output_limit_field == "max_tokens"
    assert spec.stream_usage is False
    assert spec.reasoning_modes == ("high",)
    assert spec.api_key == "sk-secret"
    assert "sk-secret" not in repr(spec)
    other = registry.get("m2")
    assert other is not None and other.vision is False and other.reasoning_modes == ()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw.pop("timeout_seconds"),
        lambda raw: raw.pop("max_retries"),
        lambda raw: raw["providers"]["p1"].pop("api_key"),
        lambda raw: raw["providers"]["p1"]["models"][0].pop("upstream_model"),
        lambda raw: raw["providers"]["p1"]["models"][0].pop("inputs"),
        lambda raw: raw["providers"]["p1"]["models"][0].pop("output_limit_field"),
        lambda raw: raw["providers"]["p1"]["models"][0].pop("stream_usage"),
        lambda raw: raw["providers"]["p1"]["models"][0].pop("reasoning"),
    ],
)
def test_parse_registry_rejects_missing_required_fields(mutate: Any) -> None:
    """所有字段必须显式写在 models.json 中，缺失即启动失败。"""
    raw = _raw()
    mutate(raw)
    with pytest.raises(ValueError, match="必填字段"):
        models.parse_registry(raw)


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda raw: raw["providers"]["p1"]["models"].append(copy.deepcopy(raw["providers"]["p1"]["models"][0])), "重复"),
        (lambda raw: raw["providers"]["p1"]["models"][0].update(max_output_tokens=100000), "小于 context_window"),
        (lambda raw: raw["providers"]["p1"]["models"][0].update(reasoning={"high": {"reasoning_effort": "high"}}), "off"),
        (lambda raw: raw["providers"]["p1"]["models"][0].update(output_limit_field="max_output"), "output_limit_field"),
        (lambda raw: raw["providers"]["p1"]["models"][0].update(context_window=0), "context_window"),
        (lambda raw: raw["providers"]["p1"].update(api_key="   "), "api_key"),
    ],
)
def test_parse_registry_rejects_invalid_config(mutate: Any, message: str) -> None:
    """非法字段、重复 ID 与缺少 off 档位在启动加载时直接报错。"""
    raw = _raw()
    mutate(raw)
    with pytest.raises(ValueError, match=message):
        models.parse_registry(copy.deepcopy(raw))


def test_load_registry_reads_models_json_file(tmp_path: Path) -> None:
    """load_registry 从文件读取 JSON 并返回注册表。"""
    path = tmp_path / "models.json"
    path.write_text(json.dumps(_raw()), encoding="utf-8")
    registry = models.load_registry(path)
    assert registry.get("m1") is not None


@pytest.mark.parametrize(
    "mutate",
    [
        lambda raw: raw["agent"].pop("model"),
        lambda raw: raw["agent"]["vision"].pop("model"),
    ],
)
def test_config_requires_agent_models(mutate: Any) -> None:
    """主模型与视觉模型必须在 config.yaml 中显式声明。"""
    raw = copy.deepcopy(config_mod._RAW)
    mutate(raw)
    with pytest.raises(ValueError, match="agent"):
        load_settings(raw)


def test_validate_model_config_checks_main_and_vision_models(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """启动校验要求主模型存在，视觉模型存在且支持图片输入。"""
    from dataclasses import replace

    from app.agent.llm import ModelError, validate_model_config

    monkeypatch.setattr(models, "REGISTRY", models.parse_registry(_raw()))
    base = load_settings()
    cfg = replace(base, agent=replace(
        base.agent,
        model="m1",
        vision=replace(base.agent.vision, model="m1"),
    ))
    validate_model_config(cfg)

    bad_main = replace(cfg, agent=replace(cfg.agent, model="missing"))
    with pytest.raises(ModelError, match="不存在模型"):
        validate_model_config(bad_main)

    text_vision = replace(cfg, agent=replace(
        cfg.agent, vision=replace(cfg.agent.vision, model="m2"),
    ))
    with pytest.raises(ModelError, match="未开启图像输入能力"):
        validate_model_config(text_vision)


def test_config_loads_declared_fields_and_ignores_extras() -> None:
    """应用配置不包含模型段，按已声明字段绑定并忽略未知扩展字段。"""
    raw = copy.deepcopy(config_mod._RAW)
    raw["app"]["port"] = 0
    raw["agent"]["execution"]["max_model_calls"] = 50
    raw["agent"]["supports_vision"] = False
    raw["agent"]["unknown_flag"] = True
    raw["database"]["pool_sz"] = 10
    loaded = load_settings(raw)
    assert loaded.port == 0
    assert loaded.agent.execution.max_model_calls == 50
    assert not hasattr(loaded, "llm")
    assert not hasattr(loaded.agent, "supports_vision")


def test_agent_settings_keep_application_policies_only() -> None:
    """Agent 配置只保留执行与图片分析策略，不拥有上下文预算或 Token 阈值。"""
    assert settings.agent.execution.max_model_calls == 200
    assert not hasattr(settings.agent, "context")
    for removed in ("context_window", "max_output_tokens", "supports_vision", "supports_tools"):
        assert not hasattr(settings.agent, removed)
