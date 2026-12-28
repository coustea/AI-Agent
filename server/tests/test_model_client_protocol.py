"""标准 OpenAI 客户端契约：ChatOpenAI 参数直传、纯字符串归一化与当轮思考字段透传。"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI

from app.agent.llm import ModelError, ModelSpec, create_chat_model
from app.core.config import LLMSettings

_CFG = LLMSettings(base_url="http://127.0.0.1:9998/v1", api_key="sk-test")


def test_create_chat_model_maps_reasoning_modes_generically() -> None:
    """按目录 reasoning_modes 动态映射标准 reasoning_effort，无硬编码模型名。"""
    full_spec = ModelSpec(id="full-model", reasoning_modes=("none", "low", "high", "xhigh"))
    for mode, effort in (("off", "none"), ("low", "low"), ("high", "high"), ("max", "xhigh")):
        model = create_chat_model(full_spec.id, streaming=True, reasoning=mode, spec=full_spec, cfg=_CFG)
        assert isinstance(model, ChatOpenAI)
        assert model.reasoning_effort == effort
        assert model.openai_api_base == _CFG.base_url
        assert model.openai_api_key.get_secret_value() == "sk-test"
        assert model.streaming is True

    # 仅支持部分思考档位的任意模型自动就近对齐，不报 400。
    partial_spec = ModelSpec(id="partial-model", reasoning_modes=("none", "high"))
    assert create_chat_model(partial_spec.id, streaming=False, reasoning="low", spec=partial_spec, cfg=_CFG).reasoning_effort == "high"
    assert create_chat_model(partial_spec.id, streaming=False, reasoning="max", spec=partial_spec, cfg=_CFG).reasoning_effort == "high"
    assert create_chat_model(partial_spec.id, streaming=False, reasoning="off", spec=partial_spec, cfg=_CFG).reasoning_effort == "none"

    # 标准 OpenAI/第三方模型未声明 reasoning_modes 时，off 省略 reasoning_effort。
    plain_spec = ModelSpec(id="plain-model", reasoning_modes=None)
    assert create_chat_model(plain_spec.id, streaming=False, reasoning="off", spec=plain_spec, cfg=_CFG).reasoning_effort is None
    assert create_chat_model(plain_spec.id, streaming=False, reasoning="high", spec=plain_spec, cfg=_CFG).reasoning_effort == "high"


def test_create_chat_model_rejects_unknown_reasoning_mode() -> None:
    """未知用户思考档位在创建客户端前直接拒绝。"""
    with pytest.raises(ModelError):
        create_chat_model("demo-model", streaming=False, reasoning="unknown", cfg=_CFG)  # type: ignore[arg-type]


def test_create_chat_model_headers_and_stream_usage() -> None:
    """启用 stream_usage，按需注入 X-Run-ID，不携带私有字段。"""
    with_run = create_chat_model("demo-model", streaming=True, reasoning="high", run_id="run-123", cfg=_CFG)
    assert with_run.stream_usage is True
    assert with_run._should_stream_usage() is True
    assert with_run.default_headers == {"X-Run-ID": "run-123"}
    payload = with_run._get_request_payload([HumanMessage(content="hello")])
    assert payload["model"] == "demo-model"
    assert payload["reasoning_effort"] == "high"
    assert "extra_body" not in payload and "extra_headers" not in payload

    without_run = create_chat_model("demo-model", streaming=False, reasoning="off", cfg=_CFG)
    assert not without_run.default_headers
    assert "reasoning_effort" not in without_run._get_request_payload([HumanMessage(content="hello")])


def test_reasoning_chat_openai_preserves_reasoning_and_strips_prior_turns() -> None:
    """响应中的 reasoning_content 被保留；仅当前活动轮回传，已完成历史轮自动剥离且纯文本归一化为 str。"""
    model = create_chat_model("demo-model", streaming=False, reasoning="high", cfg=_CFG)
    response = {
        "id": "chatcmpl-test",
        "model": "demo-model",
        "choices": [{
            "index": 0,
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": "",
                "reasoning_content": "先分析工具参数",
                "tool_calls": [{
                    "id": "call-1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": "{}"},
                }],
            },
        }],
        "usage": {"prompt_tokens": 10, "completion_tokens": 3, "total_tokens": 13},
    }
    result = model._create_chat_result(response)
    message = result.generations[0].message
    assert message.additional_kwargs["reasoning_content"] == "先分析工具参数"
    assert message.tool_calls[0]["id"] == "call-1"

    payload = model._get_request_payload([
        SystemMessage(content=[{"type": "text", "text": "sys"}]),
        HumanMessage(content=[{"type": "text", "text": "第一轮", "id": "lc_old"}]),
        AIMessage(content="第一轮回答", additional_kwargs={"reasoning_content": "旧轮思考"}),
        HumanMessage(content="第二轮"),
        AIMessage(
            content="",
            additional_kwargs={"reasoning_content": "当前轮思考"},
            tool_calls=[{"id": "call-1", "name": "read_file", "args": {}}],
        ),
        ToolMessage(content=[{"type": "text", "text": "文件内容"}], tool_call_id="call-1"),
    ])
    msgs = payload["messages"]
    assert msgs[0]["content"] == "sys"
    assert msgs[1]["content"] == "第一轮"
    assert "reasoning_content" not in msgs[2]
    assert msgs[4]["reasoning_content"] == "当前轮思考"
    assert msgs[5]["content"] == "文件内容"


def test_reasoning_chat_openai_preserves_streaming_reasoning_delta() -> None:
    """流式 delta 中的思考字段写入 AIMessageChunk 扩展字段，不混入正文。"""
    model = create_chat_model("demo-model", streaming=True, reasoning="high", cfg=_CFG)
    generation = model._convert_chunk_to_generation_chunk(
        {
            "choices": [{
                "index": 0,
                "delta": {"role": "assistant", "content": "", "reasoning_content": "推理片段"},
                "finish_reason": None,
            }],
        },
        AIMessage,
        None,
    )
    assert generation is not None
    assert generation.message.content == ""
    assert generation.message.additional_kwargs["reasoning_content"] == "推理片段"
