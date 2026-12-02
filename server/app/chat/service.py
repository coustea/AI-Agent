"""Chat 应用服务：独立运行生命周期、持久事件、会话与产物访问控制。"""

from __future__ import annotations

import asyncio
import codecs
import re
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from functools import partial
from pathlib import Path
from typing import Any
from urllib.parse import quote
from uuid import uuid4

from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat import repo
from app.chat.agent.tutor import TutorAgent
from app.chat.attachments.storage import (
    InvalidUploadError,
    get_attachment_kind,
    get_attachment_path,
    get_image_size,
    original_matches,
    sanitize_filename,
    validate_upload,
    write_original,
)
from app.chat.attachments.vision import VisionClient
from app.chat.context import prepare_turn
from app.chat.messages import (
    dump_messages,
    extract_message_text,
    load_messages,
    preview_args,
)
from app.chat.schemas import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    RunResult,
    AttachmentBrief,
    AttachmentResp,
    ConversationResp,
    MessageBlockResp,
    MessageResp,
    OutputFileResp,
    ToolStepResp,
)
from app.chat.stream import format_run_error
from app.chat.workspace import (
    ChatPrincipal,
    build_backend,
    guess_mime,
    list_output_files,
    resolve_output_file,
    safe_join,
)
from app.config import AppSettings, settings
from app.db import session_scope, utcnow
from app.logger import error_reason
from app.models import AgentRun, Attachment, CommandExecution, Conversation, Message, RunEvent
from app.profile import service as profile_service


def build_message_blocks(
    hidden_rows: list[Message], answer_row: Message
) -> list[MessageBlockResp] | None:
    """还原真实轨迹，未返回的工具按本轮终态展示。

    Args:
        hidden_rows: 当前轮次按保存顺序排列的原生执行轨迹。
        answer_row: 展示回答及本轮终态。

    Returns:
        有序正文与工具块，无展示内容时返回 None。
    """
    blocks: list[MessageBlockResp] = []
    steps: dict[tuple[str, str | None, str], ToolStepResp] = {}
    for row in hidden_rows:
        data = row.model_message.get("data") if isinstance(row.model_message, dict) else None
        if not isinstance(data, dict):
            continue
        extra = data.get("additional_kwargs", {})
        agent = extra.get("agent", "tutor")
        parent_call_id = extra.get("parent_call_id")
        if row.role == repo.ROLE_ASSISTANT:
            if agent == "tutor" and row.content.strip():
                blocks.append(MessageBlockResp(type="text", text=row.content))
            for call in data.get("tool_calls", []):
                if not call.get("id"):
                    continue  # 无效调用没有可配对标识，不生成伪造工具记录。
                step = ToolStepResp(
                    call_id=call["id"],
                    name=call["name"],
                    agent=agent,
                    parent_call_id=parent_call_id,
                    args=preview_args(call["name"], call["args"]),
                    status="cancelled" if answer_row.status == "cancelled" else "failed",
                )
                steps[(agent, parent_call_id, call["id"])] = step
                if blocks and blocks[-1].type == "tools":
                    blocks[-1].steps.append(step)
                else:
                    blocks.append(MessageBlockResp(type="tools", steps=[step]))
        elif row.role == repo.ROLE_TOOL:
            # 同名子代理可并行执行，必须连同父调用标识匹配，不能只按工具 ID 关联。
            step = steps.get((agent, parent_call_id, data.get("tool_call_id")))
            if step is None:
                continue
            step.result = row.content[:400]
            step.status = extra.get(
                "state", "failed" if data.get("status") == "error" else "completed"
            )
    if answer_row.content:
        blocks.append(MessageBlockResp(type="text", text=answer_row.content))
    return blocks or None


