"""模型目录与每用户模型选择服务：读取 models.json 目录并持久化用户选择。"""

from __future__ import annotations

from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.llm import ModelError, resolve_user_model
from app.config import models
from app.config.config import settings
from app.core.database import readonly_session
from app.models import User


async def get_selected_model(user_id: str) -> str | None:
    """读取用户在 users 表中保存的模型 ID；尚未选择时返回 None。"""
    async with readonly_session() as session:
        value = (await session.exec(
            select(User.selected_model).where(User.id == user_id)
        )).first()
    return value or None


async def list_models(user_id: str) -> dict[str, Any]:
    """返回 models.json 模型目录并用当前用户选择覆盖 current 字段。"""
    selected = await get_selected_model(user_id)
    current = resolve_user_model(selected, settings.agent.model)
    return {
        "object": "list",
        "data": [spec.to_dict() for spec in models.REGISTRY.models],
        "current": current.id,
    }


async def select_model(session: AsyncSession, user_id: str, model: str) -> dict[str, str]:
    """校验目标模型存在于目录后保存用户的模型选择。"""
    target = model.strip()
    if models.REGISTRY.get(target) is None:
        raise ModelError(f"模型目录中不存在模型：{target}")
    user = (await session.exec(select(User).where(User.id == user_id))).first()
    if user is None:
        raise ModelError("用户不存在")
    user.selected_model = target
    session.add(user)
    await session.commit()
    return {"current": target}
