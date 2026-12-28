"""Chat、附件与工作区纯 HTTP/SSE 传输路由层。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Annotated

from fastapi import APIRouter, Depends, File, Form, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent

from app.api.deps import (
    CurrentUser,
    DbSession,
    RunServiceDep,
    SettingsDep,
)
from app.api.response import fail, ok
from app.repositories.attachments import AttachmentNotFoundError
from app.schemas.chat import (
    AttachmentLookupReq,
    RenameConversationReq,
    StartRunReq,
)
from app.services import attachments as attachment_service
from app.services import conversation as conversation_service
from app.services import messages as message_service

router = APIRouter()

# http://127.0.0.1/api/v1/conversations
@router.post("/conversations")
async def create_conversation(
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """创建未命名会话；首轮提问自动生成标题或通过重命名接口设置。"""
    conversation = await conversation_service.create_conversation(session, identity.user_id)
    return ok(conversation)


@router.get("/conversations")
async def list_conversations(
    identity: CurrentUser,
    session: DbSession,
    limit: int = 50,
) -> JSONResponse:
    """查询当前登录用户的会话列表。"""
    items = await conversation_service.list_conversations(session, identity.user_id, limit)
    return ok(items)


@router.patch("/conversations/{conversation_id}")
async def rename_conversation(
    conversation_id: str,
    payload: RenameConversationReq,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """校验归属后修改会话标题。"""
    await conversation_service.rename_conversation(session, conversation_id, identity.user_id, payload.title)
    return ok({"ok": True})


@router.delete("/conversations/{conversation_id}")
async def delete_conversation(
    conversation_id: str,
    identity: CurrentUser,
    session: DbSession,
    cfg: SettingsDep,
) -> JSONResponse:
    """物理删除指定会话、关联记录与工作区目录。"""
    await conversation_service.delete_conversation(
        session, conversation_id, identity.user_id, cfg=cfg,
    )
    return ok({"ok": True})


@router.get("/conversations/{conversation_id}/messages")
async def list_messages(
    conversation_id: str,
    identity: CurrentUser,
    session: DbSession,
    limit: int = 0,
) -> JSONResponse:
    """直接读取会话的 user、assistant、tool 事实消息。"""
    items = await message_service.list_messages(session, conversation_id, identity.user_id, limit)
    return ok(items)


@router.get("/conversations/{conversation_id}/context")
async def get_conversation_context(
    conversation_id: str,
    identity: CurrentUser,
    session: DbSession,
    runs: RunServiceDep,
) -> JSONResponse:
    """返回当前会话在当前所选模型下的主 Agent 上下文占用快照。"""
    data = await runs.get_conversation_context(
        session, user_id=identity.user_id, conversation_id=conversation_id,
    )
    return ok(data)


@router.post("/conversations/{conversation_id}/runs")
async def start_run(
    conversation_id: str,
    payload: StartRunReq,
    identity: CurrentUser,
    runs: RunServiceDep,
) -> JSONResponse:
    """建立运行并启动后台执行。"""
    run = await runs.start_run(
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
    """订阅当前用户所有会话的运行状态变更，跨连接建立后先发送活动快照。"""
    async for event in runs.user_run_events(identity.user_id):
        yield ServerSentEvent(event=event["type"], data=event)


@router.post("/runs/{run_id}/cancel")
async def cancel_run(
    run_id: str,
    identity: CurrentUser,
    runs: RunServiceDep,
) -> JSONResponse:
    """请求取消并等待任务、工具子进程与终态落盘全部完成。"""
    return ok(await runs.cancel_run(identity.user_id, run_id))


async def _authorized_run_stream(
    run_id: str,
    identity: CurrentUser,
    runs: RunServiceDep,
    after: int = 0,
) -> int:
    """在 SSE 响应建立前校验运行归属，并返回整数续订序号。"""
    await runs.assert_run_access(identity.user_id, run_id)
    return after


@router.get("/runs/{run_id}/events", response_class=EventSourceResponse)
async def run_events(
    run_id: str,
    identity: CurrentUser,
    runs: RunServiceDep,
    after: Annotated[int, Depends(_authorized_run_stream)],
) -> AsyncIterator[ServerSentEvent]:
    """订阅实时事件；事件使用整数序号作为 SSE id，缺失活跃通道时由服务补发 end。"""
    async for event in runs.stream_events(identity.user_id, run_id, after):
        yield ServerSentEvent(
            event=event.name,
            data=event.data,
            id=str(event.seq) if event.seq else None,
        )


@router.post("/attachments/lookup")
async def lookup_attachment(
    payload: AttachmentLookupReq,
    identity: CurrentUser,
    session: DbSession,
) -> JSONResponse:
    """校验会话归属后查询可复用附件，未命中时明确返回 null。"""
    attachment = await attachment_service.lookup_attachment(
        session,
        user_id=identity.user_id,
        conversation_id=payload.conversation_id,
        sha256=payload.sha256,
    )
    return ok({"attachment": attachment})


@router.post("/attachments")
async def upload_attachment(
    identity: CurrentUser,
    session: DbSession,
    cfg: SettingsDep,
    conversation_id: str = Form(...),
    file: UploadFile = File(...),
) -> JSONResponse:
    """上传文档或图片附件到指定会话工作区，发送时由消息内容块引用。"""
    # 多读取一个字节即可识别超限附件，无需先把任意大小的上传文件全部读入内存。
    data = await file.read(cfg.chat.max_attachment_bytes + 1)
    attachment = await attachment_service.upload_attachment(
        session,
        user_id=identity.user_id,
        conversation_id=conversation_id,
        filename=file.filename or "attachment",
        data=data,
        cfg=cfg,
    )
    return ok(attachment)


@router.get("/attachments/{attachment_id}/download", response_model=None)
async def download_attachment(
    attachment_id: str,
    identity: CurrentUser,
    session: DbSession,
    cfg: SettingsDep,
) -> FileResponse | JSONResponse:
    """校验归属后下载或预览原始附件文件。"""
    try:
        # 下载文件前先校验用户归属，客户端传入的附件 ID 不能直接转换为磁盘路径。
        attachment, path = await attachment_service.get_attachment_file(
            session,
            user_id=identity.user_id,
            attachment_id=attachment_id,
            cfg=cfg,
        )
    except AttachmentNotFoundError:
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
    cfg: SettingsDep,
) -> JSONResponse:
    """读取当前会话 output 目录内的产物列表。"""
    return ok(await conversation_service.list_outputs(
        session,
        user_id=identity.user_id,
        conversation_id=conversation_id,
        cfg=cfg,
    ))


@router.get("/conversations/{conversation_id}/outputs/{file_path:path}", response_model=None)
async def output_content(
    conversation_id: str,
    file_path: str,
    identity: CurrentUser,
    session: DbSession,
    cfg: SettingsDep,
) -> FileResponse | JSONResponse:
    """鉴权后按路径传输 output 成品，复用 FileResponse 的 MIME、Range 和下载支持。"""
    try:
        path = await conversation_service.get_output_file(
            session,
            user_id=identity.user_id,
            conversation_id=conversation_id,
            file_path=file_path,
            cfg=cfg,
        )
    except FileNotFoundError:
        return fail(404, "产物不存在或文件已丢失")
    return FileResponse(
        path,
        filename=path.name,
        headers={"X-Content-Type-Options": "nosniff", "Content-Security-Policy": "sandbox"},
    )