def attachment_response(attachment: Attachment) -> AttachmentResp:
    """将附件元数据转换为上传和去重查询共用的响应。"""
    return AttachmentResp(
        id=attachment.id,
        filename=attachment.filename,
        kind=attachment.kind,
        mime=attachment.mime,
        size=attachment.size,
        text_length=len(attachment.text),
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
        workspace_root: Path | None = None,
        memory_root: Path | None = None,
        vision: VisionClient | None = None,
        planner_model: BaseChatModel | None = None,
        max_attachments_per_message: int | None = None,
        cfg: AppSettings | None = None,
    ) -> None:
        """保存业务依赖、配置及当前进程负责的后台任务；会话占用由数据库约束保证。"""
        self._agent = agent
        self.cfg = cfg or agent.cfg or settings
        self._workspace_root = (workspace_root or self.cfg.chat_workspace_dir).resolve()
        self._memory_root = (memory_root or self.cfg.memory_dir).resolve()
        self._vision = vision
        self._planner_model = planner_model
        self._max_attachments = (
            self.cfg.chat.max_attachments_per_message
            if max_attachments_per_message is None
            else max_attachments_per_message
        )
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closing = False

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
        response = ConversationResp.model_validate(conversation, from_attributes=True)
        response.context_window = self.cfg.agent.context.context_window
        return response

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
        responses: list[ConversationResp] = []
        for conversation in rows:
            response = ConversationResp.model_validate(conversation, from_attributes=True)
            response.context_window = self.cfg.agent.context.context_window
            responses.append(response)
        return responses

    async def delete_conversation(self, session: AsyncSession, conversation_id: str, user_id: str) -> None:
        """在会话行锁内校验占用并软删除，避免删除与启动任务并发。"""
        conversation = await repo.get_conversation(session, conversation_id, user_id, lock=True)
        if await repo.get_active_run(session, conversation_id) is not None:
            raise ConversationBusyError("会话正在运行，请等待本轮结束")
        conversation.deleted_at = utcnow()
        session.add(conversation)
        await session.commit()

    async def list_messages(
        self,
        session: AsyncSession,
        conversation_id: str,
        user_id: str,
        limit: int = 0,
    ) -> list[MessageResp]:
        """查询会话可见问答历史，按时间顺序还原工具与前文块并批量装配内联附件摘要。"""
        await repo.get_conversation(session, conversation_id, user_id)
        rows = await repo.list_messages(session, conversation_id)

        entries: list[tuple[Message, list[Message]]] = []
        pending_hidden: list[Message] = []
        # 隐藏消息属于随后出现的助手回答；遇到新提问时清空，避免跨轮拼接时间线。
        for row in rows:
            if not row.visible:
                pending_hidden.append(row)
            elif row.role == repo.ROLE_USER:
                pending_hidden = []
                entries.append((row, []))
            else:
                entries.append((row, pending_hidden))
                pending_hidden = []

        if limit > 0:
            entries = entries[:limit]

        all_ids = [aid for message, _ in entries for aid in (message.attachment_ids or [])]
        # 一次查询历史页涉及的全部附件，避免每条消息分别访问数据库。
        attachments = await repo.find_attachments(session, user_id, conversation_id, all_ids)
        attachments_by_id = {row.id: row for row in attachments}

        messages: list[MessageResp] = []
        for message, hidden in entries:
            attachment_briefs = [
                AttachmentBrief(
                    id=attachments_by_id[aid].id,
                    filename=attachments_by_id[aid].filename,
                    kind=attachments_by_id[aid].kind,
                    mime=attachments_by_id[aid].mime,
                    size=attachments_by_id[aid].size,
                    download_url=f"/api/v1/attachments/{attachments_by_id[aid].id}/download",
                )
                for aid in (message.attachment_ids or [])
                if aid in attachments_by_id
            ]
            blocks = build_message_blocks(hidden, message) if message.role == repo.ROLE_ASSISTANT else None
            messages.append(
                MessageResp(
                    id=int(message.id or 0),
                    role=message.role,
                    content=message.content,
                    status=message.status,
                    tokens=message.tokens,
                    usage=(message.model_message or {}).get("data", {}).get("additional_kwargs", {}).get("run_usage"),
                    attachment_ids=message.attachment_ids or None,
                    attachments=attachment_briefs or None,
                    blocks=blocks,
                    created_at=message.created_at,
                )
            )
        return messages

    async def save_result(
        self, conversation: Conversation, result: RunResult, *, user_message_id: int, regenerate: bool
    ) -> None:
        """原子保存业务历史和快照；重新生成只有成功后才能替换旧记录。"""
        if regenerate and result.status != STATUS_COMPLETED:
            # 重生成失败时，旧答案及旧快照一起保留；工作区中的真实副作用不回滚。
            return
        answer_message = result.final_message
        answer_row = (
            repo.to_message_row(answer_message, result.status, visible=True)
            if answer_message is not None and result.status == STATUS_COMPLETED
            else Message(
                role=repo.ROLE_ASSISTANT,
                content=result.partial_text or result.error or "[本轮生成已停止]",
                status=result.status,
                visible=True,
            )
        )
        run_usage = {key: getattr(result, key) for key in
                     ("input_tokens", "output_tokens", "total_tokens")}
        run_usage["complete"] = sum(item.get("usage_calls", 0) for item in result.model_usage.values()) == result.model_calls
        native = answer_row.model_message or dump_messages([AIMessage(content=answer_row.content)])[0]
        native["data"].setdefault("additional_kwargs", {})["run_usage"] = run_usage
        answer_row.model_message = native
        transcript = [
            repo.to_message_row(
                message, message.additional_kwargs.get("state", STATUS_COMPLETED), visible=False
            )
            for message in result.transcript
            if not (
                answer_message is not None
                and message.id == answer_message.id
                and isinstance(message, AIMessage)
                and message.additional_kwargs.get("agent") == "tutor"
            )
        ]
        async with session_scope() as session:
            current = await repo.get_conversation(session, conversation.id, conversation.user_id)
            if result.context_messages is None:
                # 准备失败时未发出新的模型请求，不能以默认零值覆盖仍然有效的展示统计。
                result.context_tokens = current.context_tokens
                result.context_breakdown = current.context_breakdown
            if regenerate:
                await repo.delete_messages_after(session, conversation.id, user_message_id)
            await repo.save_run(
                session,
                current,
                transcript,
                answer_row,
                context_messages=dump_messages(result.context_messages, preserve_reasoning=True)
                if result.context_messages is not None
                else current.context_messages,
                context_tokens=result.context_tokens,
                context_breakdown=result.context_breakdown,
            )
            result.message_id = answer_row.id

    async def start_run(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
        question: str | None,
        attachment_ids: list[str],
        enable_thinking: bool,
    ) -> AgentRun:
        """在同一事务中校验会话、保存提问并注册运行，提交后启动后台任务。"""
        if self._closing or not self._agent.enabled:
            raise AgentUnavailableError("对话能力未启用")
        # 行锁串行化“检查占用 + 保存提问”，active_key 唯一约束再兜住数据库层竞争。
        conversation = await repo.get_conversation(session, conversation_id, user_id, lock=True)
        if await repo.get_active_run(session, conversation_id) is not None:
            raise ConversationBusyError("会话正在运行，请等待本轮结束")
        regenerate = question is None
        if regenerate:
            user_message = await repo.get_last_user_message(session, conversation_id)
            if user_message is None or user_message.input_context is None:
                raise RegenerateUnavailableError("该会话缺少可重新生成的输入快照")
            question = user_message.content
            attachment_ids = user_message.attachment_ids or []
        question = question or ""
        attachment_ids = list(dict.fromkeys(item.strip() for item in attachment_ids if item.strip()))
        if len(attachment_ids) > self._max_attachments:
            raise InvalidUploadError(f"单条消息最多附带 {self._max_attachments} 个附件")
        if not question.strip():
            if not attachment_ids:
                raise EmptyQuestionError("问题内容或附件至少提供一项")
            question = "请分析我上传的附件。"
        if conversation.context_messages is None:
            raise RegenerateUnavailableError("会话缺少有效上下文，请修复后继续；历史与文件仍可查看")
        attachments = await repo.find_attachments(session, user_id, conversation_id, attachment_ids)
        if len(attachments) != len(attachment_ids):
            raise repo.AttachmentNotFoundError("附件不存在或不属于当前用户和会话")
        run = AgentRun(user_id=user_id, conversation_id=conversation_id, active_key=conversation_id)
        session.add(run)
        try:
            if not regenerate:
                first_turn = await repo.get_last_user_message(session, conversation_id) is None
                user_message = await repo.save_user_turn(
                    session, conversation, content=question,
                    attachment_ids=attachment_ids or None,
                    input_context=conversation.context_messages,
                    auto_title=re.sub(r"\s+", " ", question).strip()[:20] if first_turn else None,
                )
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
        task = asyncio.create_task(self._run(
            run.id, conversation=conversation, user_message=user_message, attachments=attachments,
            enable_thinking=enable_thinking, regenerate=regenerate,
        ), name=f"agent-run:{run.id}")
        self._tasks[run.id] = task

        def release(finished: asyncio.Task[None]) -> None:
            """统一移除已结束任务，并记录未能提交终态的系统错误。"""
            self._tasks.pop(run.id, None)
            if not finished.cancelled() and (error := finished.exception()) is not None:
                logger.opt(exception=error).error("运行收尾失败 run_id={}", run.id)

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
            commands = (await session.exec(select(CommandExecution).where(CommandExecution.status == "running"))).all()
            for command in commands:
                command.status = "interrupted"
                session.add(command)
                session.add(RunEvent(run_id=command.run_id, name="execution", data={
                    "id": command.id, "command": command.command, "status": "interrupted",
                    "elapsed_ms": command.elapsed_ms, "exit_code": command.exit_code,
                }))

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
        """原子提交事件与运行终态；重复取消或服务关闭不能覆盖已经完成的结果。"""
        async with session_scope() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            if run.active_key is not None:
                run.status, run.error = status, error
                run.active_key, run.finished_at = None, utcnow()
                session.add(run)
                session.add_all(events or [])
            return run

    async def _run(
        self, run_id: str, *, conversation: Conversation, user_message: Message,
        attachments: list[Attachment], enable_thinking: bool, regenerate: bool,
    ) -> None:
        """执行唯一的准备、推理和收尾流程，事件观察者不参与任务生命周期。"""
        result = RunResult()
        pending: list[RunEvent] = []
        last_flush = time.monotonic()
        started = last_flush
        last_checkpoint = 0.0
        prepare_ms = 0
        # 上下文快照只在工具阶段完成时保存，且不必每次工具返回都写一遍完整上下文。
        checkpoint_interval = 2.0
        backend = None
        memory_path = None
        memory_before = None
        stage, stage_started = "会话初始化", started
        deadline = asyncio.timeout(self.cfg.agent.execution.run_timeout)
        run_log = logger.bind(user_id=conversation.user_id, conversation_id=conversation.id)
        run_log.info("对话开始 run_id={} 问题长度={}", run_id, len(user_message.content))

        async def emit(name: str, data: dict[str, Any]) -> None:
            """有界批量持久化：合并同一调用的连续正文分片，阶段变化立即可见。"""
            nonlocal last_flush
            buffer_event(pending, run_id, name, data)
            if name in {"progress", "error"} or len(pending) >= 32 or time.monotonic() - last_flush >= .1:
                async with session_scope() as session:
                    session.add_all(pending)
                # 事务成功后才丢弃批次，数据库失败时仍能在最终收尾尝试保存尚未提交的事件。
                pending.clear()
                last_flush = time.monotonic()

        try:
            async with session_scope() as session:
                run = await session.get(AgentRun, run_id)
                run.status = "running"
                session.add(run)
            async with deadline:
                await emit("progress", {
                    "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                    "name": "准备上下文与附件", "state": "running", "elapsed_ms": 0,
                })
                async with session_scope() as session:
                    memory_path = await profile_service.ensure_memory(
                        session, conversation.user_id, self._memory_root,
                    )
                stage, stage_started = "上下文恢复", time.monotonic()
                history = load_messages(user_message.input_context)
                memory_before = memory_path.stat()
                principal = ChatPrincipal(
                    conversation.user_id, conversation.id,
                    safe_join(self._workspace_root, conversation.user_id, conversation.id), memory_path.parent,
                )
                backend = build_backend(
                    principal,
                    skills_dir=self.cfg.skills_dir,
                    shell_timeout=self.cfg.agent.execution.shell_timeout,
                    record_execution=partial(self.record_execution, run_id),
                )
                stage, stage_started = "附件准备", time.monotonic()
                async with session_scope() as session:
                    prepared = await prepare_turn(
                        session, principal=principal, history=history, question=user_message.content,
                        attachments=attachments, workspace_root=self._workspace_root,
                        vision=self._vision, planner_model=self._planner_model,
                        supports_images=self.cfg.agent.llm.supports_images,
                        enable_thinking=enable_thinking,
                    )
                await emit("progress", {
                    "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                    "name": "准备上下文与附件", "state": "completed", "elapsed_ms": int((time.monotonic() - started) * 1000),
                })
                stage, stage_started = "Agent 执行", time.monotonic()
                # 上下文准备耗时单独记录：它与模型耗时无关，是排查整轮变慢的第一段。
                prepare_ms = int((stage_started - started) * 1000)
                async with aclosing(self._agent.stream_run(prepared, result, backend)) as stream:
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
                                current.context_messages = dump_messages(result.context_messages, preserve_reasoning=True)
                                current.context_tokens = result.context_tokens
                                current.context_breakdown = result.context_breakdown
                                session.add(current)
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
            if deadline.expired():
                result.error = f"本轮任务超过 {self.cfg.agent.execution.run_timeout:g} 秒时限，已有文件保留，可发送新指令继续"
                retryable = True
            reason = f"整轮执行达到 {self.cfg.agent.execution.run_timeout:g} 秒上限" if deadline.expired() else error_reason(exc)
            run_log.opt(exception=exc).error(
                "对话执行终止\n    原因：{}\n    发生阶段：{}\n    整轮耗时：{:.2f} 秒\n    阶段耗时：{:.2f} 秒\n    异常类型：{}",
                reason, stage, time.monotonic() - started, time.monotonic() - stage_started, type(exc).__name__,
            )
            await emit("error", {"message": result.error, "retryable": retryable})
        finally:
            async def finalize() -> None:
                """等待实际资源释放与回答保存，再原子发布终态。"""
                if backend is not None:
                    try:
                        await backend.close()
                    except Exception as exc:
                        # 清理失败不能阻止已有回答和上下文快照落库。
                        run_log.opt(exception=exc).error(
                            "工作区资源清理未完成；原因：{}", error_reason(exc)
                        )

                save_timeout = self.cfg.agent.execution.result_save_timeout
                save_deadline = asyncio.timeout(save_timeout)
                try:
                    async with save_deadline:
                        await self.save_result(
                            conversation,
                            result,
                            user_message_id=user_message.id,
                            regenerate=regenerate,
                        )
                except Exception as exc:
                    reason = (
                        f"结果保存达到 {save_timeout:g} 秒等待上限"
                        if save_deadline.expired()
                        else error_reason(exc)
                    )
                    run_log.opt(exception=exc).error("结果保存未完成；原因：{}", reason)
                    result.status, result.message_id, result.error = (
                        STATUS_FAILED,
                        0,
                        "保存对话结果失败",
                    )
                if memory_path is not None and memory_before is not None:
                    memory_sync_timeout = self.cfg.agent.execution.memory_sync_timeout
                    profile_deadline = asyncio.timeout(memory_sync_timeout)
                    try:
                        current = memory_path.stat()
                        if (current.st_ino, current.st_mtime_ns, current.st_size) != (
                            memory_before.st_ino, memory_before.st_mtime_ns, memory_before.st_size
                        ):
                            async with profile_deadline, session_scope() as session:
                                await profile_service.sync_memory_from_disk(session, conversation.user_id, self._memory_root)
                    except Exception as exc:
                        reason = (
                            f"画像同步达到 {memory_sync_timeout:g} 秒上限"
                            if profile_deadline.expired()
                            else error_reason(exc)
                        )
                        run_log.opt(exception=exc).warning("画像同步未完成，已提交的对话结果保留；原因：{}", reason)
                result.elapsed_ms = int((time.monotonic() - started) * 1000)
                status = "interrupted" if self._closing and result.status != STATUS_COMPLETED else result.status
                if result.message_id and status != "interrupted":
                    pending.append(RunEvent(run_id=run_id, name="done", data={
                        "message_id": result.message_id, "status": result.status, "elapsed_ms": result.elapsed_ms,
                        "thinking_ms": result.thinking_ms, "context_tokens": result.context_tokens,
                        "context_window": self.cfg.agent.context.context_window, "context_breakdown": result.context_breakdown,
                        "input_tokens": result.input_tokens, "output_tokens": result.output_tokens,
                        "total_tokens": result.total_tokens, "cached_tokens": result.cached_tokens,
                        "model_calls": result.model_calls, "peak_concurrency": result.peak_concurrency,
                        "tool_calls": result.tool_calls or None,
                        "usage_complete": (
                            result.model_calls > 0
                            and sum(
                                item.get("usage_calls", 0)
                                for item in result.model_usage.values()
                            ) == result.model_calls
                        ),
                    }))
                elif result.error:
                    pending.append(RunEvent(run_id=run_id, name="error", data={"message": result.error, "retryable": False}))
                error = "服务已关闭；未自动重放命令" if status == "interrupted" else result.error
                if status == STATUS_CANCELLED:
                    error = "任务已停止"
                run_log.info(
                    "对话结束 status={} elapsed_ms={} prepare_ms={} model_calls={} tool_calls={} "
                    "peak_concurrency={} tokens={}/{}/{} cached={}",
                    status, result.elapsed_ms, prepare_ms, result.model_calls, len(result.tool_calls),
                    result.peak_concurrency, result.input_tokens, result.output_tokens,
                    result.total_tokens, result.cached_tokens,
                )
                if result.model_usage:
                    run_log.info("主子智能体累计模型消耗 {}", result.model_usage)
                await self._finish_run(run_id, status, error, pending)

            cleanup = asyncio.create_task(finalize())
            try:
                # 显式停止先等待文件线程、子进程和持久化收尾，之后才释放会话占用。
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                await cleanup

    async def events(self, run: AgentRun, after: int) -> AsyncGenerator[tuple[int, str, dict[str, Any]], None]:
        """为已验证归属的运行补发游标之后的事件，订阅取消不影响后台任务。"""
        run_id = run.id
        while True:
            async with session_scope() as session:
                run = await session.get(AgentRun, run_id)
                rows = (await session.exec(select(RunEvent).where(
                    RunEvent.run_id == run_id, RunEvent.id > after,
                ).order_by(RunEvent.id).limit(100))).all()
            for row in rows:
                after = row.id
                yield row.id, row.name, row.data
            if not rows and run.active_key is None:
                yield after, "end", {"status": run.status, "message": run.error}
                return
            await asyncio.sleep(.2)

    async def record_execution(self, run_id: str, data: dict[str, Any]) -> None:
        """记录通用命令起止信息，并发布可读取日志的执行标识。"""
        async with session_scope() as session:
            execution = await session.get(CommandExecution, data["id"])
            if execution is None:
                execution = CommandExecution(id=data["id"], run_id=run_id, command=data["command"])
            execution.status = data["status"]
            execution.exit_code = data.get("exit_code")
            execution.elapsed_ms = data.get("elapsed_ms", 0)
            session.add(execution)
            session.add(RunEvent(run_id=run_id, name="execution", data=data))

    async def execution_logs(self, user_id: str, execution_id: str, offset: int) -> dict[str, Any]:
        """验证执行归属后按字节游标读取有限日志，避免整文件加载。"""
        async with session_scope() as session:
            execution = await session.get(CommandExecution, execution_id)
            if execution is None:
                raise repo.ConversationNotFoundError()
        run = await self.get_run(user_id, execution.run_id)
        path = safe_join(self._workspace_root, user_id, run.conversation_id, ".executions", execution_id + ".log")
        def read() -> bytes:
            """读取一个有界日志窗口。"""
            with path.open("rb") as file:
                file.seek(offset)
                return file.read(65536)
        content = await asyncio.to_thread(read)
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        output = decoder.decode(content, final=execution.status != "running" and len(content) < 65536)
        offset += len(content) - len(decoder.getstate()[0])
        elapsed = execution.elapsed_ms if execution.status != "running" else int((utcnow() - execution.created_at).total_seconds() * 1000)
        return {"id": execution_id, "status": execution.status, "elapsed_ms": elapsed,
                "output": output, "offset": offset}


    async def lookup_attachment(
        self, session: AsyncSession, *, user_id: str, conversation_id: str, sha256: str, size: int
    ) -> AttachmentResp | None:
        """先验证会话归属，仅复用当前会话内原件完整且大小一致的附件。"""
        await repo.get_conversation(session, conversation_id, user_id)
        attachment = await repo.find_attachment_by_hash(session, user_id, conversation_id, sha256)
        await session.commit()
        if attachment is None or attachment.size != size:
            return None
        if not await asyncio.to_thread(original_matches, attachment, self._workspace_root):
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
        ext = await asyncio.to_thread(validate_upload, filename, data, sha256)
        attachment = await repo.find_attachment_by_hash(session, user_id, conversation_id, sha256)
        await session.commit()  # 结束读取事务，磁盘操作不占用数据库连接。
        if attachment is not None:
            if not await asyncio.to_thread(original_matches, attachment, self._workspace_root):
                await write_original(attachment, data, self._workspace_root)
            return attachment_response(attachment)

        attachment_id = str(uuid4())
        kind = get_attachment_kind(ext)
        width, height = get_image_size(data) if kind == "image" else (None, None)
        attachment = Attachment(
            id=attachment_id,
            user_id=user_id,
            conversation_id=conversation_id,
            filename=sanitize_filename(filename),
            ext=ext,
            kind=kind,
            mime=guess_mime(filename),
            size=len(data),
            sha256=sha256,
            stored=safe_join(
                self._workspace_root, user_id, conversation_id, "attachments", f"{attachment_id}{ext}"
            )
            .relative_to(self._workspace_root)
            .as_posix(),
            width=width,
            height=height,
        )
        candidate = get_attachment_path(attachment, self._workspace_root)
        try:
            await write_original(attachment, data, self._workspace_root)
            session.add(attachment)
            await session.flush()
            await session.commit()
        except IntegrityError:
            await session.rollback()
            candidate.unlink(missing_ok=True)
            # 并发首传只有唯一约束冲突才可复用；其他完整性错误必须继续向外传播。
            winner = await repo.find_attachment_by_hash(session, user_id, conversation_id, sha256)
            if winner is None:
                raise
            await session.commit()
            if not await asyncio.to_thread(original_matches, winner, self._workspace_root):
                await write_original(winner, data, self._workspace_root)
            attachment = winner
        except BaseException:
            candidate.unlink(missing_ok=True)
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
        path = get_attachment_path(attachment, self._workspace_root)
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
    ) -> tuple[Path, str]:
        """校验会话归属与安全路径后返回成品物理路径与推断的 MIME。"""
        await repo.get_conversation(session, conversation_id, user_id)
        path = resolve_output_file(self._workspace_root, user_id, conversation_id, file_path)
        return path, guess_mime(path.name)
