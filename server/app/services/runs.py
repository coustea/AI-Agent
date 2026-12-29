"""运行服务：唯一编排提交、TutorAgent 执行、消息落盘与终态归档。"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator
from typing import Any

from loguru import logger
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.execution.contracts import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    ChatPrincipal,
    LiveEvent,
    PersistMessage,
    RunResult,
)
from app.agent.execution.errors import ContextCapacityError
from app.agent.llm import ModelError
from app.agent.roles.tutor import TutorAgent
from app.chat_records import ROLE_USER, referenced_attachment_ids
from app.core.cancellation import await_uninterruptible
from app.core.database import readonly_session, session_scope, utcnow
from app.core.logger import error_reason, log_exception
from app.models import AgentRun
from app.repositories import conversation as conversation_repo
from app.repositories import messages as message_repo
from app.repositories import runs as run_repo
from app.schemas.chat import (
    ConversationContextResp,
    RegenerateRunReq,
    ResumeRunReq,
    RunResp,
    SendRunReq,
)
from app.services import conversation as conversation_service
from app.services import learner_profile as learner_profile_service
from app.services import messages as message_service
from app.services.run_events import RunEventBus, RunStreamEvent, end_payload
from app.storage.workspace import safe_join


class RunConflictError(Exception):
    """同一轮次已经存在活动运行。"""


class RegenerateUnavailableError(Exception):
    """会话缺少可重新生成或继续执行的目标轮次。"""


def _content_blocks(payload: SendRunReq) -> list[dict[str, Any]]:
    """把请求内容块转换为直接落库的规范内容块。"""
    blocks: list[dict[str, Any]] = []
    for block in payload.content:
        if block.type == "text":
            blocks.append({"type": "text", "text": block.text})
        else:
            blocks.append({"type": block.type, "attachment_id": block.attachment_id})
    return blocks


class RunService:
    """Chat 运行的唯一编排者；不直接执行 SQL，不把业务逻辑放入实时传输层。"""

    def __init__(
        self,
        *,
        agent: TutorAgent,
        profile_updater: learner_profile_service.LearnerProfileUpdater | None = None,
        events: RunEventBus | None = None,
    ) -> None:
        """保存 Agent、画像更新入口与事件传输钩子，不持有跨请求数据库会话。"""
        self._agent = agent
        self.cfg = agent.cfg
        self._profile_updater = profile_updater
        self._events = events or RunEventBus()
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closing = False

    async def start(self) -> None:
        """服务启动时结束上次进程遗留的未完成运行，不自动重放工具命令。"""
        async with session_scope() as session:
            count = await run_repo.mark_orphaned_runs_interrupted(session)
        if count:
            logger.warning("启动清理孤儿运行 count={}", count)

    async def close(self) -> None:
        """取消后台运行并关闭实时订阅。"""
        self._closing = True
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._profile_updater is not None:
            await self._profile_updater.close()
        self._events.close()

    async def start_run(
        self,
        *,
        user_id: str,
        conversation_id: str,
        payload: SendRunReq | RegenerateRunReq | ResumeRunReq,
    ) -> RunResp:
        """建立一轮运行并启动后台执行，立即返回可查询的运行状态。"""
        if not self._agent.enabled:
            raise ModelError("对话能力未启用")
        if self._closing:
            raise ModelError("服务正在关闭")
        async with session_scope() as session:
            conversation = await conversation_repo.get_conversation(
                session, conversation_id, user_id,
            )
            now = utcnow()
            if isinstance(payload, SendRunReq):
                blocks = _content_blocks(payload)
                turn, attachments = await message_service.prepare_send_turn(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    content_blocks=blocks,
                )
                assert turn.id is not None
                run = await run_repo.create_run(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    turn_id=turn.id,
                    action="send",
                )
                await message_service.append_message(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    turn_id=turn.id,
                    run_id=run.id,
                    role=ROLE_USER,
                    content_blocks=blocks,
                )
                attachment_ids = referenced_attachment_ids(blocks)
                conversation_service.seed_initial_title(
                    conversation,
                    blocks,
                    [attachments[aid].filename for aid in attachment_ids if aid in attachments],
                )
            else:
                turn = await message_repo.get_turn(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    turn_id=payload.turn_id,
                )
                assert turn.id is not None
                if not await message_repo.has_user_message(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    turn_id=turn.id,
                ):
                    raise RegenerateUnavailableError("该轮次缺少可继续执行的提问记录")
                if await run_repo.has_active_run_for_turn(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    turn_id=turn.id,
                ):
                    raise RunConflictError("该轮次正在运行")
                if isinstance(payload, RegenerateRunReq):
                    await message_repo.delete_generated_messages(
                        session,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        turn_id=turn.id,
                    )
                    action = "regenerate"
                else:
                    last_answer = await message_repo.latest_assistant_in_turn(
                        session,
                        user_id=user_id,
                        conversation_id=conversation_id,
                        turn_id=turn.id,
                    )
                    if last_answer is not None and last_answer.status == "completed":
                        raise RegenerateUnavailableError("该轮对话已完成，请使用重新生成")
                    action = "resume"
                run = await run_repo.create_run(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    turn_id=turn.id,
                    action=action,
                )
            conversation.updated_at = now
        # 先登记运行通道再广播状态和启动任务，保证任何拿到 run_id 的订阅都能重放实时事件。
        self._events.open_run(run.id)
        self._events.status(run)
        with logger.contextualize(
            user_id=user_id, conversation_id=conversation_id, run_id=run.id,
        ):
            task = asyncio.create_task(
                self._execute(run.id, reasoning=payload.reasoning),
                name=f"agent-run:{run.id}",
            )
        self._tasks[run.id] = task

        def release(finished: asyncio.Task[None]) -> None:
            """任务结束后移除登记并记录未被移交的异常。"""
            self._tasks.pop(run.id, None)
            if not finished.cancelled() and (error := finished.exception()) is not None:
                log_exception(
                    error, "运行收尾失败；原因：{}", error_reason(error),
                    user_id=user_id, conversation_id=conversation_id, run_id=run.id,
                )

        task.add_done_callback(release)
        return RunResp.model_validate(run, from_attributes=True)

    def _principal(self, user_id: str, conversation_id: str) -> ChatPrincipal:
        """构造当前用户与会话已授权的工作区及记忆目录快照。"""
        return ChatPrincipal(
            user_id,
            conversation_id,
            safe_join(self.cfg.chat_workspace_dir, user_id, conversation_id),
            safe_join(self.cfg.memory_dir, user_id),
        )

    async def _persist_message(self, run: AgentRun, output: PersistMessage) -> None:
        """在独立短事务中保存一条已完成消息。"""
        async with session_scope() as session:
            await message_service.append_message(
                session,
                user_id=run.user_id,
                conversation_id=run.conversation_id,
                turn_id=run.turn_id,
                run_id=run.id,
                role=output.role,
                content_blocks=output.content_blocks,
                thinking=output.thinking,
                tool_calls=output.tool_calls,
                tool_call_id=output.tool_call_id,
                tool_name=output.tool_name,
            )

    async def _execute(
        self,
        run_id: str,
        *,
        reasoning: str,
    ) -> None:
        """领取运行、调用本轮 Agent 并保证最终只进入一次终态归档。"""
        result: RunResult | None = None
        run: AgentRun | None = None
        context_snapshot: dict[str, Any] | None = None
        input_estimate = 0
        usage_totals = {"output_tokens": 0, "reasoning_tokens": 0, "cached_tokens": 0}
        try:
            async with session_scope() as session:
                claimed = await run_repo.claim_run(session, run_id)
                if claimed is None:
                    return
                history = await message_service.load_history(
                    session,
                    user_id=claimed.user_id,
                    conversation_id=claimed.conversation_id,
                    max_turn_id=claimed.turn_id,
                    include_thinking=(claimed.action == "resume"),
                )
            run = claimed
            self._events.status(run)
            principal = self._principal(run.user_id, run.conversation_id)
            # 只创建本轮工作区目录，真实文件操作失败时直接向调用方报告写入错误。
            principal.workspace_dir.mkdir(parents=True, exist_ok=True)
            await learner_profile_service.ensure_memory(run.user_id, self.cfg.memory_dir)
            async with self._agent.create_run(
                history,
                principal=principal,
                text_budget=self.cfg.chat.max_extract_chars,
                reasoning=reasoning,
                run_id=run_id,
            ) as agent_run:
                context_snapshot = dict(agent_run.context_snapshot)
                estimated = context_snapshot.get("input_tokens")
                if isinstance(estimated, int) and not isinstance(estimated, bool):
                    input_estimate = estimated
                self._events.publish(run_id, "context", context_snapshot)
                async for output in agent_run.stream():
                    if isinstance(output, LiveEvent):
                        if output.name == "usage":
                            for key in usage_totals:
                                value = output.data.get(key)
                                if isinstance(value, int) and not isinstance(value, bool):
                                    usage_totals[key] += value
                            continue
                        if output.name == "context":
                            context_snapshot = dict(output.data)
                        self._events.publish(run_id, output.name, output.data)
                    elif isinstance(output, PersistMessage):
                        # 提交不可被取消打断；若期间收到取消，也先记录落盘结果再向外传播。
                        await await_uninterruptible(self._persist_message(run, output))
                    elif isinstance(output, RunResult):
                        result = output
        except asyncio.CancelledError:
            result = RunResult(STATUS_CANCELLED, "任务已停止", "cancelled")
        except Exception as exc:
            if isinstance(exc, ModelError):
                result = RunResult(
                    STATUS_FAILED,
                    str(exc).strip() or "模型服务暂时不可用，请稍后重试",
                    "model_error",
                )
            elif isinstance(exc, ContextCapacityError):
                result = RunResult(
                    STATUS_FAILED,
                    str(exc).strip() or "当前对话内容已超出所选模型的上下文容量，请新建对话、移除部分附件或切换更大上下文模型",
                    "context_overflow",
                )
            else:
                result = RunResult(
                    STATUS_FAILED, "回答生成过程中遇到异常，请稍后重试", "internal_error",
                )
            log_exception(
                exc,
                "运行编排终止；原因：{}",
                error_reason(exc),
                user_id=run.user_id if run else "",
                conversation_id=run.conversation_id if run else "",
                run_id=run_id,
            )
        finally:
            final = result or RunResult(STATUS_FAILED, "运行异常中断", "internal_error")
            status, error, error_code = final.status, final.error, final.error_code
            if self._closing and status != STATUS_COMPLETED:
                status, error, error_code = "interrupted", "服务已关闭；未自动重放命令", "service_interrupted"
            fallback = final.draft_text if status != STATUS_COMPLETED else None
            finalized_completed = False
            with contextlib.suppress(asyncio.CancelledError):
                finalized_completed = await await_uninterruptible(
                    self._finalize(
                        run_id,
                        status=status,
                        error=error,
                        error_code=error_code,
                        fallback_text=fallback,
                        input_tokens=input_estimate,
                        usage=usage_totals,
                        context_snapshot=context_snapshot,
                    )
                )
            if (
                finalized_completed
                and run is not None
                and self._profile_updater is not None
            ):
                self._profile_updater.schedule(
                    user_id=run.user_id,
                    run_id=run_id,
                )

    async def _finalize(
        self,
        run_id: str,
        *,
        status: str,
        error: str,
        error_code: str = "",
        fallback_text: str | None,
        input_tokens: int = 0,
        usage: dict[str, int] | None = None,
        context_snapshot: dict[str, Any] | None = None,
    ) -> bool:
        """提交唯一终态、运行 Token 统计与会话上下文快照，并广播结束事件。"""
        tally = usage or {}
        try:
            async with session_scope() as session:
                run, changed = await run_repo.finalize_run(
                    session,
                    run_id,
                    status=status,
                    error=error,
                    error_code=error_code,
                    input_tokens=input_tokens,
                    output_tokens=tally.get("output_tokens", 0),
                    reasoning_tokens=tally.get("reasoning_tokens", 0),
                    cached_tokens=tally.get("cached_tokens", 0),
                )
                if run is None or not changed:
                    return False
                if context_snapshot:
                    await conversation_repo.save_context_snapshot(
                        session, run.conversation_id, context_snapshot,
                    )
                await message_service.close_run_messages(
                    session,
                    run,
                    interrupted=status != STATUS_COMPLETED,
                    fallback_text=fallback_text,
                    fallback_status=status,
                )
            self._events.end(run)
            return run.status == STATUS_COMPLETED
        finally:
            # 终态落库后关闭并移除通道；已有订阅者排空事件后退出，晚到订阅者由数据库终态补齐。
            self._events.close_run(run_id)

    async def assert_run_access(self, user_id: str, run_id: str) -> None:
        """在建立 SSE 响应前校验运行归属，越权返回普通 404。"""
        async with readonly_session() as session:
            await run_repo.get_owned_run(session, user_id, run_id)

    async def get_conversation_context(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
    ) -> ConversationContextResp:
        """返回会话最近一次上下文快照；模型变化时返回当前模型的空快照。"""
        conversation = await conversation_repo.get_conversation(
            session, conversation_id, user_id,
        )
        spec = await self._agent.resolve_model(user_id)
        snapshot = conversation.context_snapshot or {}
        if isinstance(snapshot, dict) and snapshot.get("model") == spec.id:
            try:
                return ConversationContextResp.model_validate(snapshot)
            except ValueError:
                pass
        return ConversationContextResp(
            model=spec.id,
            phase="estimate",
            estimated=True,
            input_tokens=0,
            output_tokens=0,
            input_budget=spec.input_budget,
            context_window=spec.context_window,
            overflow=False,
            breakdown=[],
        )

    async def cancel_run(self, user_id: str, run_id: str) -> RunResp:
        """取消运行并等待任务清理与终态落盘完成。"""
        async with readonly_session() as session:
            run = await run_repo.get_owned_run(session, user_id, run_id)
        if run.status in run_repo.ACTIVE_RUN_STATUSES:
            task = self._tasks.get(run_id)
            if task is not None and not task.done():
                if not task.cancelling():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            with contextlib.suppress(asyncio.CancelledError):
                await await_uninterruptible(self._finalize(
                    run_id,
                    status=STATUS_CANCELLED,
                    error="任务已停止",
                    error_code="cancelled",
                    fallback_text="",
                ))
        async with readonly_session() as session:
            finished = await run_repo.get_owned_run(session, user_id, run_id)
        return RunResp.model_validate(finished, from_attributes=True)

    async def stream_events(
        self, user_id: str, run_id: str, after: int,
    ) -> AsyncGenerator[RunStreamEvent, None]:
        """订阅活跃运行事件并支持按整数序号重放；通道已结束时从数据库补齐 end。"""
        channel = self._events.channel(run_id)
        if channel is not None:
            ended = False
            async for event in channel.subscribe(after):
                if event.name == "end":
                    ended = True
                yield event
            if ended:
                return
        # 通道已结束、被清理或服务重启后，只能由数据库终态补发唯一结束帧。
        async with readonly_session() as session:
            run = await run_repo.get_owned_run(session, user_id, run_id)
        yield RunStreamEvent(seq=0, name="end", data=end_payload(run))

    async def user_run_events(
        self, user_id: str,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """先发送当前活动运行快照，再持续转发用户级状态通知。"""
        async def load_snapshot() -> dict[str, Any]:
            """读取数据库当前活动运行，避免把快照缓存在传输层。"""
            async with readonly_session() as session:
                runs = await run_repo.list_active_runs(session, user_id)
            return self._events.snapshot(runs)

        async for event in self._events.subscribe_user(
            user_id,
            load_snapshot=load_snapshot,
        ):
            yield event
