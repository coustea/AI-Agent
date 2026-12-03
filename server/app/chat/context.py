"""准备本轮用户输入；跨轮历史只从已持久化的有效快照加载。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from langchain_core.messages import BaseMessage
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat.attachments.pipeline import prepare_attachments
from app.chat.prompt import build_user_message
from app.chat.workspace import ChatPrincipal
from app.config import AppSettings
from app.models import Attachment


@dataclass(frozen=True)
class PreparedTurn:
    """上下文准备与图执行之间的稳定边界。"""

    principal: ChatPrincipal
    messages: list[BaseMessage]
    enable_thinking: bool = False


async def prepare_turn(
    session: AsyncSession,
    *,
    principal: ChatPrincipal,
    history: list[BaseMessage],
    question: str,
    attachments: list[Attachment],
    cfg: AppSettings,
    enable_thinking: bool = False,
) -> PreparedTurn:
    """处理本轮附件后，将用户问题追加到唯一的有效历史。

    Args:
        session: 只用于附件处理完成后的短事务写入。
        principal: 已验证的本轮身份及目录。
        history: 已严格恢复的有效上下文。
        question: 本轮用户原始问题。
        attachments: 已验证归属的当前附件。
        cfg: 本轮生效的应用配置（提供模型连接、多模态声明与附件预算）。
        enable_thinking: 本轮思考开关。

    Returns:
        已准备的模型输入，不重复注入历史附件或工作区文件列表。
    """
    prepared = await prepare_attachments(
        session,
        principal=principal,
        attachments=attachments,
        question=question,
        cfg=cfg,
    )
    current = build_user_message(
        today=datetime.now().strftime("%Y-%m-%d"),
        question=question,
        attachments=prepared,
    )
    return PreparedTurn(principal, [*history, current], enable_thinking)
