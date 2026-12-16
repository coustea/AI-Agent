"""跨厂商 Wire 协议矩阵、视觉统一协议与全量严格配置校验测试。"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from app.agent.runtime.model import build_chat_model, build_vision_model, configure_model_thinking
from app.agent.runtime.providers import describe_endpoint_protocol, protocol_warnings
from app.core import config as config_mod
from app.core.config import ModelSettings, VisionSettings, load_settings, settings


async def _capture_wire_json(
    client: Any,
    messages: list[Any],
    *,
    bind_kwargs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """用 httpx.MockTransport 截获 OpenAI SDK 发往网络层的真实 JSON 请求体。"""
    captured: list[dict[str, Any]] = []

    async def _handler(request: httpx.Request) -> httpx.Response:
        """记录原始请求字节并返回合法的非流式完成响应。"""
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "created": 1,
                "model": "test",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "ok"},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
            },
        )

    transport = httpx.MockTransport(_handler)
    async with httpx.AsyncClient(transport=transport) as http_client:
        # 使用非流式副本复用同一协议配置，直接抓取完整 HTTP JSON 报文。
        probe = client.model_copy(update={"streaming": False})
        probe.root_async_client = probe.root_async_client.copy(http_client=http_client)
        probe.async_client = probe.root_async_client.chat.completions
        runnable = probe.bind(**bind_kwargs) if bind_kwargs else probe
        await runnable.ainvoke(messages)
    assert len(captured) == 1
    return captured[0]


@pytest.mark.parametrize(
    "provider,model_name,effort,enable_thinking,expected",
    [
        # 1. NVIDIA NIM — Nemotron-3 Ultra（当前默认主模型）
        (
            "nvidia",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "high",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "high",
                "chat_template_kwargs": {"enable_thinking": True},
                "has_sampling": True,
            },
        ),
        (
            "nvidia",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "low",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "medium",
                "chat_template_kwargs": {"enable_thinking": True},
                "has_sampling": True,
            },
        ),
        (
            "nvidia",
            "nvidia/nemotron-3-ultra-550b-a55b",
            "high",
            False,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "none",
                "chat_template_kwargs": {"enable_thinking": False},
                "has_sampling": True,
            },
        ),
        # 2. NVIDIA NIM — MiniMax 托管模型
        (
            "nvidia",
            "minimaxai/minimax-m3.1-flash",
            "high",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": None,
                "chat_template_kwargs": {"thinking_mode": "enabled", "reasoning_effort": "high"},
                "has_sampling": True,
            },
        ),
        (
            "nvidia",
            "minimaxai/minimax-m3.1-flash",
            "high",
            False,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": None,
                "chat_template_kwargs": {"thinking_mode": "disabled"},
                "has_sampling": True,
            },
        ),
        # 3. NVIDIA NIM — DeepSeek 托管模型
        (
            "nvidia",
            "deepseek-ai/deepseek-v3.2",
            "medium",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "high",
                "chat_template_kwargs": {"thinking": True},
                "has_sampling": True,
            },
        ),
        # 4. DeepSeek 官方 API
        (
            "deepseek",
            "deepseek-chat",
            "max",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "max",
                "thinking": {"type": "enabled"},
                "has_sampling": False,
            },
        ),
        (
            "deepseek",
            "deepseek-chat",
            "max",
            False,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": None,
                "thinking": {"type": "disabled"},
                "has_sampling": True,
            },
        ),
        # 5. MiniMax 官方 API
        (
            "minimax",
            "MiniMax-M4",
            "xhigh",
            True,
            {
                "token_key": "max_completion_tokens",
                "absent_token_key": "max_tokens",
                "reasoning_effort": "xhigh",
                "reasoning_split": True,
                "has_sampling": True,
            },
        ),
        (
            "minimax",
            "MiniMax-M4",
            "xhigh",
            False,
            {
                "token_key": "max_completion_tokens",
                "absent_token_key": "max_tokens",
                "reasoning_effort": "low",
                "reasoning_split": True,
                "has_sampling": True,
            },
        ),
        # 6. OpenAI GPT-5 混合推理模型
        (
            "openai",
            "gpt-5.2",
            "high",
            True,
            {
                "token_key": "max_completion_tokens",
                "absent_token_key": "max_tokens",
                "reasoning_effort": "high",
                "has_sampling": False,
            },
        ),
        (
            "openai",
            "gpt-5.2",
            "high",
            False,
            {
                "token_key": "max_completion_tokens",
                "absent_token_key": "max_tokens",
                "reasoning_effort": "none",
                "has_sampling": True,
            },
        ),
        # 7. OpenAI 标准非推理模型
        (
            "openai",
            "gpt-4o",
            None,
            True,
            {
                "token_key": "max_completion_tokens",
                "absent_token_key": "max_tokens",
                "reasoning_effort": None,
                "has_sampling": True,
            },
        ),
        # 8. DashScope 通义千问
        (
            "dashscope",
            "qwen3-max",
            "medium",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": None,
                "enable_thinking": True,
                "thinking_budget": 1024,
                "has_sampling": True,
            },
        ),
        (
            "dashscope",
            "qwen3-max",
            "medium",
            False,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": None,
                "enable_thinking": False,
                "has_sampling": True,
            },
        ),
        # 9. llama.cpp Qwen3 与通用模板
        (
            "llamacpp",
            "Qwen3-32B",
            "high",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "high",
                "chat_template_kwargs": {"enable_thinking": True},
                "has_sampling": True,
            },
        ),
        (
            "llamacpp",
            "gpt-oss-120b",
            "medium",
            False,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "none",
                "has_sampling": True,
            },
        ),
        # 10. 通用 OpenAI 兼容网关
        (
            "openai_compatible",
            "custom-reasoning-model",
            "high",
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": "high",
                "has_sampling": True,
            },
        ),
        (
            "openai_compatible",
            "custom-plain-model",
            None,
            True,
            {
                "token_key": "max_tokens",
                "absent_token_key": "max_completion_tokens",
                "reasoning_effort": None,
                "has_sampling": True,
            },
        ),
    ],
)
async def test_cross_provider_wire_json_matrix(
    provider: Any,
    model_name: str,
    effort: Any,
    enable_thinking: bool,
    expected: dict[str, Any],
) -> None:
    """验证 7 大厂商 × 模型族 × 思考开关在网络层的真实 HTTP JSON 字段完全符合协议。"""
    llm = ModelSettings(
        provider=provider,
        base_url="https://api.example.test/v1",
        api_key="sk-test",
        model=model_name,
        temperature=0.8,
        top_p=0.92,
        reasoning_effort=effort,
        max_output_tokens=2048,
        seed=42,
        timeout=60.0,
    )
    cfg = replace(settings, agent=replace(settings.agent, llm=llm))
    base = build_chat_model(cfg)
    assert base is not None
    client = configure_model_thinking(base, enable_thinking=enable_thinking)
    wire = await _capture_wire_json(client, [SystemMessage("sys"), HumanMessage("hi")])

    assert wire[expected["token_key"]] == 2048
    assert expected["absent_token_key"] not in wire
    assert wire["seed"] == 42

    if expected["has_sampling"]:
        assert wire["temperature"] == 0.8
        assert wire["top_p"] == 0.92
    else:
        assert "temperature" not in wire and "top_p" not in wire

    if expected["reasoning_effort"] is None:
        assert "reasoning_effort" not in wire
    else:
        assert wire["reasoning_effort"] == expected["reasoning_effort"]

    for extra_key in ("chat_template_kwargs", "thinking", "reasoning_split", "enable_thinking", "thinking_budget"):
        if extra_key in expected:
            assert wire[extra_key] == expected[extra_key]


async def test_openai_o_series_and_non_openai_system_role_protection() -> None:
    """OpenAI o3 走 developer 角色与低强度摘要，非 OpenAI 的 o1 模型名保持 system 角色。"""
    o3_cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=ModelSettings(
                provider="openai",
                base_url="https://api.openai.com/v1",
                api_key="sk-test",
                model="o3-mini",
                temperature=None,
                top_p=None,
                reasoning_effort="high",
                max_output_tokens=4096,
            ),
        ),
    )
    o3_base = build_chat_model(o3_cfg)
    assert o3_base is not None
    wire_on = await _capture_wire_json(
        configure_model_thinking(o3_base, enable_thinking=True),
        [SystemMessage("sys"), HumanMessage("hi")],
    )
    wire_off = await _capture_wire_json(
        configure_model_thinking(o3_base, enable_thinking=False),
        [SystemMessage("sys"), HumanMessage("hi")],
    )
    assert wire_on["max_completion_tokens"] == 4096 and "max_tokens" not in wire_on
    assert wire_on["reasoning_effort"] == "high"
    assert wire_off["reasoning_effort"] == "low"
    assert wire_on["messages"][0]["role"] == "developer"
    assert "temperature" not in wire_on and "top_p" not in wire_on

    local_o1_cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=ModelSettings(
                provider="llamacpp",
                base_url="http://127.0.0.1:8080/v1",
                api_key="sk-test",
                model="o1-local-test",
                temperature=0.5,
                max_output_tokens=1024,
            ),
        ),
    )
    local_o1 = build_chat_model(local_o1_cfg)
    assert local_o1 is not None
    local_wire = await _capture_wire_json(local_o1, [SystemMessage("sys"), HumanMessage("hi")])
    assert local_wire["messages"][0]["role"] == "system"
    assert local_wire["max_tokens"] == 1024 and "max_completion_tokens" not in local_wire


async def test_extra_body_deep_merge_and_vision_nim_minimax_wire() -> None:
    """extra_body 递归深度合并且不覆盖协议键；视觉模型复用统一协议精确关闭思考。"""
    llm = ModelSettings(
        provider="nvidia",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="sk-test",
        model="nvidia/nemotron-3-ultra-550b-a55b",
        temperature=1.0,
        top_p=0.95,
        reasoning_effort="high",
        max_output_tokens=8192,
        extra_body={"chat_template_kwargs": {"force_nonempty_content": True}},
    )
    cfg = replace(settings, agent=replace(settings.agent, llm=llm))
    client = configure_model_thinking(build_chat_model(cfg), enable_thinking=True)
    wire = await _capture_wire_json(
        client,
        [HumanMessage("hi")],
        bind_kwargs={"max_tokens": 512},
    )
    assert wire["max_tokens"] == 512 and "max_completion_tokens" not in wire
    assert wire["reasoning_effort"] == "high"
    assert wire["chat_template_kwargs"] == {
        "enable_thinking": True,
        "force_nonempty_content": True,
    }

    # 视觉模型指向 NVIDIA NIM 上的 MiniMax，关闭思考时应精确发送 thinking_mode=disabled 与 max_tokens。
    vision = VisionSettings(
        provider="nvidia",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="sk-test",
        model="minimaxai/minimax-m3.1-flash",
        enable_thinking=False,
        temperature=1.0,
        top_p=0.95,
        max_output_tokens=4096,
    )
    v_cfg = replace(settings, agent=replace(settings.agent, vision=vision))
    v_client = build_vision_model(v_cfg)
    assert v_client is not None
    v_wire = await _capture_wire_json(v_client, [HumanMessage("看图")])
    assert v_wire["max_tokens"] == 4096 and "max_completion_tokens" not in v_wire
    assert v_wire["chat_template_kwargs"] == {"thinking_mode": "disabled"}
    assert "reasoning_effort" not in v_wire
    assert v_wire["temperature"] == 1.0 and v_wire["top_p"] == 0.95


def test_strict_config_and_fail_fast_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    """全量 config.yaml 拒绝未知顶层/子段字段及必然冲突的模型参数组合。"""
    # 1. 顶层与 database/jwt/app/paths 拼写错误必须直接拒绝。
    for bad_raw, match in [
        ({"llm": {}}, "llm"),
        ({"database": {"pool_sz": 10}}, "pool_sz"),
        ({"app": {"unknown_flag": True}}, "unknown_flag"),
        ({"jwt": {"ttl": 7}}, "ttl"),
        ({"paths": {"work_dir": "x"}}, "work_dir"),
        ({"agent": {"vision": {"max_tokens": 4096}}}, "max_tokens"),
        ({"agent": {"vision": {"max_retries": 2}}}, "max_retries"),
    ]:
        monkeypatch.setattr(config_mod, "_RAW", bad_raw)
        with pytest.raises(ValueError, match=match):
            load_settings()

    # 2. 必然导致上游 400 或静默失效的参数组合必须启动即报错。
    with pytest.raises(ValueError, match="reasoning_effort"):
        load_settings({
            "agent": {
                "llm": {
                    "provider": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-test",
                    "model": "gpt-4o",
                    "reasoning_effort": "high",
                }
            }
        })

    with pytest.raises(ValueError, match="temperature"):
        load_settings({
            "agent": {
                "llm": {
                    "provider": "openai",
                    "base_url": "https://api.openai.com/v1",
                    "api_key": "sk-test",
                    "model": "o3-mini",
                    "temperature": 0.7,
                }
            }
        })

    with pytest.raises(ValueError, match="MiniMax"):
        load_settings({
            "agent": {
                "llm": {
                    "provider": "minimax",
                    "base_url": "https://api.minimax.io/v1",
                    "api_key": "sk-test",
                    "model": "MiniMax-M4",
                    "temperature": 0.0,
                }
            }
        })

    with pytest.raises(ValueError, match="enable_thinking"):
        load_settings({
            "agent": {
                "vision": {
                    "provider": "nvidia",
                    "base_url": "https://integrate.api.nvidia.com/v1",
                    "api_key": "sk-test",
                    "model": "minimaxai/minimax-m3.1-flash",
                    "enable_thinking": False,
                    "reasoning_effort": "high",
                }
            }
        })


def test_protocol_diagnostics_and_warnings() -> None:
    """启动诊断摘要不含密钥，且对模式条件剥离与枚举归一化给出清晰提示。"""
    gpt5 = ModelSettings(
        provider="openai",
        base_url="https://api.openai.com/v1",
        api_key="sk-secret-must-not-leak",
        model="gpt-5.2",
        temperature=0.7,
        top_p=0.9,
        reasoning_effort="max",
        max_output_tokens=4096,
    )
    summary_on = describe_endpoint_protocol(gpt5, enable_thinking=True)
    summary_off = describe_endpoint_protocol(gpt5, enable_thinking=False)
    assert "sk-secret" not in summary_on
    assert "max_completion_tokens=4096" in summary_on
    assert "reasoning_effort=high" in summary_on and "temp=" not in summary_on
    assert "reasoning_effort=none" in summary_off and "temp=0.7" in summary_off

    warns = protocol_warnings(gpt5)
    assert len(warns) == 2
    assert any("temperature / top_p" in w for w in warns)
    assert any("映射为 'high'" in w for w in warns)

    # 验证 NVIDIA NIM DeepSeek 同样复用声明式映射表产生归一化告警（避免分支漂移）。
    nim_ds = ModelSettings(
        provider="nvidia",
        base_url="https://integrate.api.nvidia.com/v1",
        api_key="sk-test",
        model="deepseek-ai/deepseek-v3.2",
        reasoning_effort="medium",
        max_output_tokens=4096,
    )
    nim_warns = protocol_warnings(nim_ds)
    assert len(nim_warns) == 1
    assert "映射为 'high'" in nim_warns[0]
