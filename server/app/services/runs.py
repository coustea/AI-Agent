"""聊天运行生命周期服务：运行提交、后台编排、断点恢复与 MySQL 单事务终态归档。"""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from langchain_core.messages import ToolMessage
from loguru import logger
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.harness.context.messages import (
    dump_messages,
    extract_message_text,
    load_messages,
)
from app.agent.roles.tutor import TutorAgent
from app.agent.runtime.contracts import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    AttachmentQueryResult,
    ChatPrincipal,
    RunCheckpoint,
    RunOutcome,
    StreamEvent,
)
from app.agent.runtime.errors import format_run_error
from app.agent.runtime.stream import apply_message_event, join_message_segments
from app.core.database import readonly_session, session_scope, utcnow
from app.core.logger import error_reason, log_exception
from app.core.redis import delete_checkpoints
from app.models import AgentRun, Attachment, Conversation, Message
from app.repositories import chat as repo
from app.schemas.chat import RegenerateRunReq, ResumeRunReq, RunResp, SendRunReq
from app.services import attachments as attachments_service
from app.services import knowledge as knowledge_service
from app.services import profile as profile_service
from app.services import run_stream
from app.services.inputs import build_user_message
from app.storage.files import InvalidUploadError
from app.storage.personal_kb import PersonalKnowledgeHit
from app.storage.workspace import await_uninterruptible, safe_join


class AgentUnavailableError(Exception):
    """主对话模型未配置或不可用异常（映射 HTTP 503）。"""


class ConversationBusyError(Exception):
    """同一会话已有正在执行的对话轮次冲突异常（映射 HTTP 409）。"""


class EmptyQuestionError(Exception):
    """用户提交纯空白提问内容异常（映射 HTTP 400）。"""


class RegenerateUnavailableError(Exception):
    """当前会话不满足重新生成或断点续跑前置条件异常（映射 HTTP 400）。"""


@dataclass(frozen=True)
class _LoadedRun:
    """后台运行从数据库加载的只读执行快照，不持有脱离会话的 ORM 实体。"""

    run_id: str
    user_id: str
    conversation_id: str
    user_message_id: int
    user_content: list[dict[str, Any]]
    action: str
    enable_thinking: bool
    input_context: list[dict[str, Any]]
    resumable_context: list[dict[str, Any]] | None
    current_attachments: dict[str, Attachment]
    principal: ChatPrincipal
    memory_path: Path
    memory_before: os.stat_result


def to_run_resp(run: AgentRun) -> RunResp:
    """将 AgentRun ORM 实体转换为隐藏内部锁字段的对外响应 DTO。"""
    return RunResp.model_validate(run, from_attributes=True)


async def _insert_answer(
    session: AsyncSession, conversation_id: str, status: str, text: str, tokens: int = 0,
) -> int:
    """写入仅用于展示的助手消息并取得主键，不修改模型上下文。"""
    answer = Message(
        conversation_id=conversation_id,
        role=repo.ROLE_ASSISTANT,
        content=[{"type": "text", "text": text}] if text else [],
        status=status,
        tokens=tokens,
    )
    session.add(answer)
    await session.flush()
    assert answer.id is not None
    return answer.id


def _resolve_terminal_state(closing: bool, outcome: RunOutcome) -> tuple[str, str]:
    """统一收敛运行终态与用户可见错误文案（关闭中非完成运行一律记为 interrupted）。"""
    status = "interrupted" if closing and outcome.status != STATUS_COMPLETED else outcome.status
    if status == "interrupted":
        return status, "服务已关闭；未自动重放命令"
    if status == STATUS_CANCELLED:
        return status, "任务已停止"
    return status, outcome.error


def _fallback_snapshot(
    latest_checkpoint: RunCheckpoint | None, loaded: _LoadedRun | None,
) -> Any:
    """在非重生成且存在检查点时返回兜底上下文快照。"""
    if latest_checkpoint is not None and loaded is not None and loaded.action != "regenerate":
        return latest_checkpoint.snapshot
    return None


