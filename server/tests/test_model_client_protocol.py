"""标准 OpenAI 客户端契约：按模型规格直传参数、纯字符串归一化与当轮思考字段透传。"""

from __future__ import annotations

from dataclasses import replace

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_openai import ChatOpenAI

from app.agent.llm import ModelError, create_chat_model
from tests.token_support import DEFAULT_REASONING, make_model_spec


def test_create_chat_model_uses_model_spec_connection_and_reasoning_mapping() -> None:
    """按模型规格构造 ChatOpenAI：上游模型名、厂商连接与思考档位参数映射生效。"""
    full_spec = make_model_spec(model="full-model", provider="p1")
    for mode, effort in (("off", "none"), ("low", "low"), ("high", "high"), ("max", "xhigh")):
        model = create_chat_model(full_spec, streaming=True, reasoning=mode)
        assert isinstance(model, ChatOpenAI)
        assert model.reasoning_effort == effort
        assert model.model_name == "full-model"
        assert model.openai_api_base == full_spec.base_url
        assert model.openai_api_key.get_secret_value() == "test-only"
        assert model.streaming is True

    partial_spec = make_model_spec(
        model="partial-model",
        reasoning={"off": {"reasoning_effort": "none"}, "high": {"reasoning_effort": "high"}},
    )
    assert create_chat_model(partial_spec, streaming=False, reasoning="high").reasoning_effort == "high"
    with pytest.raises(ModelError, match="不支持思考模式"):
        create_chat_model(partial_spec, streaming=False, reasoning="low")

    plain_spec = make_model_spec(model="plain-model", reasoning={})
    assert create_chat_model(plain_spec, streaming=False, reasoning="off").reasoning_effort is None
    assert create_chat_model(plain_spec, streaming=False, reasoning="high").reasoning_effort is None


def test_create_chat_model_rejects_unknown_reasoning_mode_and_applies_limit_field() -> None:
    """未知思考档位直接拒绝；输出上限按 output_limit_field 写入请求体。"""
    spec = make_model_spec()
    with pytest.raises(ModelError, match="不支持思考模式"):
        create_chat_model(spec, streaming=False, reasoning="unknown")  # type: ignore[arg-type]

    limited = replace(
        make_model_spec(context_window=64000, max_output_tokens=8192),
        output_limit_field="max_tokens",
    )
    payload = create_chat_model(limited, streaming=False, reasoning="off")._get_request_payload(
        [HumanMessage(content="hello")]
    )
    assert payload["extra_body"] == {"max_tokens": 8192}

    modern = replace(make_model_spec(), output_limit_field="max_completion_tokens")
    modern_payload = create_chat_model(modern, streaming=False, reasoning="off")._get_request_payload(
        [HumanMessage(content="hello")]
    )
    assert modern_payload["max_completion_tokens"] == 32768


def test_create_chat_model_headers_and_stream_usage() -> None:
    """启用 stream_usage，按需注入 X-Run-ID，不使用思考时省略 reasoning_effort。"""
    spec = make_model_spec(model="demo-model", reasoning=DEFAULT_REASONING)
    with_run = create_chat_model(spec, streaming=True, reasoning="high", run_id="run-123")
    assert with_run.stream_usage is True
    assert with_run._should_stream_usage() is True
    assert with_run.default_headers == {"X-Run-ID": "run-123"}
    payload = with_run._get_request_payload([HumanMessage(content="hello")])
    assert payload["model"] == "demo-model"
    assert payload["reasoning_effort"] == "high"

    without_run = create_chat_model(spec, streaming=False, reasoning="off")
    assert not without_run.default_headers
    off_payload = without_run._get_request_payload([HumanMessage(content="hello")])
    assert off_payload["reasoning_effort"] == "none"
    plain_spec = make_model_spec(model="plain-model", reasoning={})
    assert "reasoning_effort" not in create_chat_model(
        plain_spec, streaming=False, reasoning="off"
    )._get_request_payload([HumanMessage(content="hello")])

    silent = replace(make_model_spec(model="silent-model", reasoning={}), stream_usage=False)
    assert create_chat_model(silent, streaming=True, reasoning="off").stream_usage is False


def test_reasoning_chat_openai_preserves_reasoning_and_strips_prior_turns() -> None:
    """响应中的 reasoning_content 被保留；仅当前活动轮回传，已完成历史轮自动剥离且纯文本归一化为 str。"""
    model = create_chat_model(make_model_spec(model="demo-model"), streaming=False, reasoning="high")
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
    model = create_chat_model(make_model_spec(model="demo-model"), streaming=True, reasoning="high")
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
