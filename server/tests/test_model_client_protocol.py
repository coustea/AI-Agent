"""标准 OpenAI 客户端协议契约：ChatOpenAI 只发送标准 reasoning_effort、profile 与多源连接覆盖。"""

from __future__ import annotations

import pytest
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.agent.llm import (
    ModelCapabilities,
    ModelError,
    ModelRuntime,
    create_model,
)


def _runtime() -> ModelRuntime:
    """构造测试用多模型运行时，包含默认连接与单模型独立连接覆盖。"""
    return ModelRuntime(
        model="demo-model",
        api_key="sk-default",
        base_url="https://api.default.test/v1",
        catalog={
            "demo-model": ModelCapabilities(
                vision=True, context_window=1000, max_output_tokens=100, input_budget=850,
            ),
            "custom-provider-model": ModelCapabilities(
                vision=False,
                context_window=4096,
                max_output_tokens=512,
                input_budget=3380,
                base_url="https://api.deepseek.test/v1",
                api_key="sk-deepseek",
                provider="deepseek",
            ),
        },
    )


@pytest.mark.parametrize(
    ("reasoning", "effort"),
    [("off", None), ("low", "low"), ("high", "high"), ("max", "xhigh")],
)
def test_create_model_maps_reasoning_to_standard_reasoning_effort(reasoning: str, effort: str | None) -> None:
    """off 省略 reasoning_effort 以兼容全部 OpenAI 接口；其余档位映射为标准字段。"""
    model = create_model(_runtime(), streaming=True, reasoning=reasoning)
    assert isinstance(model, ChatOpenAI)
    assert model.reasoning_effort == effort
    assert model.streaming is True
    assert model.profile == {
        "image_inputs": True,
        "max_input_tokens": 1000,
        "max_output_tokens": 100,
        "image_tool_message": True,
        "audio_inputs": False,
        "video_inputs": False,
        "pdf_inputs": False,
    }


def test_standard_request_payload_uses_reasoning_effort_without_custom_reasoning() -> None:
    """开启思考档位时只发送标准 reasoning_effort，不附带私有扩展字段。"""
    model = create_model(_runtime(), streaming=False, reasoning="high")
    payload = model._get_request_payload([HumanMessage(content="hello")])
    assert payload["model"] == "demo-model"
    assert payload["reasoning_effort"] == "high"
    assert "reasoning" not in payload
    assert "extra_body" not in payload
    assert "extra_headers" not in payload


def test_create_model_uses_per_model_base_url_and_api_key() -> None:
    """单模型声明了独立的 base_url/api_key 时，create_model 优先使用该模型自己的连接。"""
    model = create_model(_runtime(), streaming=False, reasoning="off", model="custom-provider-model")
    assert model.openai_api_base == "https://api.deepseek.test/v1"
    assert model.openai_api_key.get_secret_value() == "sk-deepseek"


def test_create_model_rejects_unknown_reasoning_mode() -> None:
    """未知 reasoning 档位抛出 ModelError。"""
    with pytest.raises(ModelError):
        create_model(_runtime(), streaming=False, reasoning="unknown")  # type: ignore[arg-type]


def test_create_model_uses_standard_stream_usage_and_run_header() -> None:
    """流式模型启用标准 stream_usage，off 时不发送 reasoning_effort，并按需携带 X-Run-ID。"""
    model = create_model(_runtime(), streaming=True, reasoning="off", run_id="run-123")
    assert model.streaming is True
    assert model.stream_usage is True
    assert model._should_stream_usage() is True
    assert model.default_headers == {"X-Run-ID": "run-123"}
    payload = model._get_request_payload([HumanMessage(content="hello")])
    assert payload["model"] == "demo-model"
    assert payload["stream"] is True
    assert "reasoning_effort" not in payload
    assert "extra_body" not in payload and "extra_headers" not in payload


def test_create_model_without_run_id_omits_run_header() -> None:
    """未提供 run_id 时不附加自定义默认请求头。"""
    model = create_model(_runtime(), streaming=False, reasoning="low")
    assert not model.default_headers
    assert model.stream_usage is True
    assert model.streaming is False
