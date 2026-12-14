"""聊天运行生命周期服务：显式主流程 start_run() → execute_run(run_id) → 收尾事务。"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import time
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from loguru import logger
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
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
from app.core.database import session_scope, utcnow
from app.core.logger import error_reason, log_exception
from app.models import AgentRun, Attachment, Message, RunEvent
from app.repositories import chat as repo
from app.schemas.chat import RegenerateRunReq, RunResp, SendRunReq
from app.services import attachments as attachments_service
from app.services import knowledge as knowledge_service
from app.services import profile as profile_service
from app.services import quota as quota_service
from app.services.inputs import build_user_message
from app.storage.files import InvalidUploadError
from app.storage.knowledge import PersonalKnowledgeHit
from app.storage.workspace import safe_join


CHECKPOINT_INTERVAL = 2.0


class AgentUnavailableError(Exception):
    """主对话模型未配置或不可用异常（映射 HTTP 503）。"""


class ConversationBusyError(Exception):
    """同一会话已有正在执行的对话轮次冲突异常（映射 HTTP 409）。"""


class EmptyQuestionError(Exception):
    """用户提交纯空白提问内容异常（映射 HTTP 400）。"""


class RegenerateUnavailableError(Exception):
    """当前会话不满足最后一轮重新生成前置条件异常（映射 HTTP 400）。"""


@dataclass(frozen=True)
class _LoadedRun:
    """后台运行从数据库加载的只读执行快照，不持有脱离会话的 ORM 实体。"""

    run_id: str
    user_id: str
    conversation_id: str
    user_message_id: int
    user_content: list[dict[str, Any]]
    action: str
    regenerate: bool
    enable_thinking: bool
    input_context: list[dict[str, Any]]
    current_attachments: dict[str, Attachment]
    principal: ChatPrincipal
    memory_path: Path
    memory_before: os.stat_result


def buffer_event(
    pending: list[RunEvent], run_id: str, name: str, data: dict[str, Any],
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


def _run_status_payload(run: AgentRun, *, title: str | None = None) -> dict[str, Any]:
    """构造用户级状态流单条运行状态事件载荷。"""
    payload: dict[str, Any] = {
        "type": "run_status",
        "conversation_id": run.conversation_id,
        "run_id": run.id,
        "status": run.status,
        "action": run.action,
        "created_at": run.created_at.isoformat(),
        "error": run.error,
    }
    if title is not None:
        payload["title"] = title
    return payload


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


def _push_user_queue(queue: asyncio.Queue[dict[str, Any]], payload: dict[str, Any]) -> None:
    """非阻塞写入用户状态队列，队列满时丢弃最旧一条。"""
    if queue.full():
        try:
            queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
    try:
        queue.put_nowait(payload)
    except asyncio.QueueFull:
        pass


class RunService:
    """集中管理 Chat 运行提交、后台执行、事件游标、取消与收尾事务。"""

    def __init__(self, *, agent: TutorAgent) -> None:
        """保存 Agent 入口、配置及当前进程负责的后台任务表。"""
        self._agent = agent
        self.cfg = agent.cfg
        self._workspace_root = self.cfg.chat_workspace_dir
        self._memory_root = self.cfg.memory_dir
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._run_signals: dict[str, asyncio.Event] = {}
        self._user_streams: dict[str, set[asyncio.Queue[dict[str, Any]]]] = {}
        self._closing = False

    def _notify_run(self, run_id: str) -> None:
        """唤醒等待该运行新事件的所有 SSE 订阅协程。"""
        signal = self._run_signals.pop(run_id, None)
        if signal is not None:
            signal.set()

    def _publish_user_event(self, user_id: str, payload: dict[str, Any]) -> None:
        """向当前用户在线状态订阅队列非阻塞广播运行状态事件。"""
        queues = self._user_streams.get(user_id)
        if not queues:
            return
        for queue in list(queues):
            _push_user_queue(queue, payload)

    async def start(self) -> None:
        """启动时结束遗留运行，不自动重复执行有副作用的命令。"""
        async with session_scope() as session:
            run_ids = (await session.exec(select(AgentRun.id).where(AgentRun.active_key.is_not(None)))).all()
        for run_id in run_ids:
            await self.finish_run(run_id, "interrupted", "服务已重启，请检查工作区和日志后继续。未自动重放命令。")

    async def close(self) -> None:
        """取消并等待应用持有的任务，尚未开始的运行也通过统一入口提交中断状态。"""
        self._closing = True
        tasks = dict(self._tasks)
        for task in tasks.values():
            if not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        for run_id in tasks:
            await self.finish_run(run_id, "interrupted", "服务已关闭；未自动重放命令")
        for queues in list(self._user_streams.values()):
            for queue in list(queues):
                _push_user_queue(queue, {"type": "_close"})

    async def start_run(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
        payload: SendRunReq | RegenerateRunReq,
    ) -> RunResp:
        """校验用户与会话归属、保存本轮提问、登记运行记录并仅传 run_id 启动后台任务。"""
        if self._closing or not self._agent.enabled:
            raise AgentUnavailableError("对话能力未启用")

        # 行锁串行化“检查占用 + 保存提问”，active_key 唯一约束兜底数据库层竞争。
        conversation = await repo.get_conversation(session, conversation_id, user_id, lock=True)
        if await repo.get_active_run(session, conversation_id) is not None:
            raise ConversationBusyError("会话正在运行，请等待本轮结束")
        await quota_service.check_run_quota(session, user_id, cfg=self.cfg)

        regenerate = payload.action == "regenerate"
        if regenerate:
            user_message = await repo.get_last_user_message(session, conversation_id)
            if user_message is None or conversation.input_context is None:
                raise RegenerateUnavailableError("该会话缺少可重新生成的输入快照")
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

        if not regenerate:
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
            action=payload.action,
            enable_thinking=payload.enable_thinking,
        )
        try:
            if not regenerate:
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
        self._publish_user_event(user_id, _run_status_payload(run, title=conversation.title))
        return to_run_resp(run)

    async def execute_run(self, run_id: str) -> None:
        """加载运行、构建输入、调用 Tutor、消费事件与检查点并原子收尾。"""
        started = time.monotonic()
        pending: list[RunEvent] = []
        last_flush = started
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
            # 将上下文加载纳入统一异常与取消收尾边界，避免初始化故障永久占用会话。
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
                "对话开始 问题长度={} attachments={} thinking={} regenerate={}",
                len(extract_message_text(loaded.user_content)),
                len(loaded.current_attachments),
                loaded.enable_thinking,
                loaded.regenerate,
            )

            if sys.platform == "darwin" and Path("/usr/bin/caffeinate").is_file():
                try:
                    idle_sleep_guard = await asyncio.create_subprocess_exec(
                        "/usr/bin/caffeinate", "-i", "-w", str(os.getpid()),
                    )
                except OSError as exc:
                    run_log.warning("无法启动 caffeinate 防休眠进程，将继续运行：{}", exc)
            last_flush = await self._record_event(
                pending,
                run_id,
                "progress",
                {
                    "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                    "name": "准备上下文与附件", "state": "running", "elapsed_ms": 0,
                },
                last_flush,
                force=True,
            )

            stage, stage_started = "上下文恢复", time.monotonic()
            history = load_messages(loaded.input_context)

            stage, stage_started = "附件准备", time.monotonic()
            current_message = await build_user_message(
                loaded.user_content,
                attachments=loaded.current_attachments,
                workspace_dir=loaded.principal.workspace_dir,
                text_budget=self.cfg.chat.max_extract_chars,
            )
            messages = [*history, current_message]
            last_flush = await self._record_event(
                pending,
                run_id,
                "progress",
                {
                    "type": "progress", "agent": "tutor", "call_id": "prepare", "phase": "prepare",
                    "name": "准备上下文与附件", "state": "completed",
                    "elapsed_ms": int((time.monotonic() - started) * 1000),
                },
                last_flush,
                force=True,
            )

            stage, stage_started = "Agent 执行", time.monotonic()
            prepare_ms = int((stage_started - started) * 1000)
            run_log.info(
                "上下文准备完成 elapsed_ms={} messages={} attachments={}",
                prepare_ms, len(messages), len(loaded.current_attachments),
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
                """在独立短事务中按会话与当前提问边界查询历史已发送附件。"""
                async with session_scope() as session:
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

            # 仅用当前轮附件预热内存缓存；历史附件按需走单次索引点查，纯文本轮次零预加载。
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
                async with session_scope() as session:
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

            async with aclosing(self._agent.stream_run(
                messages,
                principal=loaded.principal,
                enable_thinking=loaded.enable_thinking,
                find_attachments=find_attachments,
                resolve_attachment=resolve_attachment,
                search_personal_knowledge=search_personal_kb,
                checkpoint_interval=None if loaded.regenerate else CHECKPOINT_INTERVAL,
            )) as stream:
                async for item in stream:
                    if isinstance(item, RunOutcome):
                        if outcome is not None:
                            raise RuntimeError("Agent 重复提交了最终结果")
                        outcome = item
                    elif isinstance(item, RunCheckpoint):
                        if not loaded.regenerate:
                            latest_checkpoint = item
                            await self._save_checkpoint(loaded, item)
                    elif isinstance(item, StreamEvent):
                        if item.name == "message":
                            # 在写入挂起点之前按与前端相同的 reset 语义更新已送达正文，防止写库期取消丢失回答。
                            apply_message_event(message_segments, item.data)
                        last_flush = await self._record_event(
                            pending, run_id, item.name, item.data, last_flush,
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
                last_flush = await self._record_event(
                    pending,
                    run_id,
                    "error",
                    {"message": outcome.error, "retryable": outcome.retryable},
                    last_flush,
                    force=True,
                )
            elif outcome.status == STATUS_CANCELLED:
                run_log.info("对话已取消 stage={}；原因：收到显式停止或服务关闭信号", stage)
        except asyncio.CancelledError:
            valid_partial = join_message_segments(message_segments)
            fallback_snapshot = (
                latest_checkpoint.snapshot
                if latest_checkpoint is not None and loaded is not None and not loaded.regenerate
                else None
            )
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
            valid_partial = join_message_segments(message_segments)
            fallback_snapshot = (
                latest_checkpoint.snapshot
                if latest_checkpoint is not None and loaded is not None and not loaded.regenerate
                else None
            )
            outcome = RunOutcome(
                status=STATUS_FAILED,
                partial_text=valid_partial,
                error=err_msg,
                retryable=retryable,
                exception=exc,
                snapshot=fallback_snapshot,
            )
            log_exception(
                exc, "对话执行终止 stage={} elapsed_ms={} stage_ms={}；原因：{}",
                stage, int((time.monotonic() - started) * 1000),
                int((time.monotonic() - stage_started) * 1000), error_reason(exc),
            )
            buffer_event(pending, run_id, "error", {"message": err_msg, "retryable": retryable})
        finally:
            try:
                if not already_closed:
                    final_outcome = outcome or RunOutcome(
                        status=STATUS_FAILED, error="运行异常中断",
                    )
                    if loaded is None:
                        # 尚无完整上下文时仅凭 run_id 原子提交失败/取消/中断终态并唤醒订阅者。
                        status = (
                            "interrupted"
                            if self._closing and final_outcome.status != STATUS_COMPLETED
                            else final_outcome.status
                        )
                        error = (
                            "服务已关闭；未自动重放命令"
                            if status == "interrupted"
                            else ("任务已停止" if status == STATUS_CANCELLED else final_outcome.error)
                        )
                        cleanup = asyncio.create_task(
                            self.finish_run(run_id, status, error, pending)
                        )
                    else:
                        cleanup = asyncio.create_task(
                            self._finalize_run(
                                loaded,
                                final_outcome,
                                pending=pending,
                                started=started,
                                prepare_ms=prepare_ms,
                                run_log=run_log,
                            )
                        )
                    while not cleanup.done():
                        try:
                            await asyncio.shield(cleanup)
                        except asyncio.CancelledError:
                            continue
            finally:
                if idle_sleep_guard is not None and idle_sleep_guard.returncode is None:
                    idle_sleep_guard.terminate()
                    await idle_sleep_guard.wait()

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
            status_payload = _run_status_payload(run)

        # 在独立短事务中准备用户画像文件，避免内部提交/回滚破坏 AgentRun 行锁与状态。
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
        self._publish_user_event(principal.user_id, status_payload)
        return _LoadedRun(
            run_id=run_id,
            user_id=principal.user_id,
            conversation_id=principal.conversation_id,
            user_message_id=user_message_id,
            user_content=user_content,
            action=action,
            regenerate=(action == "regenerate"),
            enable_thinking=enable_thinking,
            input_context=input_context,
            current_attachments=current_attachments,
            principal=principal,
            memory_path=memory_path,
            memory_before=memory_before,
        )

    async def _record_event(
        self,
        pending: list[RunEvent],
        run_id: str,
        name: str,
        data: dict[str, Any],
        last_flush: float,
        *,
        force: bool = False,
    ) -> float:
        """统一缓存与批量持久化流式事件，达到阈值或显式强制时提交并唤醒订阅端。"""
        buffer_event(pending, run_id, name, data)
        now = time.monotonic()
        if force or name in {"progress", "error"} or len(pending) >= 32 or now - last_flush >= 0.1:
            # 使用独立瞬态副本落库，避免写库期间取消回滚导致 pending 仍绑定到已关闭 Session。
            batch = [RunEvent(run_id=e.run_id, name=e.name, data=e.data) for e in pending]
            async with session_scope() as session:
                session.add_all(batch)
            pending.clear()
            self._notify_run(run_id)
            return time.monotonic()
        return last_flush

    async def _save_checkpoint(self, loaded: _LoadedRun, checkpoint: RunCheckpoint) -> None:
        """在短事务中直接落库检查点已定稿快照与文本估值，不重复调用 build_snapshot。"""
        snapshot = checkpoint.snapshot
        async with session_scope() as session:
            current = await repo.get_conversation(
                session, loaded.conversation_id, loaded.user_id, include_snapshots=False,
            )
            current.context_messages = dump_messages(snapshot.messages)
            current.context_tokens = snapshot.tokens
            current.context_breakdown = snapshot.breakdown
            session.add(current)

    async def save_run_result(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
        user_message_id: int,
        regenerate: bool,
        outcome: RunOutcome,
        run_id: str = "",
        message_status: str | None = None,
    ) -> int | None:
        """在收尾事务内原子保存回答、分析分组关联和严格匹配的快照估值；失败重生成保留原答案。"""
        if regenerate and outcome.status != STATUS_COMPLETED:
            return None

        current = await repo.get_conversation(
            session, conversation_id, user_id, include_snapshots=False,
        )
        effective_tokens = current.context_tokens
        effective_breakdown = current.context_breakdown

        if regenerate:
            # 先解除旧运行的回答关联，再原子清理旧答案与旧分析分组。
            await session.exec(
                update(AgentRun)
                .where(
                    AgentRun.conversation_id == conversation_id,
                    AgentRun.assistant_message_id > user_message_id,
                )
                .values(assistant_message_id=None)
            )
            await repo.delete_analyses_after(session, conversation_id, user_message_id)
            await repo.delete_messages_after(session, conversation_id, user_message_id)

        text = (
            extract_message_text(outcome.final_message.content)
            if outcome.final_message is not None and outcome.status == STATUS_COMPLETED
            else outcome.partial_text or outcome.error or "[本轮生成已停止]"
        )
        message_id = await _insert_answer(
            session, conversation_id, message_status or outcome.status, text, outcome.output_tokens or 0,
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
            # 直接消费 build_snapshot 产出的唯一已定稿快照，不再二次归一化或重算。
            current.context_messages = dump_messages(outcome.snapshot.messages)
            effective_tokens = outcome.snapshot.tokens
            effective_breakdown = outcome.snapshot.breakdown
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
        pending: list[RunEvent],
        started: float,
        prepare_ms: int,
        run_log: Any,
    ) -> None:
        """在单一收尾事务中提交回答、分析分组、末尾事件与运行终态，提交成功后才通知前端。"""
        elapsed_ms = int((time.monotonic() - started) * 1000)
        status = "interrupted" if self._closing and outcome.status != STATUS_COMPLETED else outcome.status
        error = "服务已关闭；未自动重放命令" if status == "interrupted" else outcome.error
        if status == STATUS_CANCELLED:
            error = "任务已停止"
        effective_outcome = replace(outcome, error=error)
        finished_payload: dict[str, Any] | None = None

        try:
            async with session_scope() as session:
                run = await session.get(AgentRun, loaded.run_id, with_for_update=True)
                if run is None or run.active_key is None:
                    return
                session.add_all([RunEvent(run_id=e.run_id, name=e.name, data=e.data) for e in pending])
                message_id = await self.save_run_result(
                    session,
                    user_id=loaded.user_id,
                    conversation_id=loaded.conversation_id,
                    user_message_id=loaded.user_message_id,
                    regenerate=loaded.regenerate,
                    outcome=effective_outcome,
                    run_id=loaded.run_id,
                    message_status=status,
                )
                current_conv = await repo.get_conversation(
                    session, loaded.conversation_id, loaded.user_id, include_snapshots=False,
                )
                if message_id and status != "interrupted":
                    session.add(RunEvent(run_id=loaded.run_id, name="done", data={
                        "message_id": message_id,
                        "status": status,
                        "elapsed_ms": elapsed_ms,
                        "thinking_ms": outcome.thinking_ms,
                        "context_tokens": current_conv.context_tokens,
                        "context_window": self.cfg.agent.context.context_window,
                        "context_breakdown": current_conv.context_breakdown,
                        "input_tokens": outcome.input_tokens,
                        "output_tokens": outcome.output_tokens,
                        "total_tokens": outcome.total_tokens,
                        "cached_tokens": outcome.cached_tokens,
                        "model_calls": outcome.model_calls,
                        "peak_concurrency": outcome.peak_concurrency,
                        "tool_calls": list(outcome.tool_calls) or None,
                        "usage_complete": outcome.usage_complete,
                    }))
                run.assistant_message_id = message_id
                run.status, run.error = status, error
                run.active_key, run.finished_at = None, utcnow()
                run.elapsed_ms, run.thinking_ms = elapsed_ms, outcome.thinking_ms
                run.usage = {
                    "input_tokens": outcome.input_tokens,
                    "output_tokens": outcome.output_tokens,
                    "total_tokens": outcome.total_tokens,
                    "cached_tokens": outcome.cached_tokens,
                    "complete": outcome.usage_complete,
                    "model_calls": outcome.model_calls,
                    "model_usage": outcome.model_usage,
                    "request_estimate": {
                        "tokens": outcome.request_tokens,
                        "breakdown": outcome.request_breakdown,
                    },
                }
                session.add(run)
                await quota_service.record_token_usage(
                    session,
                    loaded.user_id,
                    total_tokens=outcome.total_tokens or 0,
                    cached_tokens=outcome.cached_tokens or 0,
                )
                finished_payload = _run_status_payload(run)
            # 最终数据库事务提交成功后再唤醒 SSE 订阅端和用户级状态流。
            self._notify_run(loaded.run_id)
            if finished_payload is not None:
                self._publish_user_event(loaded.user_id, finished_payload)
        except Exception as exc:
            log_exception(exc, "结果保存未完成；原因：{}", error_reason(exc))
            save_error = "保存对话结果失败，请稍后重试"
            await self.finish_run(loaded.run_id, STATUS_FAILED, save_error, [
                *pending,
                RunEvent(
                    run_id=loaded.run_id,
                    name="error",
                    data={"message": save_error, "retryable": False},
                ),
            ])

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
        async with session_scope() as session:
            run = await self._load_owned_run(session, user_id, run_id)
            return to_run_resp(run)

    async def cancel_run(self, user_id: str, run_id: str) -> RunResp:
        """验证归属并等待取消清理（含前台命令回收），已经结束的运行直接返回原有终态。"""
        async with session_scope() as session:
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
        events: list[RunEvent] | None = None,
    ) -> AgentRun | None:
        """原子提交事件与运行终态并唤醒订阅者；不能覆盖已经完成的结果。"""
        finished_payload: dict[str, Any] | None = None
        notify_user_id: str | None = None
        async with session_scope() as session:
            run = await session.get(AgentRun, run_id, with_for_update=True)
            if run is not None and run.active_key is not None:
                session.add_all(events or [])
                # 未进入正常收尾的首次回答仍需在历史中可见。重生成中断时保留原回答。
                if (
                    run.action == "send" and run.user_message_id is not None
                    and run.assistant_message_id is None and status != STATUS_COMPLETED
                ):
                    segments: list[tuple[str | None, str]] = []
                    fragments = await session.exec(
                        select(RunEvent.data)
                        .where(RunEvent.run_id == run_id, RunEvent.name == "message")
                        .order_by(RunEvent.id)
                    )
                    for fragment in fragments:
                        apply_message_event(segments, fragment)
                    run.assistant_message_id = await _insert_answer(
                        session, run.conversation_id, status, join_message_segments(segments),
                    )
                run.status, run.error = status, error
                run.active_key, run.finished_at = None, utcnow()
                session.add(run)
                finished_payload = _run_status_payload(run)
                notify_user_id = run.user_id
        self._notify_run(run_id)
        if finished_payload is not None and notify_user_id is not None:
            self._publish_user_event(notify_user_id, finished_payload)
        return run

    async def events(
        self, run: RunResp | AgentRun, after: int,
    ) -> AsyncGenerator[tuple[int, str, dict[str, Any]], None]:
        """为已验证归属的运行补发游标之后的事件，事件提交后即时唤醒且不影响后台任务。"""
        run_id = run.id
        current_run: AgentRun | None = None
        try:
            while True:
                # 在查库前锁定本轮唤醒信号，避免查询与等待之间漏掉并发写入通知。
                signal = self._run_signals.setdefault(run_id, asyncio.Event())
                async with session_scope() as session:
                    current_run = await session.get(AgentRun, run_id)
                    rows = (await session.exec(select(RunEvent).where(
                        RunEvent.run_id == run_id, RunEvent.id > after,
                    ).order_by(RunEvent.id).limit(100))).all()
                for row in rows:
                    after = row.id
                    yield row.id, row.name, row.data
                if current_run is None:
                    return
                if not rows and current_run.active_key is None:
                    yield after, "end", {
                        "status": current_run.status,
                        "message": current_run.error,
                        "message_id": current_run.assistant_message_id,
                    }
                    return
                if not rows:
                    await signal.wait()
        finally:
            if current_run is None or current_run.active_key is None:
                self._run_signals.pop(run_id, None)

    async def user_run_events(self, user_id: str) -> AsyncGenerator[dict[str, Any], None]:
        """先发送当前用户全部活跃运行快照，再持续推送后续状态变更。"""
        if self._closing:
            return
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=128)
        subscribers = self._user_streams.setdefault(user_id, set())
        subscribers.add(queue)
        try:
            async with session_scope() as session:
                runs = await repo.list_active_runs(session, user_id)
            yield {
                "type": "snapshot",
                "runs": [_run_status_payload(run) for run in runs],
            }
            while not self._closing:
                event = await queue.get()
                if event.get("type") == "_close":
                    return
                yield event
        finally:
            subscribers.discard(queue)
            if not subscribers:
                self._user_streams.pop(user_id, None)
