"""模型目录与每用户模型选择服务：通过标准 `/v1/models` 发现模型并保存用户选择。"""

from __future__ import annotations

from typing import Any

from app.agent.llm import ModelError, fetch_model_catalog
from app.core.config import settings

_USER_SELECTED_MODELS: dict[str, str] = {}


def get_selected_model(user_id: str) -> str | None:
    """读取用户当前在进程内选定的模型 ID，未选过返回 None。"""
    return _USER_SELECTED_MODELS.get(user_id)


def clear_selected_models() -> None:
    """清空进程内用户模型选择缓存（主要用于测试隔离）。"""
    _USER_SELECTED_MODELS.clear()


async def list_models(user_id: str) -> dict[str, Any]:
    """返回标准模型目录并用当前用户选择覆盖 current 字段。"""
    catalog = await fetch_model_catalog(settings.llm)
    current = catalog.resolve(
        _USER_SELECTED_MODELS.get(user_id),
        fallback_model=settings.llm.model,
    )
    return {
        "object": "list",
        "data": [item.to_dict() for item in catalog.models],
        "current": current.id,
    }


async def select_model(user_id: str, model: str) -> dict[str, str]:
    """校验目标模型存在于目录后保存当前用户选择。"""
    catalog = await fetch_model_catalog(settings.llm)
    target = model.strip()
    if catalog.get(target) is None:
        raise ModelError(f"模型目录中不存在模型：{target}")
    _USER_SELECTED_MODELS[user_id] = target
    return {"current": target}
