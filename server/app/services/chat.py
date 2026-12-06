"""Chat 应用服务：独立运行生命周期、持久事件、会话与产物访问控制。"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from loguru import logger
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.contracts import (
    ChatPrincipal,
    RunResult,
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
)
from app.agent.messages import dump_messages, extract_message_text, history_messages, load_messages
from app.agent.stream import format_run_error
from app.agent.tutor import TutorAgent
from app.attachments.storage import (
    InvalidUploadError,
    get_attachment_kind,
    get_attachment_path,
    original_matches,
    sanitize_filename,
    validate_upload,
    write_original,
)
from app.db import session_scope, utcnow
from app.logger import error_reason, log_exception, redact_log
from app.models import AgentRun, Attachment, Conversation, Message, RunEvent
from app.repositories import chat as repo
from app.schemas.chat import (
    AttachmentResp,
    ConversationResp,
    MessageResp,
    OutputFileResp,
    RegenerateRunReq,
    SendRunReq,
)
from app.services import profile as profile_service
from app.services.inputs import build_user_message, extract_attachment
from app.workspace import guess_mime, list_output_files, resolve_output_file, safe_join


def attachment_response(attachment: Attachment) -> AttachmentResp:
    """将附件元数据转换为上传和去重查询共用的响应。"""
    return AttachmentResp(
        id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        size=attachment.size,
        text_length=attachment.text_length,
        extract_error=attachment.extract_error,
        download_url=f"/api/v1/attachments/{attachment.id}/download",
    )


def buffer_event(
    pending: list[RunEvent], run_id: str, name: str, data: dict[str, Any]
) -> None:
    """合并同一调用的连续正文分片，其余事件按序追加，减少逐 token 落库。"""
    if name in {"message", "thinking"} and data.get("text") and not data.get("reset"):
        tail = pending[-1] if pending else None
        if (
            tail is not None
            and tail.name == name
            and not tail.data.get("reset")
            and tail.data.get("call_id") == data.get("call_id")
        ):
            tail.data = {**tail.data, "text": tail.data.get("text", "") + data["text"]}
            return
    pending.append(RunEvent(run_id=run_id, name=name, data=data))


class AgentUnavailableError(Exception):
    """主对话模型未配置或不可用异常（映射 HTTP 503）。"""


class ConversationBusyError(Exception):
    """同一会话已有正在执行的对话轮次冲突异常（映射 HTTP 409）。"""


class EmptyQuestionError(Exception):
    """用户提交纯空白提问内容异常（映射 HTTP 400）。"""


class RegenerateUnavailableError(Exception):
    """当前会话不满足最后一轮重新生成前置条件异常（映射 HTTP 400）。"""


class ChatService:
    """统一管理会话 CRUD、单轮流式对话生命周期、附件存取与工作区产物访问的应用服务。"""

    def __init__(
        self,
        *,
        agent: TutorAgent,
    ) -> None:
        """保存业务依赖、配置及当前进程负责的后台任务；会话占用由数据库约束保证。"""
        self._agent = agent
        self.cfg = agent.cfg
        self._workspace_root = self.cfg.chat_workspace_dir
        self._memory_root = self.cfg.memory_dir
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._run_signals: dict[str, asyncio.Event] = {}
        self._closing = False

    def _to_conversation_resp(self, conversation: Conversation) -> ConversationResp:
        """将持久化会话模型转换为附带上下文窗口大小的响应 DTO。"""
        response = ConversationResp.model_validate(conversation, from_attributes=True)
        response.context_window = self.cfg.agent.context.context_window
        return response

    def _notify_run(self, run_id: str) -> None:
        """唤醒等待该运行新事件的所有 SSE 订阅协程。"""
        signal = self._run_signals.pop(run_id, None)
        if signal is not None:
            signal.set()

    async def create_conversation(
        self, session: AsyncSession, user_id: str, title: str = ""
    ) -> ConversationResp:
        """创建会话并校验响应字段。

        Args:
            session: 当前请求的数据库会话。
            user_id: 会话所属用户。
            title: 初始标题。

        Returns:
            包含模型上下文窗口的会话响应。
        """
        conversation = await repo.create_conversation(session, user_id, title)
        await session.commit()
        return self._to_conversation_resp(conversation)

    async def list_conversations(
        self, session: AsyncSession, user_id: str, limit: int = 50
    ) -> list[ConversationResp]:
        """按最近活跃时间倒序列出用户会话。

        Args:
            session: 当前请求的数据库会话。
            user_id: 会话所属用户。
            limit: 返回数量上限。

        Returns:
            包含模型上下文窗口的会话响应列表。
        """
        rows = await repo.list_conversations(session, user_id, limit)
        return [self._to_conversation_resp(conversation) for conversation in rows]

    async def delete_conversation(self, session: AsyncSession, conversation_id: str, user_id: str) -> None:
        """在会话行锁内校验占用并软删除，避免删除与启动任务并发。"""
        conversation = await repo.get_conversation(session, conversation_id, user_id, lock=True)
        if await repo.get_active_run(session, conversation_id) is not None:
            raise ConversationBusyError("会话正在运行，请等待本轮结束")
        conversation.deleted_at = utcnow()
        session.add(conversation)
        await session.commit()

    async def rename_conversation(
        self, session: AsyncSession, conversation_id: str, user_id: str, title: str,
    ) -> None:
        """校验归属和标题，在业务事务中更新会话。

        Args:
            session: 当前请求的数据库会话。
            conversation_id: 待修改的会话。
            user_id: 当前认证用户。
            title: 用户提交的新标题。

        Raises:
            ValueError: 标题为空白。
            repo.ConversationNotFoundError: 会话不存在或不属于当前用户。
        """
        clean = title.strip()
        if not clean:
            raise ValueError("标题不能为空")
        conversation = await repo.get_conversation(session, conversation_id, user_id)
        conversation.title = clean[:200]
        conversation.updated_at = utcnow()
        session.add(conversation)
        await session.commit()

    async def list_messages(
        self,
        session: AsyncSession,
        conversation_id: str,
        user_id: str,
        limit: int = 0,
    ) -> list[MessageResp]:
        """从可见消息、运行关联和持久事件装配历史，不再重建隐藏模型消息。"""
        await repo.get_conversation(session, conversation_id, user_id)
        rows = await repo.list_messages(session, conversation_id)
        if limit:
            rows = rows[:limit]
        attachment_ids = [
            block["attachment_id"] for row in rows for block in row.content
            if block["type"] in {"image", "file"}
        ]
        attachments = await repo.find_attachments(session, conversation_id, attachment_ids)
        by_id = {attachment.id: attachment_response(attachment) for attachment in attachments}
        answer_ids = [row.id for row in rows if row.role == repo.ROLE_ASSISTANT]
        runs = (await session.exec(select(AgentRun).where(
            AgentRun.assistant_message_id.in_(answer_ids),
        ))).all() if answer_ids else []
        by_answer = {run.assistant_message_id: run for run in runs}
        events: dict[str, list[dict[str, Any]]] = {run.id: [] for run in runs}
        if runs:
            for event in (await session.exec(select(RunEvent).where(
                RunEvent.run_id.in_(events), RunEvent.name.in_(["message", "progress"]),
            ).order_by(RunEvent.id))).all():
                if event.name == "message" or event.data.get("phase") == "tool":
                    events[event.run_id].append({"name": event.name, "data": event.data})
        messages: list[MessageResp] = []
        for row in rows:
            run = by_answer.get(row.id)
            content = [
                {**block, "attachment": by_id[block["attachment_id"]].model_dump()}
                if block["type"] in {"image", "file"} and block["attachment_id"] in by_id
                else block for block in row.content
            ]
            messages.append(MessageResp(
                id=row.id, role=row.role, content=content, status=row.status,
                tokens=row.tokens, events=events.get(run.id, []) if run else [],
                usage=run.usage if run else None, run_id=run.id if run else None,
                error=run.error if run else "", created_at=row.created_at,
            ))
        return messages

    async def save_result(
        self, session: AsyncSession, conversation: Conversation, result: RunResult,
        *, user_message_id: int, regenerate: bool,
    ) -> None:
        """在收尾事务内保存答案和有效快照；失败重生成保留原答案。"""
        if regenerate and result.status != STATUS_COMPLETED:
            return
        current = await repo.get_conversation(session, conversation.id, conversation.user_id)
        if result.context_messages is None:
            result.context_tokens = current.context_tokens
            result.context_breakdown = current.context_breakdown
        if regenerate:
            # 先解除旧运行的回答关联，再删除旧答案，SQLite 与 MySQL 行为一致。
            await session.exec(update(AgentRun).where(
                AgentRun.conversation_id == conversation.id,
                AgentRun.assistant_message_id > user_message_id,
            ).values(assistant_message_id=None))
            await repo.delete_messages_after(session, conversation.id, user_message_id)
        text = (
            extract_message_text(result.final_message.content)
            if result.final_message is not None and result.status == STATUS_COMPLETED
            else result.partial_text or result.error or "[本轮生成已停止]"
        )
        answer = Message(
            conversation_id=conversation.id, role=repo.ROLE_ASSISTANT,
            content=[{"type": "text", "text": text}], status=result.status,
            tokens=result.output_tokens or 0,
        )
        session.add(answer)
        current.updated_at = utcnow()
        if result.context_messages is not None:
            current.context_messages = dump_messages(result.context_messages)
        current.context_tokens = result.context_tokens
        current.context_breakdown = result.context_breakdown
        session.add(current)
        await session.flush()
        result.message_id = answer.id

    async def start_run(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
        payload: SendRunReq | RegenerateRunReq,
    ) -> AgentRun:
        """在同一事务中校验会话、保存提问并注册运行，提交后启动后台任务。"""
        if self._closing or not self._agent.enabled:
            raise AgentUnavailableError("对话能力未启用")
        # 行锁串行化“检查占用 + 保存提问”，active_key 唯一约束再兜住数据库层竞争。
        conversation = await repo.get_conversation(session, conversation_id, user_id, lock=True)
        if await repo.get_active_run(session, conversation_id) is not None:
            raise ConversationBusyError("会话正在运行，请等待本轮结束")
        regenerate = payload.action == "regenerate"
        if regenerate:
            user_message = await repo.get_last_user_message(session, conversation_id)
            if user_message is None or conversation.input_context is None:
                raise RegenerateUnavailableError("该会话缺少可重新生成的输入快照")
            content = user_message.content
        else:
            content = [block.model_dump() for block in payload.content]
        attachment_ids = list(dict.fromkeys(
            block["attachment_id"] for block in content if block["type"] in {"image", "file"}
        ))
        question = extract_message_text(content)
        if not question.strip() and not attachment_ids:
            raise EmptyQuestionError("问题内容或附件至少提供一项")
        if len(attachment_ids) > self.cfg.chat.max_attachments_per_message:
            raise InvalidUploadError(f"单条消息最多附带 {self.cfg.chat.max_attachments_per_message} 个附件")
        attachments = await repo.find_attachments(session, conversation_id, attachment_ids)
        if len(attachments) != len(attachment_ids):
            raise repo.AttachmentNotFoundError("附件不存在或不属于当前会话")
        by_id = {attachment.id: attachment for attachment in attachments}
        # 已保存的重生成提问沿用原类型；新提问以实际上传文件为准。
        if not regenerate:
            content = [
                {"type": "image" if by_id[block["attachment_id"]].kind == "image" else "file",
                 "attachment_id": block["attachment_id"]}
                if block["type"] in {"image", "file"} else block for block in content
            ]
        run = AgentRun(user_id=user_id, conversation_id=conversation_id, active_key=conversation_id)
        try:
            if not regenerate:
                first_turn = await repo.get_last_user_message(session, conversation_id) is None
                user_message = await repo.save_user_turn(
                    session, conversation, content=content,
                    auto_title=(re.sub(r"\s+", " ", question).strip() or attachments[0].filename)[:20] if first_turn else None,
                )
            run.user_message_id = user_message.id
            session.add(run)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            if await repo.get_active_run(session, conversation_id) is None:
                raise
            raise ConversationBusyError("会话正在运行，请等待本轮结束") from exc
        for entity in [conversation, run, user_message, *attachments]:
            # 后台任务只持有这次提交的输入快照，不能继续使用请求级 Session 的 ORM 身份映射。
            session.expunge(entity)
        if self._closing:
            await self._finish_run(run.id, "interrupted", "服务已关闭；未自动重放命令")
            raise AgentUnavailableError("服务正在关闭")
        with logger.contextualize(
            user_id=user_id, conversation_id=conversation_id, run_id=run.id,
        ):
            task = asyncio.create_task(self._run(
                run.id, conversation=conversation, user_message=user_message, attachments=by_id,
                enable_thinking=payload.enable_thinking, regenerate=regenerate,
            ), name=f"agent-run:{run.id}")
        self._tasks[run.id] = task

        def release(finished: asyncio.Task[None]) -> None:
            """统一移除已结束任务，并记录未能提交终态的系统错误。"""
            self._tasks.pop(run.id, None)
            if not finished.cancelled() and (error := finished.exception()) is not None:
                log_exception(
                    error, "运行收尾失败；原因：{}", error_reason(error),
                    user_id=user_id, conversation_id=conversation_id, run_id=run.id,
                )

        task.add_done_callback(release)
        return run

    async def start(self) -> None:
        """启动时结束遗留运行，不自动重复执行有副作用的命令。"""
        async with session_scope() as session:
            runs = (await session.exec(select(AgentRun).where(AgentRun.active_key.is_not(None)))).all()
            for run in runs:
                run.status, run.active_key, run.finished_at = "interrupted", None, utcnow()
                run.error = "服务已重启；请检查工作区和日志后继续，未自动重放命令"
                session.add(run)

    async def close(self) -> None:
        """取消并等待应用持有的任务，尚未开始的运行也通过统一入口提交中断状态。"""
        self._closing = True
        tasks = dict(self._tasks)
        for task in tasks.values():
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        for run_id in tasks:
            await self._finish_run(run_id, "interrupted", "服务已关闭；未自动重放命令")

    async def get_run(self, user_id: str, run_id: str) -> AgentRun:
        """只允许读取当前用户未删除会话的运行。"""
        async with session_scope() as session:
            run = await session.get(AgentRun, run_id)
            if run is None or run.user_id != user_id:
                raise repo.ConversationNotFoundError()
            await repo.get_conversation(session, run.conversation_id, user_id)
            return run

    async def latest_run(self, user_id: str, conversation_id: str) -> AgentRun | None:
        """恢复页面时获取最近运行，包括已经结束但尚未消费的结果。"""
        async with session_scope() as session:
            await repo.get_conversation(session, conversation_id, user_id)
            return (await session.exec(select(AgentRun).where(
                AgentRun.conversation_id == conversation_id,
            ).order_by(AgentRun.created_at.desc()).limit(1))).first()

    async def cancel_run(self, user_id: str, run_id: str) -> AgentRun:
        """验证归属并等待取消清理，已经结束的运行直接返回原有终态。"""
        run = await self.get_run(user_id, run_id)
        if run.active_key is None:
            return run
        task = self._tasks.get(run_id)
        if task is not None:
            if not task.done() and not task.cancelling():
                task.cancel()
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        return await self._finish_run(run_id, "cancelled", "任务已停止")

    async def _finish_run(
        self, run_id: str, status: str, error: str = "", events: list[RunEvent] | None = None,
    ) -> AgentRun:
        """原子提交事件与运行终态并唤醒订阅者；不能覆盖已经完成的结果。"""
        async with session_scope() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            if run.active_key is not None:
                run.status, run.error = status, error
                run.active_key, run.finished_at = None, utcnow()
                session.add(run)
                session.add_all(events or [])
        self._notify_run(run_id)
        return run

    async def _run(
        self, run_id: str, *, conversation: Conversation, user_message: Message,
        attachments: dict[str, Attachment], enable_thinking: bool, regenerate: bool,
    ) -> None:
        """执行后台对话任务，在 macOS 上持有防空闲休眠断言直至收尾完成。

        Args:
            run_id: 已提交的运行编号。
            conversation: 本轮所属会话及上下文快照。
            user_message: 本轮用户输入。
            attachments: 本轮引用的附件。
            enable_thinking: 是否启用主模型思考。
            regenerate: 是否重新生成上一轮回答。
        """
        result = RunResult(run_id=run_id)
        pending: list[RunEvent] = []
        last_flush = time.monotonic()
        started = last_flush
        last_checkpoint = 0.0
        prepare_ms = 0
        # 上下文快照只在工具阶段完成时保存，且不必每次工具返回都写一遍完整上下文。
        checkpoint_interval = 2.0
        memory_path = None
        memory_before = None
        stage, stage_started = "会话初始化", started
        run_log = logger.bind(user_id=conversation.user_id, conversation_id=conversation.id, run_id=run_id)
        run_log.info(
            "对话开始 问题长度={} attachments={} thinking={} regenerate={}",
            len(extract_message_text(user_message.content)), len(attachments), enable_thinking, regenerate,
        )

        async def emit(name: str, data: dict[str, Any]) -> None:
            """有界批量持久化：合并同一调用的连续正文分片，落库后立即唤醒订阅者。"""
            nonlocal last_flush
            buffer_event(pending, run_id, name, data)
            if name in {"progress", "error"} or len(pending) >= 32 or time.monotonic() - last_flush >= .1:
                async with session_scope() as session:
                    session.add_all(pending)
                # 事务成功后才丢弃批次并唤醒等待者，数据库失败时留待最终收尾补传。
                pending.clear()
                last_flush = time.monotonic()
                self._notify_run(run_id)

        idle_sleep_guard: asyncio.subprocess.Process | None = None
        try:
            if sys.platform == "darwin":
                # 每轮独立持有断言；后端异常退出时由 caffeinate 监视的 PID 释放。
                idle_sleep_guard = await asyncio.create_subprocess_exec(
                    "/usr/bin/caffeinate", "-i", "-w", str(os.getpid()),
                )
            async with session_scope() as session:
                run = await session.get(AgentRun, run_id)
                run.status = "running"
                session.add(run)
            await emit("progress", {
                "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                "name": "准备上下文与附件", "state": "running", "elapsed_ms": 0,
            })
            async with session_scope() as session:
                memory_path = await profile_service.ensure_memory(
                    session, conversation.user_id, self._memory_root,
                )
            stage, stage_started = "上下文恢复", time.monotonic()
            history = history_messages(load_messages(conversation.input_context))
            memory_before = memory_path.stat()
            principal = ChatPrincipal(
                conversation.user_id, conversation.id,
                safe_join(self._workspace_root, conversation.user_id, conversation.id), memory_path.parent,
            )
            stage, stage_started = "附件准备", time.monotonic()
            current_message = await build_user_message(
                user_message.content, attachments=attachments,
                workspace_dir=principal.workspace_dir,
                text_budget=self.cfg.chat.max_extract_chars,
            )
            messages = [*history, current_message]
            await emit("progress", {
                "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                "name": "准备上下文与附件", "state": "completed", "elapsed_ms": int((time.monotonic() - started) * 1000),
            })
            stage, stage_started = "Agent 执行", time.monotonic()
            # 上下文准备耗时单独记录：它与模型耗时无关，是排查整轮变慢的第一段。
            prepare_ms = int((stage_started - started) * 1000)
            run_log.info("上下文准备完成 elapsed_ms={} messages={} attachments={}",
                         prepare_ms, len(messages), len(attachments))
            async with aclosing(self._agent.stream_run(
                messages, result, principal=principal, enable_thinking=enable_thinking,
            )) as stream:
                async for name, data in stream:
                    if (
                        not regenerate
                        and name == "checkpoint"
                        and result.context_messages is not None
                        and time.monotonic() - last_checkpoint >= checkpoint_interval
                    ):
                        # 仅在工具执行完成后的有效检查点保存；context 事件只是估算更新，不触发持久化。
                        last_checkpoint = time.monotonic()
                        async with session_scope() as session:
                            current = await repo.get_conversation(session, conversation.id, conversation.user_id)
                            current.context_messages = dump_messages(result.context_messages)
                            current.context_tokens = result.context_tokens
                            current.context_breakdown = result.context_breakdown
                            session.add(current)
                    if name != "checkpoint":
                        await emit(name, data)
            if result.final_message is None or not extract_message_text(result.final_message.content).strip():
                raise ValueError("Agent 未返回有效的最终回答")
            result.status = STATUS_COMPLETED
        except asyncio.CancelledError:
            result.status = STATUS_CANCELLED
            run_log.info("对话已取消 stage={}；原因：收到显式停止或服务关闭信号", stage)
        except Exception as exc:
            result.status = STATUS_FAILED
            result.error, retryable = format_run_error(exc)
            log_exception(
                exc, "对话执行终止 stage={} elapsed_ms={} stage_ms={}；原因：{}",
                stage, int((time.monotonic() - started) * 1000),
                int((time.monotonic() - stage_started) * 1000), error_reason(exc),
            )
            await emit("error", {"message": result.error, "retryable": retryable})
        finally:
            async def finalize() -> None:
                """在一个事务内提交答案、有效上下文、末尾事件及运行终态。"""
                result.elapsed_ms = int((time.monotonic() - started) * 1000)
                status = "interrupted" if self._closing and result.status != STATUS_COMPLETED else result.status
                error = "服务已关闭；未自动重放命令" if status == "interrupted" else result.error
                if status == STATUS_CANCELLED:
                    error = "任务已停止"
                try:
                    async with session_scope() as session:
                        run = await session.get(AgentRun, run_id, with_for_update=True)
                        if run.active_key is None:
                            return
                        session.add_all(pending)
                        await self.save_result(
                            session, conversation, result,
                            user_message_id=user_message.id, regenerate=regenerate,
                        )
                        if result.message_id and status != "interrupted":
                            session.add(RunEvent(run_id=run_id, name="done", data={
                                "message_id": result.message_id, "status": result.status,
                                "elapsed_ms": result.elapsed_ms, "thinking_ms": result.thinking_ms,
                                "context_tokens": result.context_tokens,
                                "context_window": self.cfg.agent.context.context_window,
                                "context_breakdown": result.context_breakdown,
                                "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                                "total_tokens": result.total_tokens, "cached_tokens": result.cached_tokens,
                                "model_calls": result.model_calls, "peak_concurrency": result.peak_concurrency,
                                "tool_calls": result.tool_calls or None, "usage_complete": result.usage_complete,
                            }))
                        run.assistant_message_id = result.message_id or None
                        run.status, run.error = status, error
                        run.active_key, run.finished_at = None, utcnow()
                        run.elapsed_ms, run.thinking_ms = result.elapsed_ms, result.thinking_ms
                        run.usage = {
                            "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                            "total_tokens": result.total_tokens, "cached_tokens": result.cached_tokens,
                            "complete": result.usage_complete, "model_calls": result.model_calls,
                            "model_usage": result.model_usage,
                            "request_estimate": {"tokens": result.request_tokens, "breakdown": result.request_breakdown},
                        }
                        session.add(run)
                    self._notify_run(run_id)
                except Exception as exc:
                    log_exception(exc, "结果保存未完成；原因：{}", error_reason(exc))
                    result.status, result.message_id = STATUS_FAILED, 0
                    result.error = f"保存对话结果失败：{redact_log(error_reason(exc))}"
                    await self._finish_run(run_id, STATUS_FAILED, result.error, [
                        *pending, RunEvent(run_id=run_id, name="error",
                                           data={"message": result.error, "retryable": False}),
                    ])
                if memory_path is not None and memory_before is not None:
                    try:
                        current = memory_path.stat()
                        if (current.st_ino, current.st_mtime_ns, current.st_size) != (
                            memory_before.st_ino, memory_before.st_mtime_ns, memory_before.st_size
                        ):
                            async with session_scope() as session:
                                await profile_service.sync_memory_from_disk(session, conversation.user_id, self._memory_root)
                    except Exception as exc:
                        log_exception(exc, "画像同步未完成，已提交的对话结果保留；原因：{}",
                                      error_reason(exc), level="WARNING")
                run_log.info(
                    "对话结束 status={} elapsed_ms={} prepare_ms={} model_calls={} tool_calls={} "
                    "peak_concurrency={} tokens={}/{}/{} cached={}",
                    result.status, result.elapsed_ms, prepare_ms, result.model_calls, len(result.tool_calls),
                    result.peak_concurrency, result.input_tokens, result.output_tokens,
                    result.total_tokens, result.cached_tokens,
                )

            cleanup = asyncio.create_task(finalize())
            try:
                # 显式停止先等待图执行退出和持久化收尾，之后才释放会话占用。
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup
            finally:
                if idle_sleep_guard is not None and idle_sleep_guard.returncode is None:
                    idle_sleep_guard.terminate()
                    await idle_sleep_guard.wait()

    async def events(self, run: AgentRun, after: int) -> AsyncGenerator[tuple[int, str, dict[str, Any]], None]:
        """为已验证归属的运行补发游标之后的事件，事件提交后即时唤醒且不影响后台任务。"""
        run_id = run.id
        while True:
            # 在查库前锁定本轮唤醒信号，避免查询与等待之间漏掉并发写入通知。
            signal = self._run_signals.setdefault(run_id, asyncio.Event())
            async with session_scope() as session:
                run = await session.get(AgentRun, run_id)
                rows = (await session.exec(select(RunEvent).where(
                    RunEvent.run_id == run_id, RunEvent.id > after,
                ).order_by(RunEvent.id).limit(100))).all()
            for row in rows:
                after = row.id
                yield row.id, row.name, row.data
            if not rows and run.active_key is None:
                self._run_signals.pop(run_id, None)
                yield after, "end", {"status": run.status, "message": run.error}
                return
            if not rows:
                await signal.wait()

    async def lookup_attachment(
        self, session: AsyncSession, *, user_id: str, conversation_id: str, sha256: str, size: int
    ) -> AttachmentResp | None:
        """先验证会话归属，仅复用当前会话内原件完整且大小一致的附件。"""
        await repo.get_conversation(session, conversation_id, user_id)
        attachment = await repo.find_attachment_by_hash(session, conversation_id, sha256)
        await session.commit()
        workspace_dir = safe_join(self._workspace_root, user_id, conversation_id)
        if attachment is None or attachment.size != size:
            return None
        if not await asyncio.to_thread(original_matches, attachment, workspace_dir):
            return None
        return attachment_response(attachment)

    async def upload_attachment(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
        filename: str,
        data: bytes,
        sha256: str,
    ) -> AttachmentResp:
        """校验并保存原件，通过唯一约束收敛同会话内的并发上传。

        Args:
            session: 当前请求会话，提交及回滚由本操作负责。
            user_id: 当前认证用户。
            conversation_id: 已创建的目标会话。
            filename: 原始展示名称，不用于物理文件命名。
            data: 大小受限的原始文件字节。
            sha256: 浏览器计算的摘要，必须与后端重算结果一致。

        Returns:
            新附件或复用的原附件；名称、解析缓存和 ID 保持一致。

        Raises:
            InvalidUploadError: 文件格式、大小或摘要不合法。
            repo.ConversationNotFoundError: 会话不存在或不属于当前用户。
        """
        await repo.get_conversation(session, conversation_id, user_id)
        ext = await asyncio.to_thread(
            validate_upload, filename, data, sha256,
            max_bytes=self.cfg.chat.max_attachment_bytes,
        )
        attachment = await repo.find_attachment_by_hash(session, conversation_id, sha256)
        await session.commit()  # 结束读取事务，磁盘操作不占用数据库连接。
        workspace_dir = safe_join(self._workspace_root, user_id, conversation_id)
        if attachment is not None:
            if not await asyncio.to_thread(original_matches, attachment, workspace_dir):
                await write_original(attachment, data, workspace_dir)
            return attachment_response(attachment)

        attachment_id = str(uuid4())
        attachment = Attachment(
            id=attachment_id, conversation_id=conversation_id,
            filename=sanitize_filename(filename), ext=ext,
            kind=get_attachment_kind(ext), mime=guess_mime(filename),
            size=len(data), sha256=sha256,
            stored=f"attachments/{attachment_id}{ext}",
        )
        candidate = get_attachment_path(attachment, workspace_dir)
        extracted = safe_join(workspace_dir, f"attachments/{attachment_id}.extracted.md")
        try:
            await write_original(attachment, data, workspace_dir)
            # 与原件一样，派生全文创建完成后才发布附件记录。
            extraction = asyncio.create_task(asyncio.to_thread(
                extract_attachment, attachment, data, workspace_dir,
            ))
            try:
                await asyncio.shield(extraction)
            except asyncio.CancelledError:
                await extraction
                raise
            session.add(attachment)
            await session.flush()
            await session.commit()
        except IntegrityError:
            await session.rollback()
            candidate.unlink(missing_ok=True)
            extracted.unlink(missing_ok=True)
            winner = await repo.find_attachment_by_hash(session, conversation_id, sha256)
            if winner is None:
                raise
            await session.commit()
            if not await asyncio.to_thread(original_matches, winner, workspace_dir):
                await write_original(winner, data, workspace_dir)
            attachment = winner
        except BaseException:
            candidate.unlink(missing_ok=True)
            extracted.unlink(missing_ok=True)
            await session.rollback()
            raise
        logger.info("附件已保存 conversation_id={} attachment_id={} size={}", conversation_id, attachment.id, attachment.size)
        return attachment_response(attachment)

    async def get_attachment_file(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        attachment_id: str,
    ) -> tuple[Attachment, Path]:
        """校验附件用户归属并返回物理文件路径供安全下载。"""
        attachment = await repo.get_attachment_for_user(session, attachment_id, user_id)
        path = get_attachment_path(attachment, safe_join(
            self._workspace_root, user_id, attachment.conversation_id,
        ))
        if not path.is_file():
            raise FileNotFoundError("附件原件已丢失")
        return attachment, path

    async def list_outputs(
        self, session: AsyncSession, *, user_id: str, conversation_id: str,
    ) -> list[OutputFileResp]:
        """校验会话归属后列出 output 目录内的全部可下载成品。"""
        await repo.get_conversation(session, conversation_id, user_id)
        return [
            OutputFileResp(
                name=entry.name,
                path=entry.path,
                size=entry.size,
                modified_at=entry.modified_at,
                download_url=(
                    f"/api/v1/conversations/{quote(conversation_id, safe='')}"
                    f"/outputs/{quote(entry.path, safe='/')}"
                ),
            )
            for entry in list_output_files(self._workspace_root, user_id, conversation_id)
        ]

    async def get_output_file(
        self, session: AsyncSession, *, user_id: str, conversation_id: str, file_path: str,
    ) -> Path:
        """校验会话归属与安全路径后返回成品物理路径。"""
        await repo.get_conversation(session, conversation_id, user_id)
        return resolve_output_file(self._workspace_root, user_id, conversation_id, file_path)
