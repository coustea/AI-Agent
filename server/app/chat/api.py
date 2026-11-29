"""Chat、附件与工作区纯 HTTP/SSE 传输路由层。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, File, Form, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth.security import get_current_user
from app.chat import repo
from app.chat.schemas import (
    AttachmentLookupReq,
    CreateConversationReq,
    RenameConversationReq,
    StartRunReq,
)
from app.chat.service import ChatService
from app.chat.workspace import UnsafePathError, guess_mime
from app.config import settings
from app.db import get_session
from app.response import SSE_HEADERS, fail, ok, sse_with_heartbeat

router = APIRouter()


def get_chat_service(request: Request) -> ChatService:
    """从 FastAPI 应用状态读取单例 `ChatService`。"""
    return request.app.state.chat_service


@router.post("/conversations")
async def create_conversation(
    payload: CreateConversationReq | None = None,
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """创建新对话会话。"""
    identity = get_current_user()
    title = payload.title if payload is not None else ""
    conversation = await service.create_conversation(session, identity.user_id, title)
    return ok(conversation)


@router.get("/conversations")
async def list_conversations(
    limit: int = Query(default=50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """查询当前登录用户的会话列表。"""
    identity = get_current_user()
    items = await service.list_conversations(session, identity.user_id, limit)
    return ok(items)


@router.patch("/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str,
    payload: RenameConversationReq,
    session: AsyncSession = Depends(get_session),
) -> JSONResponse:
    """校验归属后修改会话标题。

    Args:
        conversation_id: 待修改的会话标识。
        payload: 新标题。
        session: 当前请求的数据库会话。

    Returns:
        成功响应或标题无效、会话不存在的错误响应。
    """
    identity = get_current_user()
    try:
        await repo.rename_conversation(session, conversation_id, identity.user_id, payload.title)
        await session.commit()
    except ValueError as exc:
        return fail(400, str(exc))
    return ok({"ok": True})


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """软删除指定会话。"""
    identity = get_current_user()
    await service.delete_conversation(session, conversation_id, identity.user_id)
    return ok({"ok": True})


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    conversation_id: str,
    limit: int = Query(default=0, ge=0, le=500),
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """查询指定会话面向用户可见的历史问答消息列表。"""
    identity = get_current_user()
    items = await service.list_messages(session, conversation_id, identity.user_id, limit)
    return ok(items)


@router.post("/conversations/{conversation_id}/runs")
async def start_run(
    conversation_id: str, payload: StartRunReq,
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """持久化并启动运行，不把后台任务绑定到 HTTP 响应。"""
    run = await service.start_run(
        session, user_id=get_current_user().user_id, conversation_id=conversation_id,
        question=payload.content, attachment_ids=payload.attachment_ids, enable_thinking=payload.enable_thinking,
    )
    return ok(run, status_code=202)


@router.get("/conversations/{conversation_id}/runs/latest")
async def latest_run(conversation_id: str, service: ChatService = Depends(get_chat_service)) -> JSONResponse:
    """刷新或切换页面后恢复最近运行。"""
    return ok(await service.latest_run(get_current_user().user_id, conversation_id))


@router.get("/runs/{run_id}")
async def get_run(run_id: str, service: ChatService = Depends(get_chat_service)) -> JSONResponse:
    """读取本人运行状态。"""
    return ok(await service.get_run(get_current_user().user_id, run_id))


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, service: ChatService = Depends(get_chat_service)) -> JSONResponse:
    """等待显式停止及资源清理，断开观察连接不会进入此接口。"""
    return ok(await service.cancel_run(get_current_user().user_id, run_id))


@router.get("/runs/{run_id}/events")
async def run_events(
    run_id: str, after: int = Query(default=0, ge=0),
    service: ChatService = Depends(get_chat_service),
) -> StreamingResponse:
    """订阅持久事件；每帧携带游标，用于重连补发和去重。"""
    user_id = get_current_user().user_id
    run = await service.get_run(user_id, run_id)
    async def source() -> AsyncIterator[tuple[str, dict[str, Any]]]:
        """只消费事件记录，不持有或取消 Agent 执行。"""
        async for cursor, name, data in service.events(run, after):
            yield name, {**data, "cursor": cursor}
    return StreamingResponse(
        sse_with_heartbeat(source(), heartbeat_seconds=settings.chat.heartbeat_seconds),
        media_type="text/event-stream", headers=SSE_HEADERS,
    )


@router.get("/executions/{execution_id}/logs")
async def execution_logs(
    execution_id: str, offset: int = Query(default=0, ge=0),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """读取本人命令的有限日志窗口，不接受任意文件路径。"""
    return ok(await service.execution_logs(get_current_user().user_id, execution_id, offset))


@router.post("/attachments/lookup")
async def lookup_attachment(
    payload: AttachmentLookupReq,
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """校验会话归属后查询可复用附件，未命中时明确返回 null。"""
    attachment = await service.lookup_attachment(
        session,
        user_id=get_current_user().user_id,
        conversation_id=payload.conversation_id,
        sha256=payload.sha256,
        size=payload.size,
    )
    return ok({"attachment": attachment})


@router.post("/attachments")
async def upload_attachment(
    conversation_id: str = Form(...),
    sha256: str = Form(...),
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """上传文档或图片附件到指定会话工作区。"""
    identity = get_current_user()
    # 多读取一个字节即可识别超限附件，无需先把任意大小的上传文件全部读入内存。
    data = await file.read(settings.chat.max_attachment_bytes + 1)
    attachment = await service.upload_attachment(
        session,
        user_id=identity.user_id,
        conversation_id=conversation_id,
        filename=file.filename or "attachment",
        data=data,
        sha256=sha256,
    )
    return ok(attachment)


@router.get("/attachments/{attachment_id}/download", response_model=None)
async def download_attachment(
    attachment_id: str,
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> FileResponse | JSONResponse:
    """校验归属后下载或预览原始附件文件。"""
    identity = get_current_user()
    try:
        # 下载文件前先校验用户归属，客户端传入的附件 ID 不能直接转换为磁盘路径。
        attachment, path = await service.get_attachment_file(
            session,
            user_id=identity.user_id,
            attachment_id=attachment_id,
        )
    except repo.AttachmentNotFoundError:
        return fail(404, "附件不存在")
    except FileNotFoundError:
        return fail(404, "附件文件已丢失")
    return FileResponse(
        path=path,
        media_type=attachment.mime,
        filename=attachment.filename,
        headers={
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/workspaces/{conversation_id}/files")
async def list_workspace(
    conversation_id: str,
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> JSONResponse:
    """递归列出指定会话 output 目录内的产物文件。"""
    identity = get_current_user()
    try:
        files = await service.list_workspace(
            session, user_id=identity.user_id, conversation_id=conversation_id
        )
    except UnsafePathError:
        return fail(400, "会话 ID 不合法")
    return ok(files)


@router.get("/workspaces/{conversation_id}/files/{filename:path}", response_model=None)
async def download_workspace(
    conversation_id: str,
    filename: str,
    session: AsyncSession = Depends(get_session),
    service: ChatService = Depends(get_chat_service),
) -> FileResponse | JSONResponse:
    """校验归属与路径安全后下载或预览工作区产物文件。"""
    identity = get_current_user()
    try:
        path = await service.get_workspace_file(
            session,
            user_id=identity.user_id,
            conversation_id=conversation_id,
            filename=filename,
        )
    except UnsafePathError:
        return fail(400, "文件名不合法")
    except FileNotFoundError:
        return fail(404, "文件不存在")
    return FileResponse(
        path=path,
        media_type=guess_mime(filename),
        filename=path.name,
        headers={
            "X-Content-Type-Options": "nosniff",
        },
    )