class RunService:
    """集中管理 Chat 运行提交、后台执行编排与 MySQL 终态事务。"""

    def __init__(self, *, agent: TutorAgent) -> None:
        """保存 Agent 入口、配置、当前进程任务表及用户态广播器。"""
        self._agent = agent
        self.cfg = agent.cfg
        self._workspace_root = self.cfg.chat_workspace_dir
        self._memory_root = self.cfg.memory_dir
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._broadcaster = run_stream.UserRunBroadcaster()
        self._closing = False

    async def start(self) -> None:
        """启动时结束遗留运行，不自动重复执行有副作用的命令。"""
        async with readonly_session() as session:
            run_ids = (
                await session.exec(select(AgentRun.id).where(col(AgentRun.active_key).is_not(None)))
            ).all()
        for run_id in run_ids:
            await self.finish_run(
                run_id, "interrupted", "服务已重启，请检查工作区和日志后继续。未自动重放命令。",
            )

    async def close(self) -> None:
        """取消并等待应用持有的任务，收尾中断运行并唤醒所有在线用户状态订阅。"""
        self._closing = True
        tasks = dict(self._tasks)
        for task in tasks.values():
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        for run_id in tasks:
            await self.finish_run(run_id, "interrupted", "服务已关闭；未自动重放命令")
        await self._broadcaster.close_all()

    async def start_run(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
        payload: SendRunReq | RegenerateRunReq | ResumeRunReq,
    ) -> RunResp:
        """校验归属与前置条件、保存本轮提问、登记运行记录并仅传 run_id 启动后台任务。"""
        if self._closing or not self._agent.enabled:
            raise AgentUnavailableError("对话能力未启用")

        # 行锁串行化“检查占用 + 保存提问”，active_key 唯一约束兜底数据库层竞争。
        conversation = await repo.get_conversation(session, conversation_id, user_id, lock=True)
        if await repo.get_active_run(session, conversation_id) is not None:
            raise ConversationBusyError("会话正在运行，请等待本轮结束")

        action = payload.action
        reuse_last = action in {"regenerate", "resume"}
        if reuse_last:
            user_message = await repo.get_last_user_message(session, conversation_id)
            if user_message is None or conversation.input_context is None:
                raise RegenerateUnavailableError(
                    "该会话缺少可重新生成的输入快照"
                    if action == "regenerate"
                    else "该会话缺少可继续执行的提问记录"
                )
            if action == "resume" and user_message.id is not None:
                last_answer = await repo.get_last_assistant_after(
                    session, conversation_id, user_message.id,
                )
                if last_answer is not None and last_answer.status == STATUS_COMPLETED:
                    raise RegenerateUnavailableError("该轮对话已完成，请使用重新生成")
            content = user_message.content
        else:
            content = [block.model_dump() for block in payload.content]

        attachment_ids = repo.extract_attachment_ids(content)
        question = extract_message_text(content)
        if not question.strip() and not attachment_ids:
            raise EmptyQuestionError("问题内容或附件至少提供一项")
        if len(attachment_ids) > self.cfg.chat.max_attachments_per_message:
            raise InvalidUploadError(
                f"单条消息最多附带 {self.cfg.chat.max_attachments_per_message} 个附件"
            )

        attachments = await repo.find_attachments(session, conversation_id, attachment_ids)
        if len(attachments) != len(attachment_ids):
            raise repo.AttachmentNotFoundError("附件不存在或不属于当前会话")
        by_id = {attachment.id: attachment for attachment in attachments}

        if not reuse_last:
            content = [
                {
                    "type": "image" if by_id[block["attachment_id"]].kind == "image" else "file",
                    "attachment_id": block["attachment_id"],
                }
                if block["type"] in {"image", "file"} else block
                for block in content
            ]

        run = AgentRun(
            user_id=user_id,
            conversation_id=conversation_id,
            active_key=conversation_id,
            action=action,
            enable_thinking=payload.enable_thinking,
        )
        try:
            if not reuse_last:
                first_turn = await repo.get_last_user_message(session, conversation_id) is None
                auto_title = (
                    (re.sub(r"\s+", " ", question).strip() or attachments[0].filename)[:20]
                    if first_turn and conversation.title == "新会话" else None
                )
                user_message = await repo.save_user_turn(
                    session,
                    conversation,
                    content=content,
                    auto_title=auto_title,
                    attachments_by_id=by_id,
                )
            run.user_message_id = user_message.id
            session.add(run)
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            if await repo.get_active_run(session, conversation_id) is None:
                raise
            raise ConversationBusyError("会话正在运行，请等待本轮结束") from exc

        if action == "send":
            # 新提问开启后立即清除上一轮遗留的 Redis 工作记忆断点，避免被后续误读。
            await delete_checkpoints([conversation_id])

        if self._closing:
            await self.finish_run(run.id, "interrupted", "服务已关闭；未自动重放命令")
            raise AgentUnavailableError("服务正在关闭")

        with logger.contextualize(
            user_id=user_id, conversation_id=conversation_id, run_id=run.id,
        ):
            # 后台仅传 run_id，杜绝跨请求传递脱离 Session 的 ORM 实例。
            task = asyncio.create_task(self.execute_run(run.id), name=f"agent-run:{run.id}")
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
        await self._broadcaster.publish(
            user_id, run_stream.run_status_payload(run, title=conversation.title),
        )
        return to_run_resp(run)

    async def execute_run(self, run_id: str) -> None:
        """加载运行、按需从 Redis/MySQL 断点恢复、流式直推 Redis 并原子归档终态。"""
        started = time.monotonic()
        seq = 0
        timeline: list[dict[str, Any]] = []
        prepare_ms = 0
        stage, stage_started = "加载运行", started
        loaded: _LoadedRun | None = None
        already_closed = False
        outcome: RunOutcome | None = None
        message_segments: list[tuple[str | None, str]] = []
        latest_checkpoint: RunCheckpoint | None = None
        idle_sleep_guard: asyncio.subprocess.Process | None = None
        run_log = logger.bind(run_id=run_id)

        try:
            loaded = await self._load_run_context(run_id)
            if loaded is None:
                already_closed = True
                return

            run_log = logger.bind(
                user_id=loaded.user_id,
                conversation_id=loaded.conversation_id,
                run_id=run_id,
            )
            run_log.info(
                "对话开始 action={} 问题长度={} attachments={} thinking={}",
                loaded.action,
                len(extract_message_text(loaded.user_content)),
                len(loaded.current_attachments),
                loaded.enable_thinking,
            )

            if sys.platform == "darwin" and Path("/usr/bin/caffeinate").is_file():
                try:
                    idle_sleep_guard = await asyncio.create_subprocess_exec(
                        "/usr/bin/caffeinate", "-i", "-w", str(os.getpid()),
                    )
                except OSError as exc:
                    run_log.warning("无法启动 caffeinate 防休眠进程，将继续运行：{}", exc)

            seq = await run_stream.push_event(
                run_id,
                seq,
                "progress",
                {
                    "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                    "name": "准备上下文与附件", "state": "running", "elapsed_ms": 0,
                },
                timeline,
            )

            stage, stage_started = "上下文恢复", time.monotonic()
            messages, resumed_from = await self._prepare_initial_messages(loaded)
            prepare_detail = ""
            if resumed_from is not None:
                tool_count = sum(1 for msg in messages if isinstance(msg, ToolMessage))
                prepare_detail = f"已从断点恢复，继续执行（保留前序 {tool_count} 次工具结果）"
                run_log.info(
                    "对话断点恢复 source={} messages={} tool_results={}",
                    resumed_from, len(messages), tool_count,
                )

            seq = await run_stream.push_event(
                run_id,
                seq,
                "progress",
                {
                    "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                    "name": "准备上下文与附件", "state": "completed",
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                    **({"detail": prepare_detail} if prepare_detail else {}),
                },
                timeline,
            )

            stage, stage_started = "Agent 执行", time.monotonic()
            prepare_ms = int((stage_started - started) * 1000)
            run_log.info(
                "上下文准备完成 elapsed_ms={} messages={} attachments={} resumed={}",
                prepare_ms, len(messages), len(loaded.current_attachments), resumed_from or "none",
            )

            async def find_attachments(
                *,
                query: str = "",
                kind: str = "all",
                attachment_id: str = "",
                position: int | None = None,
                message_position: int | None = None,
                include_analyses: bool = False,
                limit: int = 10,
                analyses_limit: int = 5,
            ) -> AttachmentQueryResult:
                """在独立只读短会话中按会话与当前提问边界查询历史已发送附件。"""
                async with readonly_session() as session:
                    return await attachments_service.query_conversation_attachments(
                        session,
                        user_id=loaded.user_id,
                        conversation_id=loaded.conversation_id,
                        max_user_message_id=loaded.user_message_id,
                        query=query,
                        kind=kind,
                        attachment_id=attachment_id,
                        position=position,
                        message_position=message_position,
                        include_analyses=include_analyses,
                        limit=limit,
                        analyses_limit=analyses_limit,
                    )

            resolve_cache: dict[str, str | None] = {}
            for att in loaded.current_attachments.values():
                resolve_cache[att.id] = att.id
                resolve_cache[att.stored] = att.id
                if att.extracted_path:
                    resolve_cache[att.extracted_path] = att.id

            async def resolve_attachment(ref_or_id: str) -> str | None:
                """按需校验 ID、原件路径或提取全文路径是否属于截至本轮已发送的附件。"""
                key = ref_or_id.strip().lstrip("/")
                if not key:
                    return None
                if key in resolve_cache:
                    return resolve_cache[key]
                async with readonly_session() as session:
                    matched = await repo.resolve_sent_attachment_id(
                        session, loaded.conversation_id, loaded.user_message_id, key,
                    )
                resolve_cache[key] = matched
                return matched

            async def search_personal_kb(
                *,
                query: str,
                collection_id: str = "",
                limit: int = 4,
            ) -> list[PersonalKnowledgeHit]:
                """在当前用户专属个人知识库混合索引中执行跨会话检索。"""
                return await knowledge_service.search_personal_knowledge(
                    user_id=loaded.user_id,
                    query=query,
                    collection_id=collection_id,
                    limit=limit,
                    cfg=self.cfg,
                )

            enable_checkpoint = loaded.action != "regenerate"
            async with aclosing(self._agent.stream_run(
                messages,
                principal=loaded.principal,
                enable_thinking=loaded.enable_thinking,
                find_attachments=find_attachments,
                resolve_attachment=resolve_attachment,
                search_personal_knowledge=search_personal_kb,
                enable_checkpoint=enable_checkpoint,
            )) as stream:
                async for item in stream:
                    if isinstance(item, RunOutcome):
                        if outcome is not None:
                            raise RuntimeError("Agent 重复提交了最终结果")
                        outcome = item
                    elif isinstance(item, RunCheckpoint):
                        if enable_checkpoint:
                            latest_checkpoint = item
                            await run_stream.save_checkpoint(
                                loaded.conversation_id,
                                loaded.user_message_id,
                                item.snapshot,
                                ttl_seconds=self.cfg.redis.checkpoint_ttl_seconds,
                            )
                    elif isinstance(item, StreamEvent):
                        if item.name == "message":
                            apply_message_event(message_segments, item.data)
                        seq = await run_stream.push_event(
                            run_id, seq, item.name, item.data, timeline,
                        )

            if outcome is None:
                outcome = RunOutcome(status=STATUS_FAILED, error="Agent 未返回运行结果")
            elif outcome.status == STATUS_FAILED:
                if outcome.exception is not None:
                    log_exception(
                        outcome.exception,
                        "对话执行终止 stage={} elapsed_ms={} stage_ms={}；原因：{}",
                        stage,
                        int((time.monotonic() - started) * 1000),
                        int((time.monotonic() - stage_started) * 1000),
                        error_reason(outcome.exception),
                    )
                seq = await run_stream.push_event(
                    run_id,
                    seq,
                    "error",
                    {"message": outcome.error, "retryable": outcome.retryable},
                    timeline,
                )
            elif outcome.status == STATUS_CANCELLED:
                run_log.info("对话已取消 stage={}；原因：收到显式停止或服务关闭信号", stage)
        except asyncio.CancelledError:
            valid_partial = join_message_segments(message_segments)
            fallback_snapshot = _fallback_snapshot(latest_checkpoint, loaded)
            outcome = (
                replace(
                    outcome,
                    status=STATUS_CANCELLED,
                    error="任务已停止",
                    partial_text=outcome.partial_text or valid_partial,
                    snapshot=outcome.snapshot or fallback_snapshot,
                )
                if outcome is not None
                else RunOutcome(
                    status=STATUS_CANCELLED,
                    partial_text=valid_partial,
                    error="任务已停止",
                    snapshot=fallback_snapshot,
                )
            )
            run_log.info("对话已取消 stage={}；原因：收到显式停止或服务关闭信号", stage)
        except Exception as exc:
            err_msg, retryable = format_run_error(exc)
            outcome = RunOutcome(
                status=STATUS_FAILED,
                partial_text=join_message_segments(message_segments),
                error=err_msg,
                retryable=retryable,
                exception=exc,
                snapshot=_fallback_snapshot(latest_checkpoint, loaded),
            )
            log_exception(
                exc, "对话执行终止 stage={} elapsed_ms={} stage_ms={}；原因：{}",
                stage, int((time.monotonic() - started) * 1000),
                int((time.monotonic() - stage_started) * 1000), error_reason(exc),
            )
            with contextlib.suppress(Exception):
                seq = await run_stream.push_event(
                    run_id,
                    seq,
                    "error",
                    {"message": err_msg, "retryable": retryable},
                    timeline,
                )
        finally:
            try:
                if not already_closed:
                    final_outcome = outcome or RunOutcome(
                        status=STATUS_FAILED, error="运行异常中断",
                    )
                    if loaded is None:
                        status, error = _resolve_terminal_state(self._closing, final_outcome)
                        cleanup = asyncio.create_task(
                            self.finish_run(run_id, status, error)
                        )
                    else:
                        cleanup = asyncio.create_task(
                            self._finalize_run(
                                loaded,
                                final_outcome,
                                seq=seq,
                                timeline=timeline,
                                started=started,
                                prepare_ms=prepare_ms,
                                run_log=run_log,
                            )
                        )
                    with contextlib.suppress(asyncio.CancelledError):
                        await await_uninterruptible(cleanup)
            finally:
                if idle_sleep_guard is not None and idle_sleep_guard.returncode is None:
                    idle_sleep_guard.terminate()
                    await idle_sleep_guard.wait()

    async def _prepare_initial_messages(
        self, loaded: _LoadedRun,
    ) -> tuple[list[Any], str | None]:
        """构建图初始消息：resume 时优先从 Redis 热断点恢复，其次回退 MySQL 终态断点。"""
        if loaded.action == "resume":
            checkpoint_data = await run_stream.load_checkpoint(
                loaded.conversation_id, loaded.user_message_id,
            )
            if checkpoint_data is not None:
                restored = load_messages(checkpoint_data["messages"])
                if restored:
                    return restored, "redis"
            if loaded.resumable_context:
                restored = load_messages(loaded.resumable_context)
                if restored:
                    return restored, "mysql"

        history = load_messages(loaded.input_context)
        current_message = await build_user_message(
            loaded.user_content,
            attachments=loaded.current_attachments,
            workspace_dir=loaded.principal.workspace_dir,
            text_budget=self.cfg.chat.max_extract_chars,
        )
        return [*history, current_message], None

    async def _load_run_context(self, run_id: str) -> _LoadedRun | None:
        """在短事务中切换为 running 并仅加载本轮提问、当前附件与画像路径（不扫描历史附件）。"""
        async with session_scope() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            if run is None or run.active_key is None or run.user_message_id is None:
                return None
            run.status = "running"
            session.add(run)

            conversation = await repo.get_conversation(session, run.conversation_id, run.user_id)
            user_message = await session.get(Message, run.user_message_id)
            if user_message is None:
                raise ValueError("运行关联的用户提问不存在")

            attachment_ids = repo.extract_attachment_ids(user_message.content)
            current_attachments = {
                attachment.id: attachment
                for attachment in await repo.find_attachments(session, run.conversation_id, attachment_ids)
            } if attachment_ids else {}
            user_id = run.user_id
            conversation_id = run.conversation_id
            user_message_id = user_message.id
            user_content = list(user_message.content)
            action = run.action
            enable_thinking = run.enable_thinking
            input_context = list(conversation.input_context or [])
            resumable_context = (
                list(conversation.context_messages)
                if (
                    action == "resume"
                    and conversation.checkpoint_user_message_id == user_message_id
                    and conversation.context_messages
                )
                else None
            )
            status_payload = run_stream.run_status_payload(run)

        async with session_scope() as mem_session:
            memory_path = await profile_service.ensure_memory(
                mem_session, user_id, self._memory_root,
            )
        memory_before = await asyncio.to_thread(memory_path.stat)
        principal = ChatPrincipal(
            user_id,
            conversation_id,
            safe_join(self._workspace_root, user_id, conversation_id),
            memory_path.parent,
        )
        await self._broadcaster.publish(principal.user_id, status_payload)
        return _LoadedRun(
            run_id=run_id,
            user_id=principal.user_id,
            conversation_id=principal.conversation_id,
            user_message_id=user_message_id,
            user_content=user_content,
            action=action,
            enable_thinking=enable_thinking,
            input_context=input_context,
            resumable_context=resumable_context,
            current_attachments=current_attachments,
            principal=principal,
            memory_path=memory_path,
            memory_before=memory_before,
        )

    async def _replace_previous_answer(
        self,
        session: AsyncSession,
        conversation_id: str,
        user_message_id: int,
    ) -> None:
        """解除旧运行的回答关联，并原子清理同轮旧助手消息与旧附件分析分组。"""
        await session.exec(
            update(AgentRun)
            .where(
                AgentRun.conversation_id == conversation_id,
                col(AgentRun.assistant_message_id) > user_message_id,
            )
            .values(assistant_message_id=None)
        )
        await repo.delete_analyses_after(session, conversation_id, user_message_id)
        await repo.delete_messages_after(session, conversation_id, user_message_id)

    async def save_run_result(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
        user_message_id: int,
        action: str,
        outcome: RunOutcome,
        run_id: str = "",
        message_status: str | None = None,
    ) -> int | None:
        """在收尾事务内原子保存回答、分析分组关联与终态上下文快照；失败重生成保留原答案。"""
        effective_status = message_status or outcome.status
        if action == "regenerate" and outcome.status != STATUS_COMPLETED:
            return None

        current = await repo.get_conversation(
            session, conversation_id, user_id, include_snapshots=False,
        )
        effective_tokens = current.context_tokens
        effective_breakdown = current.context_breakdown

        if action in {"regenerate", "resume"}:
            await self._replace_previous_answer(session, conversation_id, user_message_id)

        text = (
            extract_message_text(outcome.final_message.content)
            if outcome.final_message is not None and outcome.status == STATUS_COMPLETED
            else outcome.partial_text or outcome.error or "[本轮生成已停止]"
        )
        message_id = await _insert_answer(
            session, conversation_id, effective_status, text, outcome.output_tokens or 0,
        )

        if outcome.status == STATUS_COMPLETED and outcome.analyses and run_id:
            candidate_ids = [
                aid
                for draft in outcome.analyses
                for aid in draft.attachment_ids
            ]
            allowed_ids = await repo.filter_sent_attachment_ids(
                session, conversation_id, user_message_id, candidate_ids,
            )
            await attachments_service.save_attachment_analyses(
                session,
                conversation_id=conversation_id,
                user_message_id=user_message_id,
                assistant_message_id=message_id,
                run_id=run_id,
                drafts=outcome.analyses,
                allowed_attachment_ids=frozenset(allowed_ids),
            )

        current.updated_at = utcnow()
        if outcome.snapshot is not None:
            current.context_messages = dump_messages(outcome.snapshot.messages)
            effective_tokens = outcome.snapshot.tokens
            effective_breakdown = outcome.snapshot.breakdown
            current.checkpoint_user_message_id = (
                None if effective_status == STATUS_COMPLETED else user_message_id
            )
        elif effective_status == STATUS_COMPLETED:
            current.checkpoint_user_message_id = None
        current.context_tokens = effective_tokens
        current.context_breakdown = effective_breakdown
        session.add(current)
        await session.flush()
        return message_id

    async def _finalize_run(
        self,
        loaded: _LoadedRun,
        outcome: RunOutcome,
        *,
        seq: int,
        timeline: list[dict[str, Any]],
        started: float,
        prepare_ms: int,
        run_log: Any,
    ) -> None:
        """在单一 MySQL 事务中归档终态与紧凑时间线，提交后再经 Redis 管道通知前端。"""
        elapsed_ms = int((time.monotonic() - started) * 1000)
        status, error = _resolve_terminal_state(self._closing, outcome)
        # 取消会先关闭图流，内部最后一条压缩终态可能未被消费；收尾时补齐可回放状态。
        compaction_events = run_stream.close_compactions(timeline, status)
        effective_outcome = replace(outcome, error=error)
        finished_payload: dict[str, Any] | None = None
        done_payload: dict[str, Any] | None = None
        message_id: int | None = None

        try:
            async with session_scope() as session:
                run = await session.get(AgentRun, loaded.run_id, with_for_update=True)
                if run is None or run.active_key is None:
                    return
                message_id = await self.save_run_result(
                    session,
                    user_id=loaded.user_id,
                    conversation_id=loaded.conversation_id,
                    user_message_id=loaded.user_message_id,
                    action=loaded.action,
                    outcome=effective_outcome,
                    run_id=loaded.run_id,
                    message_status=status,
                )
                run_usage = {
                    "input_tokens": outcome.input_tokens,
                    "output_tokens": outcome.output_tokens,
                    "total_tokens": outcome.total_tokens,
                    "cached_tokens": outcome.cached_tokens,
                    "complete": outcome.usage_complete,
                    "model_calls": outcome.model_calls,
                    "peak_concurrency": outcome.peak_concurrency,
                    "model_usage": outcome.model_usage,
                    "request_estimate": {
                        "tokens": outcome.request_tokens,
                        "breakdown": outcome.request_breakdown,
                    },
                }
                if message_id and status != "interrupted":
                    if outcome.snapshot is not None:
                        context_tokens = outcome.snapshot.tokens
                        context_breakdown = outcome.snapshot.breakdown
                    else:
                        current_conv = await session.get(Conversation, loaded.conversation_id)
                        context_tokens = current_conv.context_tokens if current_conv is not None else 0
                        context_breakdown = current_conv.context_breakdown if current_conv is not None else None
                    done_payload = run_stream.build_done_event(
                        message_id=message_id,
                        status=status,
                        elapsed_ms=elapsed_ms,
                        thinking_ms=outcome.thinking_ms,
                        context_tokens=context_tokens,
                        context_window=self.cfg.agent.context.context_window,
                        context_breakdown=context_breakdown,
                        usage=run_usage,
                        tool_calls=list(outcome.tool_calls),
                    )
                run.assistant_message_id = message_id
                run.timeline = timeline
                run.status, run.error = status, error
                run.active_key, run.finished_at = None, utcnow()
                run.elapsed_ms, run.thinking_ms = elapsed_ms, outcome.thinking_ms
                run.usage = run_usage
                session.add(run)
                finished_payload = run_stream.run_status_payload(run)

            await run_stream.finalize_stream(
                loaded.run_id,
                seq,
                status=status,
                error=error,
                message_id=message_id,
                conversation_id=loaded.conversation_id,
                user_id=loaded.user_id,
                event_ttl=self.cfg.redis.event_ttl_seconds,
                done_payload=done_payload,
                extra_events=compaction_events,
                finished_payload=finished_payload,
                clear_checkpoint=(status == STATUS_COMPLETED),
            )
        except Exception as exc:
            log_exception(exc, "结果保存未完成；原因：{}", error_reason(exc))
            save_error = "保存对话结果失败，请稍后重试"
            await self.finish_run(
                loaded.run_id,
                STATUS_FAILED,
                save_error,
                [("error", {"message": save_error, "retryable": False})],
            )

        try:
            current_stat = await asyncio.to_thread(loaded.memory_path.stat)
            if (current_stat.st_ino, current_stat.st_mtime_ns, current_stat.st_size) != (
                loaded.memory_before.st_ino,
                loaded.memory_before.st_mtime_ns,
                loaded.memory_before.st_size,
            ):
                async with session_scope() as session:
                    await profile_service.sync_memory_from_disk(
                        session, loaded.user_id, self._memory_root,
                    )
        except Exception as exc:
            log_exception(
                exc, "画像同步未完成，已提交的对话结果保留；原因：{}",
                error_reason(exc), level="WARNING",
            )
        run_log.info(
            "对话结束 status={} elapsed_ms={} prepare_ms={} model_calls={} tool_calls={} "
            "peak_concurrency={} tokens={}/{}/{} cached={} analyses={}",
            status, elapsed_ms, prepare_ms, outcome.model_calls, len(outcome.tool_calls),
            outcome.peak_concurrency, outcome.input_tokens, outcome.output_tokens,
            outcome.total_tokens, outcome.cached_tokens, len(outcome.analyses),
        )

    async def _load_owned_run(
        self,
        session: AsyncSession,
        user_id: str,
        run_id: str,
    ) -> AgentRun:
        """校验运行归属与会话访问权限并返回 AgentRun 记录。"""
        run = await session.get(AgentRun, run_id)
        if run is None or run.user_id != user_id:
            raise repo.ConversationNotFoundError("运行不存在")
        await repo.assert_conversation_access(session, run.conversation_id, user_id)
        return run

    async def get_run(self, user_id: str, run_id: str) -> RunResp:
        """只允许读取当前用户未删除会话的运行。"""
        async with readonly_session() as session:
            run = await self._load_owned_run(session, user_id, run_id)
            return to_run_resp(run)

    async def cancel_run(self, user_id: str, run_id: str) -> RunResp:
        """验证归属并等待取消清理（含前台命令回收），已经结束的运行直接返回原有终态。"""
        async with readonly_session() as session:
            run = await self._load_owned_run(session, user_id, run_id)
            if run.active_key is None:
                return to_run_resp(run)
        task = self._tasks.get(run_id)
        if task is not None:
            if not task.done() and not task.cancelling():
                task.cancel()
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
        finished = await self.finish_run(run_id, STATUS_CANCELLED, "任务已停止")
        if finished is None:
            raise repo.ConversationNotFoundError("运行不存在")
        return to_run_resp(finished)

    async def finish_run(
        self,
        run_id: str,
        status: str,
        error: str = "",
        extra_events: list[tuple[str, dict[str, Any]]] | None = None,
    ) -> AgentRun | None:
        """兜底提交运行终态：从 Redis Stream 回收正文与时间线、同步回写热断点并追加 end 帧。"""
        finished_payload: dict[str, Any] | None = None
        notify_user_id: str | None = None
        final_message_id: int | None = None
        conv_id: str | None = None
        last_seq = 0
        should_emit_end = False

        async with session_scope() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            if run is not None and run.active_key is not None:
                should_emit_end = True
                last_seq, segments, recovered_timeline = await run_stream.recover_stream(run_id)
                if (
                    run.action in {"send", "resume"}
                    and run.user_message_id is not None
                    and run.assistant_message_id is None
                    and status != STATUS_COMPLETED
                ):
                    ckpt = await run_stream.load_checkpoint(run.conversation_id, run.user_message_id)
                    if run.action == "resume":
                        await self._replace_previous_answer(
                            session, run.conversation_id, run.user_message_id,
                        )
                    run.assistant_message_id = await _insert_answer(
                        session, run.conversation_id, status, join_message_segments(segments),
                    )
                    if ckpt is not None:
                        conv = await session.get(Conversation, run.conversation_id)
                        if conv is not None:
                            conv.context_messages = ckpt["messages"]
                            conv.context_tokens = int(ckpt.get("tokens") or conv.context_tokens)
                            conv.context_breakdown = ckpt.get("breakdown") or conv.context_breakdown
                            conv.checkpoint_user_message_id = run.user_message_id
                            conv.updated_at = utcnow()
                            session.add(conv)
                if recovered_timeline and not run.timeline:
                    run.timeline = recovered_timeline
                extra_events = [*(extra_events or []), *run_stream.close_compactions(run.timeline, status)]
                run.status, run.error = status, error
                run.active_key, run.finished_at = None, utcnow()
                session.add(run)
                finished_payload = run_stream.run_status_payload(run)
                notify_user_id = run.user_id
                conv_id = run.conversation_id
                final_message_id = run.assistant_message_id

        if should_emit_end:
            try:
                await run_stream.finalize_stream(
                    run_id,
                    last_seq,
                    status=status,
                    error=error,
                    message_id=final_message_id,
                    conversation_id=conv_id,
                    user_id=notify_user_id,
                    event_ttl=self.cfg.redis.event_ttl_seconds,
                    extra_events=extra_events,
                    finished_payload=finished_payload,
                )
            except Exception as exc:
                logger.warning("兜底收尾写入 Redis 失败 run_id={}；原因：{}", run_id, error_reason(exc))
        return run

    def events(
        self, run: RunResp | AgentRun, after: int,
    ) -> AsyncGenerator[tuple[int, str, dict[str, Any]], None]:
        """订阅 Redis Stream 实时事件流；热流过期后自动从 MySQL timeline 冷回放。"""
        return run_stream.stream_run_events(
            run, after, context_window=self.cfg.agent.context.context_window,
        )

    def user_run_events(self, user_id: str) -> AsyncGenerator[dict[str, Any], None]:
        """先发送当前用户全部活跃运行快照，再经 Redis Pub/Sub 持续推送后续状态变更。"""
        return self._broadcaster.subscribe(
            user_id, is_closing=lambda: self._closing,
        )
