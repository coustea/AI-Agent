"""模型目录与当前模型选择：按 ModelGate 普通接口信封读取 data 并原样提供给调用方。

目录结构、默认模型、模型能力和用户选择都由 ModelGate 拥有；本模块只携带用户 API Key
转发目录与选择请求，运行模型解析与 LLM 创建由 TutorAgent 完成。
"""

from __future__ import annotations

from typing import Any

import httpx
from loguru import logger

from app.agent.llm import ModelGateError, gateway_http_client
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
        response = await gateway_http_client().request(
            method,
            _gateway_url(path),
            headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"},
            json=payload,
            timeout=timeout,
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
