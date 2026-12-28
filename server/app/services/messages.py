"""消息领域服务：消息/轮次写入、历史快照读取与消息列表响应；LangChain 历史消息由 agent/execution/history.py 构建。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat_records import (
    ROLE_ASSISTANT,
    ROLE_TOOL,
    MessageHistory,
    referenced_attachment_ids,
    text_blocks,
)
from app.core.database import utcnow
from app.models import AgentRun, Attachment, ConversationTurn, Message
from app.repositories import attachments as attachment_repo
from app.repositories import conversation as conversation_repo
from app.repositories import messages as repo
from app.repositories import runs as run_repo
from app.schemas.chat import ContentBlockResp, MessageResp
from app.services.attachments import attachment_response, to_attachment_record


async def prepare_send_turn(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    content_blocks: Sequence[dict[str, Any]],
) -> tuple[ConversationTurn, dict[str, Attachment]]:
    """校验附件引用并创建发送问题对应的新轮次。"""
    attachments = await attachment_repo.require_attachments(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        attachment_ids=referenced_attachment_ids(content_blocks),
    )
    turn = ConversationTurn(
        user_id=user_id,
        conversation_id=conversation_id,
        created_at=utcnow(),
    )
    session.add(turn)
    await session.flush()
    return turn, attachments


async def append_message(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    turn_id: int,
    run_id: str,
    role: str,
    content_blocks: Sequence[dict[str, Any]],
    thinking: str = "",
    tool_calls: Sequence[dict[str, Any]] = (),
    tool_call_id: str = "",
    tool_name: str = "",
    status: str = "completed",
) -> int:
    """追加一条已完成消息并返回消息 ID，事务由调用方提交。"""
    row = Message(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        run_id=run_id,
        role=role,
        content_blocks=[dict(block) for block in content_blocks],
        thinking=thinking,
        tool_calls=[dict(call) for call in tool_calls],
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        status=status,
        created_at=utcnow(),
    )
    session.add(row)
    await session.flush()
    assert row.id is not None
    return int(row.id)


async def close_run_messages(
    session: AsyncSession,
    run: AgentRun,
    *,
    interrupted: bool,
    fallback_text: str | None,
    fallback_status: str,
) -> None:
    """终态时补齐未完成工具回执，并按需追加助手失败消息。"""
    if interrupted:
        rows = await repo.list_run_messages(
            session,
            user_id=run.user_id,
            conversation_id=run.conversation_id,
            run_id=run.id,
        )
        answered = {
            row.tool_call_id
            for row in rows
            if row.role == ROLE_TOOL and row.tool_call_id
        }
        for row in rows:
            if row.role != ROLE_ASSISTANT:
                continue
            for call in row.tool_calls:
                call_id = str(call.get("id") or "")
                if not call_id or call_id in answered:
                    continue
                await append_message(
                    session,
                    user_id=run.user_id,
                    conversation_id=run.conversation_id,
                    turn_id=run.turn_id,
                    run_id=run.id,
                    role=ROLE_TOOL,
                    content_blocks=[{
                        "type": "text",
                        "text": "工具调用未完成（本轮已取消或失败），未执行。",
                    }],
                    tool_call_id=call_id,
                    tool_name=str(call.get("name") or ""),
                    status="interrupted",
                )
                answered.add(call_id)
    if fallback_text is not None:
        await append_message(
            session,
            user_id=run.user_id,
            conversation_id=run.conversation_id,
            turn_id=run.turn_id,
            run_id=run.id,
            role=ROLE_ASSISTANT,
            content_blocks=[dict(block) for block in text_blocks(fallback_text)],
            status=fallback_status,
        )


async def load_history(
    session: AsyncSession,
    *,
    user_id: str,
    conversation_id: str,
    max_turn_id: int,
    include_thinking: bool = False,
) -> MessageHistory:
    """读取消息与引用附件，生成只读历史快照；thinking 仅在消息列表回看时加载。"""
    load_rows = (
        repo.load_history_message_rows if include_thinking else repo.load_agent_history_rows
    )
    message_rows = await load_rows(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        max_turn_id=max_turn_id,
    )
    attachment_ids = {
        attachment_id
        for message in message_rows
        for attachment_id in referenced_attachment_ids(message.content_blocks)
    }
    attachment_rows = await attachment_repo.get_attachments_by_ids(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        attachment_ids=tuple(attachment_ids),
    )
    return MessageHistory(
        messages=message_rows,
        attachments={
            attachment_id: to_attachment_record(row)
            for attachment_id, row in attachment_rows.items()
        },
        turn_id=max_turn_id,
    )


async def list_messages(
    session: AsyncSession,
    conversation_id: str,
    user_id: str,
    limit: int = 0,
) -> list[MessageResp]:
    """读取事实消息，复用历史快照并补齐失败运行错误。"""
    await conversation_repo.assert_conversation_access(session, conversation_id, user_id)
    turn_id = await repo.latest_sent_turn_id(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
    )
    if turn_id is None:
        return []
    history = await load_history(
        session,
        user_id=user_id,
        conversation_id=conversation_id,
        max_turn_id=turn_id,
        include_thinking=True,
    )
    rows = list(history.messages)
    if limit > 0:
        rows = rows[-limit:]
    failed_run_ids = [
        row.run_id
        for row in rows
        if row.role == ROLE_ASSISTANT and row.status in {"failed", "interrupted"} and row.run_id
    ]
    run_errors = await run_repo.find_run_errors(session, failed_run_ids)
    messages: list[MessageResp] = []
    for row in rows:
        run_error, run_error_code = (
            run_errors.get(row.run_id, ("", ""))
            if row.role == ROLE_ASSISTANT and row.status in {"failed", "interrupted"}
            else ("", "")
        )
        blocks: list[ContentBlockResp] = []
        for block in row.content_blocks:
            block_type = str(block.get("type") or "")
            if block_type == "text":
                blocks.append(ContentBlockResp(type="text", text=str(block.get("text") or "")))
                continue
            attachment_id = str(block.get("attachment_id") or "")
            record = history.attachments.get(attachment_id)
            blocks.append(ContentBlockResp(
                type="image" if block_type == "image" else "file",
                attachment_id=attachment_id,
                attachment=attachment_response(record) if record is not None else None,
            ))
        messages.append(MessageResp(
            id=row.id,
            turn_id=row.turn_id,
            role=row.role,
            content_blocks=blocks,
            thinking=row.thinking,
            tool_calls=list(row.tool_calls),
            tool_call_id=row.tool_call_id,
            tool_name=row.tool_name,
            status=row.status,
            run_id=row.run_id,
            run_error=run_error,
            run_error_code=run_error_code,
            created_at=row.created_at,
        ))
    return messages
