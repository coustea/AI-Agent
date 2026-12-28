"""配置驱动的模型目录与用户级模型选择服务（读取 server/config.yaml 的 llm 段）。"""

from __future__ import annotations

from typing import Any

from app.agent.llm import ModelError
from app.core.config import LLMSettings, settings

_USER_SELECTED_MODELS: dict[str, str] = {}


def get_selected_model(user_id: str) -> str | None:
    """读取用户当前在进程内选定的模型 ID，未选过返回 None。"""
    return _USER_SELECTED_MODELS.get(user_id)


def clear_selected_models() -> None:
    """清空进程内用户模型选择缓存（主要用于测试隔离）。"""
    _USER_SELECTED_MODELS.clear()


def _resolve_current(user_id: str, cfg: LLMSettings) -> str:
    """返回用户当前有效模型；若已选模型不在配置目录则回退为默认模型。"""
    if not cfg.models:
        raise ModelError("未在 server/config.yaml 的 llm 段配置任何可用模型")
    chosen = _USER_SELECTED_MODELS.get(user_id)
    if chosen and cfg.find_model(chosen) is not None:
        return chosen
    if cfg.find_model(cfg.default) is not None:
        return cfg.default
    return cfg.models[0].id


def list_models(user_id: str, cfg: LLMSettings | None = None) -> dict[str, Any]:
    """按 config.yaml 的 llm.models 返回标准模型目录与当前用户选中的模型。"""
    target_cfg = cfg or settings.llm
    current = _resolve_current(user_id, target_cfg)
    return {
        "object": "list",
        "data": [
            {
                "id": spec.id,
                "object": "model",
                "created": 0,
                "owned_by": spec.provider,
                "max_input_tokens": spec.context_window,
                "max_output_tokens": spec.max_output_tokens,
                "image_inputs": spec.vision,
                "image_tool_message": spec.vision,
                "input_budget": spec.effective_input_budget,
            }
            for spec in target_cfg.models
        ],
        "current": current,
    }


def select_model(user_id: str, model: str, cfg: LLMSettings | None = None) -> dict[str, str]:
    """校验目标模型在配置目录中且已配置连接，并更新当前用户的选中模型。"""
    target_cfg = cfg or settings.llm
    target = model.strip()
    spec = target_cfg.find_model(target)
    if spec is None:
        raise ModelError(f"模型目录中不存在模型：{target}")
    base_url, api_key = target_cfg.effective_connection(spec)
    if not base_url or not api_key:
        raise ModelError(f"模型 {target} 未配置有效的接口地址或 API Key")
    _USER_SELECTED_MODELS[user_id] = spec.id
    return {"current": spec.id}
