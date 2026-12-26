"""模型目录服务解开网关统一响应信封后只传递 data，不重命名字段、不保存本地默认值或第二份选择。"""

from __future__ import annotations

from typing import Any

import pytest

from app.agent.llm import ModelGateError
from app.services import models as model_service


@pytest.mark.asyncio
async def test_gateway_request_unwraps_success_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    """模型接口从普通网关信封中只取出 data 并返回。"""
    data = {"object": "list", "data": [], "current": "Qwen/Qwen3.8-Flash-Next"}

    class _Response:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return {"code": 0, "message": "ok", "data": data}

    class _Client:
        async def request(self, *args: Any, **kwargs: Any) -> _Response:
            """模拟返回成功信封的共享客户端。"""
            return _Response()

    monkeypatch.setattr(model_service, "gateway_http_client", lambda: _Client())
    assert await model_service._request("mg_key", "GET", "models") == data


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"code": 500, "message": "failed", "data": None},
        {"code": 0, "message": "ok", "data": []},
        {"message": "ok", "data": {}},
    ],
)
async def test_gateway_request_rejects_invalid_envelope(
    monkeypatch: pytest.MonkeyPatch,
    body: dict[str, Any],
) -> None:
    """非成功 code 或 data 不是对象的响应不能作为模型资源继续传递。"""

    class _Response:
        status_code = 200
        text = ""

        def json(self) -> dict[str, Any]:
            return body

    class _Client:
        async def request(self, *args: Any, **kwargs: Any) -> _Response:
            """模拟返回异常信封的共享客户端。"""
            return _Response()

    monkeypatch.setattr(model_service, "gateway_http_client", lambda: _Client())
    with pytest.raises(ModelGateError):
        await model_service._request("mg_key", "GET", "models")


@pytest.mark.asyncio
async def test_list_models_returns_gateway_document_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    catalog = {
        "object": "list",
        "data": [{"id": "Qwen/Qwen4-35B-A3B", "owned_by": "modelscope"}],
        "current": "Qwen/Qwen4-35B-A3B",
    }
    calls: list[tuple[Any, ...]] = []

    async def resolve_key(user_id: str) -> str:
        assert user_id == "u1"
        return "mg_key"

    async def fake_request(api_key: str, method: str, path: str, payload: Any = None) -> Any:
        calls.append((api_key, method, path, payload))
        return catalog

    monkeypatch.setattr(model_service.account_service, "resolve_user_api_key", resolve_key)
    monkeypatch.setattr(model_service, "_request", fake_request)
    result = await model_service.list_models("u1")
    assert result is catalog
    assert calls == [("mg_key", "GET", "models", None)]


@pytest.mark.asyncio
async def test_select_model_delegates_validation_and_storage_to_gateway(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[Any, ...]] = []

    async def resolve_key(user_id: str) -> str:
        return "mg_key"

    async def fake_request(api_key: str, method: str, path: str, payload: Any = None) -> Any:
        calls.append((api_key, method, path, payload))
        return {"current": "deepseek-v4.1-flash"}

    monkeypatch.setattr(model_service.account_service, "resolve_user_api_key", resolve_key)
    monkeypatch.setattr(model_service, "_request", fake_request)
    result = await model_service.select_model("u1", "deepseek-v4.1-flash")
    assert result == {"current": "deepseek-v4.1-flash"}
    assert calls == [("mg_key", "POST", "models/select", {"model": "deepseek-v4.1-flash"})]


