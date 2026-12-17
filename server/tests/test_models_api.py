"""模型目录与当前模型切换的 HTTP 契约及运行时切换测试。"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from langchain_core.messages import HumanMessage

from app.agent.roles import tutor as tutor_module
from app.agent.runtime.model import build_chat_model, configure_model_spec, configure_model_thinking
from app.agent.runtime.model_gate import (
    ModelGateError,
    ModelOption,
    ModelRuntime,
    ModelSpec,
    get_default_model_runtime,
)
from app.core.config import settings
from app.services.runs import ConversationBusyError, RunService
from tests.conftest import make_test_client
from tests.test_chat_api_sse import login


class CatalogClient:
    """提供两张可控模型规格与目录的 ModelGate 客户端替身。"""

    def __init__(self) -> None:
        """构造 alpha（NVIDIA）与 beta（ModelScope）两个模型。"""
        self.specs = {
            "nvidia/model-alpha": ModelSpec(
                model="nvidia/model-alpha", context_window=131072, max_output_tokens=8192,
                tokenizer="heuristic", supports_vision=True, supports_tools=True,
                input_budget=115000, thinking_supported=True,
            ),
            "modelscope/model-beta": ModelSpec(
                model="modelscope/model-beta", context_window=65536, max_output_tokens=4096,
                tokenizer="heuristic", supports_vision=False, supports_tools=True,
                input_budget=58000, thinking_supported=False,
            ),
        }
        self.fail = False

    async def list_models(self) -> tuple[ModelOption, ...]:
        """返回与规格一致的模型目录。"""
        if self.fail:
            raise ModelGateError("ModelGate 不可用：catalog down")
        return tuple(self._option(spec) for spec in self.specs.values())

    @staticmethod
    def _option(spec: ModelSpec) -> ModelOption:
        """把测试规格映射为目录条目。"""
        return ModelOption(
            model=spec.model,
            provider=spec.model.split("/", 1)[0],
            context_window=spec.context_window,
            max_output_tokens=spec.max_output_tokens,
            input_budget=spec.input_budget,
            supports_vision=spec.supports_vision,
            supports_tools=spec.supports_tools,
            supports_thinking=spec.thinking_supported,
        )

    async def spec(self, model: str) -> ModelSpec:
        """按模型 ID 返回规格，未知模型显式失败。"""
        if self.fail or model not in self.specs:
            raise ModelGateError("ModelGate 模型规格不可用")
        return self.specs[model]


class CatalogAgent:
    """只实现模型目录与切换所需能力的 Agent 替身。"""

    enabled = False
    cfg = settings

    def __init__(self) -> None:
        """以 alpha 作为初始模型。"""
        self.client = CatalogClient()
        self.runtime = ModelRuntime(self.client.specs["nvidia/model-alpha"], self.client)
        self.switches: list[str] = []

    async def ensure_runtime(self) -> ModelRuntime:
        """返回当前模型运行时。"""
        return self.runtime

    async def select_model(self, model: str) -> ModelRuntime:
        """切换到目录中的模型并记录选择。"""
        self.switches.append(model)
        self.runtime = ModelRuntime(await self.client.spec(model), self.client)
        return self.runtime


async def test_models_api_lists_and_switches_available_models(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """登录用户读取 Gateway 模型目录；选择有效模型会改变当前模型，非法输入不改变状态。"""
    agent = CatalogAgent()
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        response = await client.get("/api/v1/models", headers=headers)
        assert response.status_code == 200
        data = response.json()["data"]
        assert data["current"] == "nvidia/model-alpha"
        assert [item["model"] for item in data["models"]] == [
            "nvidia/model-alpha", "modelscope/model-beta",
        ]
        assert data["models"][0]["provider"] == "nvidia"
        assert data["models"][1]["provider"] == "modelscope"
        assert data["models"][1]["supports_thinking"] is False
        assert not any(key in data["models"][0] for key in ("base_url", "api_key"))

        selected = await client.post(
            "/api/v1/models/select",
            headers=headers,
            json={"model": "modelscope/model-beta"},
        )
        assert selected.status_code == 200 and selected.json()["data"]["current"] == "modelscope/model-beta"
        assert agent.runtime.spec.model == "modelscope/model-beta"
        assert agent.switches == ["modelscope/model-beta"]
        assert (await client.get("/api/v1/models", headers=headers)).json()["data"]["current"] == "modelscope/model-beta"

        invalid = await client.post(
            "/api/v1/models/select", headers=headers, json={"model": "missing/model"},
        )
        assert invalid.status_code == 400 and "不在 ModelGate 可用模型目录中" in invalid.json()["message"]
        assert agent.runtime.spec.model == "modelscope/model-beta"

        extra = await client.post(
            "/api/v1/models/select", headers=headers, json={"model": "nvidia/model-alpha", "extra": 1},
        )
        assert extra.status_code == 400
        assert agent.runtime.spec.model == "modelscope/model-beta"

        unauthenticated = await client.get("/api/v1/models")
        assert unauthenticated.status_code == 401


async def test_model_catalog_failure_is_explicit_503(
    test_engine: Any, temp_roots: tuple[Path, Path],
) -> None:
    """ModelGate 目录不可用时返回 503，不伪造本地模型列表。"""
    agent = CatalogAgent()
    agent.client.fail = True
    async with make_test_client(
        agent=agent, workspace_root=temp_roots[0], memory_root=temp_roots[1],
    ) as client:
        headers = await login(client)
        response = await client.get("/api/v1/models", headers=headers)
        assert response.status_code == 503 and "模型目录不可用" in response.json()["message"]


async def test_switch_model_is_rejected_while_a_run_is_active() -> None:
    """进程级当前模型在活动运行期间不能切换，避免同轮调用中途换模型。"""
    agent = CatalogAgent()
    runs = RunService(agent=agent)
    blocker = asyncio.create_task(asyncio.sleep(60))
    runs._tasks["active"] = blocker
    try:
        with pytest.raises(ConversationBusyError, match="运行中的对话"):
            await runs.select_model("modelscope/model-beta")
        assert agent.switches == []
    finally:
        blocker.cancel()
        await asyncio.gather(blocker, return_exceptions=True)


async def test_tutor_select_model_updates_runtime_model_and_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """TutorAgent.select_model 用同一网关客户端切换规格/客户端并注册新默认运行时。"""
    sentinel = object()
    monkeypatch.setattr(tutor_module, "build_chat_model", lambda _cfg: sentinel)
    monkeypatch.setattr(tutor_module, "build_chat_model_for", lambda _cfg, _model: sentinel)
    agent = tutor_module.TutorAgent(cfg=settings)
    client = CatalogClient()
    initial = ModelRuntime(client.specs["nvidia/model-alpha"], client)
    agent._runtime = initial

    selected = await agent.select_model("modelscope/model-beta")
    assert selected.spec.model == "modelscope/model-beta"
    assert selected.client is client
    assert agent._runtime is selected and agent.model is sentinel
    assert get_default_model_runtime() is selected

    # 未知模型失败时不能改变当前模型或默认运行时。
    with pytest.raises(ModelGateError):
        await agent.select_model("missing/model")
    assert agent._runtime is selected


async def test_non_thinking_model_never_receives_reasoning_effort() -> None:
    """切换后的模型不支持 thinking 时，关闭 thinking 也不能发送 reasoning_effort。"""
    cfg = replace(
        settings,
        agent=replace(
            settings.agent,
            llm=replace(
                settings.agent.llm,
                model="nvidia/model-alpha",
                base_url="http://modelgate.test/v1",
                api_key="mg_test",
            ),
        ),
    )
    base = build_chat_model(cfg)
    assert base is not None
    no_thinking = ModelSpec(
        model="nvidia/model-alpha", context_window=131072, max_output_tokens=8192,
        tokenizer="heuristic", supports_vision=True, supports_tools=True,
        input_budget=115000, thinking_supported=False,
    )
    model = configure_model_spec(
        configure_model_thinking(base, enable_thinking=False), no_thinking,
    )
    payload = model._get_request_payload([HumanMessage(content="hi")])  # noqa: SLF001 - 验证协议编译结果
    assert "reasoning_effort" not in payload

    thinking = ModelSpec(
        model="nvidia/model-alpha", context_window=131072, max_output_tokens=8192,
        tokenizer="heuristic", supports_vision=True, supports_tools=True,
        input_budget=115000, thinking_supported=True,
    )
    supported = configure_model_spec(
        configure_model_thinking(base, enable_thinking=False), thinking,
    )
    assert supported._get_request_payload([HumanMessage(content="hi")])["reasoning_effort"] == "none"  # noqa: SLF001
