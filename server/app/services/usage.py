"""ModelGate Usage 查询辅助：Mentorly 只获取与转发，不持久化、不本地累计。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from loguru import logger

from app.agent.runtime.model_gate import ModelGateError, get_default_model_runtime
from app.core.logger import error_reason


async def fetch_run_usage(run_id: str) -> dict[str, Any] | None:
    """按 run_id 查询 ModelGate RunUsage；失败告警并返回 None，由调用方降级。"""
    try:
        return await get_default_model_runtime().client.run_usage(run_id)
    except ModelGateError as exc:
        logger.warning("读取运行用量失败 run_id={}；原因：{}", run_id, error_reason(exc))
        return None


async def fetch_runs_usage(run_ids: Sequence[str]) -> dict[str, dict[str, Any]]:
    """批量查询 ModelGate RunUsage（客户端自动分批）；失败告警并返回空映射。"""
    unique = list(dict.fromkeys(run_id for run_id in run_ids if run_id))
    if not unique:
        return {}
    try:
        return await get_default_model_runtime().client.usage_for_runs(unique)
    except ModelGateError as exc:
        logger.warning("批量读取运行用量失败 runs={}；原因：{}", len(unique), error_reason(exc))
        return {}
