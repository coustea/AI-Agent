"""Chat、附件与工作区纯 HTTP/SSE 传输路由层。"""

from __future__ import annotations

from collections.abc import AsyncIterator

from fastapi import APIRouter, File, Form, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app.api.deps import CurrentUser, DbSession, EventRunDep, RunServiceDep
from app.api.response import fail, ok
from app.repositories import chat as repo
from app.schemas.chat import (
    AttachmentLookupReq,
    CreateConversationReq,
    RenameConversationReq,
    StartRunReq,
)
from app.services import attachments as attachments_service
from app.services import chat as chat_service
from app.storage.workspace import UnsafePathError

router = APIRouter()


@router.post("/conversations")
async def create_conversation(
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
    payload: CreateConversationReq | None = None,
) -> JSONResponse:
    """创建新对话会话。"""
    title = payload.title if payload is not None else ""
    conversation = await chat_service.create_conversation(
        session, identity.user_id, title, cfg=runs.cfg,
    )
    return ok(conversation)


@router.get("/conversations")
async def list_conversations(
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
    limit: int = Query(default=50, ge=1, le=200),
) -> JSONResponse:
    """查询当前登录用户的会话列表。"""
    items = await chat_service.list_conversations(
        session, identity.user_id, limit, cfg=runs.cfg,
    )
    return ok(items)


@router.patch("/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str,
    payload: RenameConversationReq,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """校验归属后修改会话标题。"""
    try:
        await chat_service.rename_conversation(session, conversation_id, identity.user_id, payload.title)
    except ValueError as exc:
        return fail(400, str(exc))
    return ok({"ok": True})


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """软删除指定会话。"""
    await chat_service.delete_conversation(session, conversation_id, identity.user_id)
    return ok({"ok": True})


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    conversation_id: str,
    identity: CurrentUser,
    session: DbSession,
    limit: int = Query(default=0, ge=0, le=500),
) -> JSONResponse:
    """查询指定会话面向用户可见的历史问答消息列表。"""
    items = await chat_service.list_messages(session, conversation_id, identity.user_id, limit)
    return ok(items)


@router.post("/conversations/{conversation_id}/runs")
async def start_run(
    conversation_id: str,
    payload: StartRunReq,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """持久化并启动运行，不把后台任务绑定到 HTTP 响应。"""
    run = await runs.start_run(
        session,
        user_id=identity.user_id,
        conversation_id=conversation_id,
        payload=payload,
    )
    return ok(run, status_code=202)


@router.get("/runs/stream", response_class=EventSourceResponse)
async def user_run_stream(
    identity: CurrentUser,
    runs: RunServiceDep,
) -> AsyncIterator[ServerSentEvent]:
    """订阅当前用户所有会话的运行状态变更，避免多会话并发占满浏览器连接池。"""
    async for event in runs.user_run_events(identity.user_id):
        yield ServerSentEvent(event=event["type"], data=event)


@router.get("/runs/{run_id}")
async def get_run(
    run_id: str,
    identity: CurrentUser,
    runs: RunServiceDep,
) -> JSONResponse:
    """读取本人运行状态。"""
    return ok(await runs.get_run(identity.user_id, run_id))


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    identity: CurrentUser,
    runs: RunServiceDep,
) -> JSONResponse:
    """取消图执行并保存终态，断开观察连接不会进入此接口。"""
    return ok(await runs.cancel_run(identity.user_id, run_id))


@router.get("/runs/{run_id}/events", response_class=EventSourceResponse)
async def run_events(
    run: EventRunDep,
    runs: RunServiceDep,
    after: int = Query(default=0, ge=0),
) -> AsyncIterator[ServerSentEvent]:
    """订阅持久事件并使用框架原生保活，断开订阅不影响后台 Agent。"""
    async for cursor, name, data in runs.events(run, after):
        yield ServerSentEvent(event=name, data={**data, "cursor": cursor})


@router.post("/attachments/lookup")
async def lookup_attachment(
    payload: AttachmentLookupReq,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """校验会话归属后查询可复用附件，未命中时明确返回 null。"""
    attachment = await attachments_service.lookup_attachment(
        session,
        user_id=identity.user_id,
        conversation_id=payload.conversation_id,
        sha256=payload.sha256,
        size=payload.size,
        cfg=runs.cfg,
    )
    return ok({"attachment": attachment})


@router.post("/attachments")
async def upload_attachment(
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
    conversation_id: str = Form(...),
    sha256: str = Form(...),
    file: UploadFile = File(...),
) -> JSONResponse:
    """上传文档或图片附件到指定会话工作区。"""
    # 多读取一个字节即可识别超限附件，无需先把任意大小的上传文件全部读入内存。
    data = await file.read(runs.cfg.chat.max_attachment_bytes + 1)
    attachment = await attachments_service.upload_attachment(
        session,
        user_id=identity.user_id,
        conversation_id=conversation_id,
        filename=file.filename or "attachment",
        data=data,
        sha256=sha256,
        cfg=runs.cfg,
    )
    return ok(attachment)


@router.get("/attachments/{attachment_id}/download", response_model=None)
async def download_attachment(
    attachment_id: str,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> FileResponse | JSONResponse:
    """校验归属后下载或预览原始附件文件。"""
    try:
        # 下载文件前先校验用户归属，客户端传入的附件 ID 不能直接转换为磁盘路径。
        attachment, path = await attachments_service.get_attachment_file(
            session,
            user_id=identity.user_id,
            attachment_id=attachment_id,
            cfg=runs.cfg,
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


@router.get("/conversations/{conversation_id}/outputs")
async def list_outputs(
    conversation_id: str,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """读取当前会话 output 目录内的产物列表。"""
    return ok(await chat_service.list_outputs(
        session,
        user_id=identity.user_id,
        conversation_id=conversation_id,
        cfg=runs.cfg,
    ))


@router.get("/conversations/{conversation_id}/outputs/{file_path:path}", response_model=None)
async def output_content(
    conversation_id: str,
    file_path: str,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> FileResponse | JSONResponse:
    """鉴权后按路径传输 output 成品，复用 FileResponse 的 MIME、Range 和下载支持。"""
    try:
        path = await chat_service.get_output_file(
            session,
            user_id=identity.user_id,
            conversation_id=conversation_id,
            file_path=file_path,
            cfg=runs.cfg,
        )
    except UnsafePathError:
        return fail(400, "产物路径不合法")
    except FileNotFoundError:
        return fail(404, "产物不存在或文件已丢失")
    return FileResponse(
        path,
        filename=path.name,
        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"},
    )
