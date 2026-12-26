"""ModelGate 客户端协议契约：ChatOpenAI 只发送标准 reasoning_effort 与 profile。"""

from __future__ import annotations

import pytest
from langchain_core.messages import HumanMessage
from langchain_openai import ChatOpenAI

from app.agent.llm import (
    ModelCapabilities,
    ModelGateError,
    ModelRuntime,
    create_model,
)


def _runtime() -> ModelRuntime:
    return ModelRuntime(
        model="demo-model",
        api_key="mg_test",
        catalog={
            "demo-model": ModelCapabilities(
                vision=True, context_window=1000, max_output_tokens=100, input_budget=850,
            )
        },
    )


@pytest.mark.parametrize(
    ("reasoning", "effort"),
    [("off", "none"), ("low", "low"), ("high", "high"), ("max", "xhigh")],
)
def test_create_model_maps_reasoning_to_standard_reasoning_effort(reasoning: str, effort: str) -> None:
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
    model = create_model(_runtime(), streaming=False, reasoning="high")
    payload = model._get_request_payload([HumanMessage(content="hello")])
    assert payload["model"] == "demo-model"
    assert payload["reasoning_effort"] == "high"
    assert "reasoning" not in payload
    assert "extra_body" not in payload
    assert "extra_headers" not in payload


def test_create_model_rejects_unknown_reasoning_mode() -> None:
    with pytest.raises(ModelGateError):
        create_model(_runtime(), streaming=False, reasoning="unknown")  # type: ignore[arg-type]
