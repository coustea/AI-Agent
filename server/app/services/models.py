"""模型目录、选择与运行模型解析：按 ModelGate 普通接口信封读取 data 并原样提供给调用方。

目录结构、默认模型、模型能力和用户选择都由 ModelGate 拥有；本模块携带用户自己的
API Key 发起请求，解开统一响应信封，并把一次目录响应的 data/current 构建为本次运行
不可变的能力快照，不保存第二份选择，也不提供本地默认模型。
"""

from __future__ import annotations

from typing import Any

import httpx
from loguru import logger

from app.agent.model.runtime import ModelCapabilities, ModelGateError, ModelRuntime
from app.core.config import settings
from app.core.logger import error_reason, redact_log
from app.services import account as account_service


def _gateway_url(path: str) -> str:
    """拼接 ModelGate API 基地址与资源路径。"""
    return f"{settings.model_gate.base_url.rstrip('/')}/{path.lstrip('/')}"


async def _request(api_key: str, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
    """携带用户 API Key 请求网关模型资源；连接、状态和 JSON 错误统一转为 ModelGateError。"""
    timeout = min(10.0, settings.model_gate.timeout_seconds)
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.request(
                method,
                _gateway_url(path),
                headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
                json=payload,
            )
    except httpx.HTTPError as exc:
        logger.warning(
            "ModelGate 连接失败 method={} path={}；原因：{}",
            method, path, error_reason(exc),
        )
        raise ModelGateError("模型服务连接失败，请稍后重试") from exc
    if response.status_code != 200:
        detail = response.text.strip().replace("\n", " ")[:200]
        logger.warning(
            "ModelGate 请求返回非 200 method={} path={} status_code={} detail={}",
            method, path, response.status_code, redact_log(detail),
        )
        raise ModelGateError("模型服务暂时不可用，请稍后重试")
    try:
        body = response.json()
    except ValueError as exc:
        logger.warning(
            "ModelGate 响应 JSON 解析失败 method={} path={}；原因：{}",
            method, path, error_reason(exc),
        )
        raise ModelGateError("模型服务返回异常，请稍后重试") from exc
    if not isinstance(body, dict) or body.get("code") != 0:
        logger.warning(
            "ModelGate 响应信封异常 method={} path={} code={}",
            method, path, body.get("code") if isinstance(body, dict) else type(body).__name__,
        )
        raise ModelGateError("模型服务返回异常，请稍后重试")
    data = body.get("data")
    if not isinstance(data, dict):
        logger.warning(
            "ModelGate 响应 data 字段异常 method={} path={} type={}",
            method, path, type(data).__name__,
        )
        raise ModelGateError("模型服务返回异常，请稍后重试")
    return data


async def list_models(user_id: str) -> dict[str, Any]:
    """返回 ModelGate 信封中的模型目录与当前模型，不做字段重命名。"""
    api_key = await account_service.resolve_user_api_key(user_id)
    return await _request(api_key, "GET", "models")


async def select_model(user_id: str, model: str) -> dict[str, Any]:
    """把用户选择交给 ModelGate 校验并保存，返回信封中的当前模型结果。"""
    api_key = await account_service.resolve_user_api_key(user_id)
    return await _request(api_key, "POST", "models/select", {"model": model})


def _parse_capability(entry: Any) -> tuple[str, ModelCapabilities]:
    """解析外部模型目录项，拒绝缺少能力字段的网关协议响应。"""
    if not isinstance(entry, dict):
        raise ModelGateError("ModelGate 模型目录项结构不合法")
    model = entry.get("id")
    inputs = entry.get("inputs")
    supports_tools = entry.get("supports_tools")
    context_window = entry.get("context_window")
    max_output_tokens = entry.get("max_output_tokens")
    input_budget = entry.get("input_budget")
    if (
        not isinstance(model, str)
        or not model.strip()
        or not isinstance(inputs, list)
        or not all(isinstance(item, str) for item in inputs)
        or not isinstance(supports_tools, bool)
        or not isinstance(context_window, int)
        or isinstance(context_window, bool)
        or not isinstance(max_output_tokens, int)
        or isinstance(max_output_tokens, bool)
        or not isinstance(input_budget, int)
        or isinstance(input_budget, bool)
        or input_budget <= 0
    ):
        raise ModelGateError("ModelGate 模型目录项结构不合法")
    return (
        model.strip(),
        ModelCapabilities(
            inputs=frozenset(inputs),
            supports_tools=supports_tools,
            context_window=context_window,
            max_output_tokens=max_output_tokens,
            input_budget=input_budget,
        ),
    )


async def runtime_for_api_key(api_key: str) -> ModelRuntime:
    """用显式用户 API Key 读取一次模型目录快照，固定当前模型与全部模型能力。"""
    catalog = await _request(api_key, "GET", "models")
    current = catalog.get("current")
    entries = catalog.get("data")
    if not isinstance(current, str) or not current.strip() or not isinstance(entries, list):
        raise ModelGateError("ModelGate 返回结构不合法")
    capabilities = dict(_parse_capability(entry) for entry in entries)
    selected = current.strip()
    if selected not in capabilities:
        raise ModelGateError(f"ModelGate 模型目录中不存在当前模型：{selected}")
    return ModelRuntime(model=selected, api_key=api_key, catalog=capabilities)


async def runtime_for_user(user_id: str) -> ModelRuntime:
    """取得用户 API Key 与一次模型目录快照，组装一轮运行不可变的模型运行时。"""
    api_key = await account_service.resolve_user_api_key(user_id)
    return await runtime_for_api_key(api_key)