@pytest.mark.asyncio
async def test_runtime_pins_gateway_current_model(monkeypatch: pytest.MonkeyPatch) -> None:
    """解析网关当前模型与目录能力快照，保留每个模型的 vision 标志。"""
    from app.agent import llm as llm_module

    body = {
        "data": [
            {
                "id": "Qwen/Qwen3.8-Flash-Next",
                "vision": True,
                "context_window": 131072,
                "max_output_tokens": 16384,
                "input_budget": 108134,
            },
            {
                "id": "text-only",
                "vision": False,
                "context_window": 1000,
                "max_output_tokens": 100,
                "input_budget": 850,
            },
        ],
        "current": "Qwen/Qwen3.8-Flash-Next",
    }

    class _GatewayClient:
        """返回固定目录响应的网关客户端替身。"""

        async def get(self, *args: Any, **kwargs: Any) -> Any:
            """返回 ModelGate 信封响应。"""
            return type("R", (), {"status_code": 200, "text": "", "json": lambda self: {"code": 0, "data": body}})()

    monkeypatch.setattr(llm_module, "gateway_http_client", lambda: _GatewayClient())
    runtime = await llm_module.load_model_runtime("mg_key")
    assert runtime.model == "Qwen/Qwen3.8-Flash-Next"
    assert runtime.api_key == "mg_key"
    assert runtime.capabilities.vision is True
    assert runtime.capabilities.context_window == 131072
    assert runtime.capabilities.max_output_tokens == 16384
    assert runtime.capabilities.input_budget == 108134
    assert runtime.capabilities_for("text-only").vision is False
    assert not hasattr(runtime, "session_id")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "catalog",
    [
        {"data": [], "current": "missing"},
        {"data": [{"id": "text-only"}], "current": "text-only"},
        {"data": [{"id": "text-only", "vision": True, "context_window": 1000, "max_output_tokens": 100, "input_budget": 850}], "current": 1},
        {"data": [{"id": "text-only", "vision": True, "context_window": 1000, "max_output_tokens": 100}], "current": "text-only"},
        {"data": [{"id": "text-only", "context_window": 1000, "max_output_tokens": 100, "input_budget": 850}], "current": "text-only"},
        {"data": [{"id": "text-only", "vision": "yes", "context_window": 1000, "max_output_tokens": 100, "input_budget": 850}], "current": "text-only"},
    ],
)
async def test_runtime_rejects_invalid_catalog(
    monkeypatch: pytest.MonkeyPatch,
    catalog: dict[str, Any],
) -> None:
    """当前模型缺失或目录能力字段不完整时按外部协议错误失败。"""
    from app.agent import llm as llm_module

    class _GatewayClient:
        """返回非法目录响应的网关客户端替身。"""

        async def get(self, *args: Any, **kwargs: Any) -> Any:
            """返回指定非法目录载荷。"""
            return type("R", (), {"status_code": 200, "text": "", "json": lambda self: {"code": 0, "data": catalog}})()

    monkeypatch.setattr(llm_module, "gateway_http_client", lambda: _GatewayClient())
    with pytest.raises(ModelGateError):
        await llm_module.load_model_runtime("mg_key")


def test_resolve_review_model_prefers_override_then_current_then_first_vision() -> None:
    """review 模型解析不读取本地开关，按目录快照选择可用的视觉模型。"""
    from app.agent.llm import ModelCapabilities, ModelRuntime

    def caps(vision: bool) -> ModelCapabilities:
        return ModelCapabilities(vision=vision, context_window=1000, max_output_tokens=100, input_budget=850)

    catalog = {
        "a-text": caps(False),
        "b-vision": caps(True),
        "c-vision": caps(True),
    }
    text_runtime = ModelRuntime(model="a-text", api_key="k", catalog=catalog)
    assert text_runtime.resolve_review_model("") == "b-vision"
    assert text_runtime.resolve_review_model("c-vision") == "c-vision"
    with pytest.raises(ModelGateError, match="未开启图像输入能力"):
        text_runtime.resolve_review_model("a-text")

    vision_runtime = ModelRuntime(model="b-vision", api_key="k", catalog=catalog)
    assert vision_runtime.resolve_review_model("") == "b-vision"
    with pytest.raises(ModelGateError, match="没有开启图像输入能力的模型"):
        ModelRuntime(model="a-text", api_key="k", catalog={"a-text": caps(False)}).resolve_review_model("")
