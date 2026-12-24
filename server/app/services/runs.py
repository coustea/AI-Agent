"""运行服务：唯一编排提交、Agent 执行、取消等待、消息落盘与终态归档。"""

from __future__ import annotations

import asyncio
import contextlib
import json
import weakref
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from langchain_core.messages import AIMessage, BaseMessage, ToolMessage
from loguru import logger
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.roles.tutor import TutorAgent
from app.agent.execution.contracts import (
    STATUS_CANCELLED,
    STATUS_COMPLETED,
    STATUS_FAILED,
    AttachmentMention,
    ChatPrincipal,
    LiveEvent,
    PersistMessage,
    RunResult,
)
from app.agent.execution.errors import classify_run_error
from app.agent.model.client import extract_reasoning_text
from app.agent.model.runtime import (
    ACTIVE_RUN_ID,
    ModelGateError,
    ModelRuntime,
)
from app.agent.execution.stream import apply_message_event, join_message_segments
from app.core.cancellation import await_uninterruptible
from app.core.config import AppSettings, settings
from app.core.database import readonly_session, session_scope, utcnow
from app.core.logger import error_reason, log_exception
from app.core.redis import STREAM_READ_BLOCK_MS, get_redis
from app.repositories import chat as repo
from app.repositories.chat import (
    ROLE_ASSISTANT,
    ROLE_TOOL,
    ROLE_USER,
    RunExecution,
    StoredMessage,
)
from app.schemas.chat import (
    ConversationContextResp,
    RegenerateRunReq,
    ResumeRunReq,
    RunResp,
    SendRunReq,
)
from app.services import chat as chat_service
from app.services import models as model_service
from app.services import learner_profile as learner_profile_service
from app.storage.workspace import safe_join


class RunNotLocalError(Exception):
    """数据库中的活动运行不由当前进程持有，当前进程不能取消它。"""


class RunService:
    """Chat 运行的唯一编排者；不直接执行 SQL，不把业务逻辑放入实时传输层。"""

    def __init__(
        self,
        *,
        agent: TutorAgent,
        runtime_for: Callable[[str], Awaitable[ModelRuntime]] | None = None,
        profile_updater: learner_profile_service.LearnerProfileUpdater | None = None,
    ) -> None:
        """保存 Agent、模型目标解析与画像更新入口，不持有跨请求数据库会话。"""
        self._agent = agent
        self.cfg = agent.cfg
        self._runtime_for = runtime_for or model_service.runtime_for_user
        self._profile_updater = profile_updater
        self._hub = RedisRunHub(self.cfg)
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._user_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary()
        )
        self._closing = False

    async def start(self) -> None:
        """服务启动时释放上次进程遗留的活动锁，不自动重放工具命令。"""
        async with session_scope() as session:
            count = await repo.mark_orphaned_runs_interrupted(session)
        if count:
            logger.warning("启动清理孤儿运行 count={}", count)

    async def close(self) -> None:
        """取消并等待全部运行完成唯一终态写入，再关闭实时订阅。"""
        self._closing = True
        tasks = dict(self._tasks)
        for task in tasks.values():
            if not task.done() and not task.cancelling():
                task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        for run_id in tasks:
            # 极早取消的任务可能从未进入协程，无法运行自身 finally，这里幂等补齐终态。
            await self._finalize(
                run_id,
                status="interrupted",
                error="服务已关闭；未自动重放命令",
                error_code="service_interrupted",
                fallback_text="",
            )
        if self._profile_updater is not None:
            await self._profile_updater.close()
        await self._hub.close_all()

    def _user_lock(self, user_id: str) -> asyncio.Lock:
        """取得同一用户运行提交的串行锁，空闲后随弱引用回收。"""
        lock = self._user_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[user_id] = lock
        return lock

    async def start_run(
        self,
        *,
        user_id: str,
        conversation_id: str,
        payload: SendRunReq | RegenerateRunReq | ResumeRunReq,
    ) -> RunResp:
        """建立唯一活动运行并启动后台执行，立即返回可查询的运行状态。"""
        if not self._agent.enabled:
            raise ModelGateError("对话能力未启用")
        text = ""
        refs: list[dict[str, Any]] = []
        if isinstance(payload, SendRunReq):
            for block_index, block in enumerate(payload.content, start=1):
                if block.type == "text":
                    if text:
                        text += "\n"
                    text += block.text
                else:
                    refs.append({
                        "block_index": block_index,
                        "text_offset": len(text),
                        "attachment_id": block.attachment_id,
                    })

        async with self._user_lock(user_id):
            if self._closing:
                raise ModelGateError("服务正在关闭")
            # 在创建运行前固定当前模型；之后切换选择不会改变这次运行的目标。
            runtime = await self._runtime_for(user_id)
            async with session_scope() as session:
                run = await repo.create_run_turn(
                    session,
                    user_id=user_id,
                    conversation_id=conversation_id,
                    action=payload.action,
                    text=text,
                    attachment_refs=refs,
                )
            await self._hub.broadcast_status(
                user_id, run_status_payload(run),
            )
            # 任务继承提交请求的日志上下文，跨 to_thread 与子任务保留会话和运行身份。
            with logger.contextualize(
                user_id=user_id, conversation_id=conversation_id, run_id=run.id,
            ):
                task = asyncio.create_task(
                    self._execute(run.id, runtime=runtime, reasoning=payload.reasoning),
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

    async def _execute(
        self,
        run_id: str,
        *,
        runtime: ModelRuntime,
        reasoning: str,
    ) -> None:
        """领取运行、消费 Agent 流并保证最终只进入一次终态归档。"""
        result: RunResult | None = None
        segments: list[tuple[str | None, str]] = []
        final_persisted = False
        claimed: RunExecution | None = None
        scope = ACTIVE_RUN_ID.set(run_id)
        try:
            async with session_scope() as session:
                claimed = await repo.claim_run(session, run_id)
            if claimed is None:
                return
            await self._hub.broadcast_status(claimed.user_id, run_status_event(
                conversation_id=claimed.conversation_id,
                run_id=claimed.run_id,
                status="running",
                action=claimed.action,
                created_at=claimed.created_at,
            ))
            workspace_dir = safe_join(
                self.cfg.chat_workspace_dir, claimed.user_id, claimed.conversation_id,
            )
            # 只创建本轮工作区目录，真实文件操作失败时直接向调用方报告写入错误。
            workspace_dir.mkdir(parents=True, exist_ok=True)
            principal = ChatPrincipal(
                claimed.user_id,
                claimed.conversation_id,
                workspace_dir,
                safe_join(self.cfg.memory_dir, claimed.user_id),
            )
            await learner_profile_service.ensure_memory(claimed.user_id, self.cfg.memory_dir)
            history = await load_llm_history(
                claimed,
                workspace_dir=workspace_dir,
                text_budget=self.cfg.chat.max_extract_chars,
            )
            bridge = RunToolBridge(claimed)
            async with aclosing(self._agent.stream_run(
                history,
                principal=principal,
                runtime=runtime,
                reasoning=reasoning,
                tools=bridge,
            )) as stream:
                async for output in stream:
                    if isinstance(output, LiveEvent):
                        if output.name == "message":
                            apply_message_event(segments, output.data)
                        await self._hub.publish_event(run_id, output.name, output.data)
                    elif isinstance(output, PersistMessage):
                        fields = persisted_message_fields(output.message)

                        async def _append() -> None:
                            """在独立事务中立即保存一条已完成消息，不跨消息持有会话。"""
                            async with session_scope() as session:
                                await repo.append_message(
                                    session,
                                    conversation_id=claimed.conversation_id,
                                    run_id=run_id,
                                    role=fields["role"],
                                    content=fields["content"],
                                    thinking=fields["thinking"],
                                    tool_calls=fields["tool_calls"],
                                    tool_call_id=fields["tool_call_id"],
                                    tool_name=fields["tool_name"],
                                )

                        cancelled_during_append = False
                        try:
                            # 提交不可被取消打断；若期间收到取消，也先记录落盘结果。
                            await await_uninterruptible(_append())
                        except asyncio.CancelledError:
                            cancelled_during_append = True
                        if fields["role"] == repo.ROLE_ASSISTANT:
                            # 已完成响应已写库，当前响应缓冲清空；后续取消只保存未完成正文。
                            final_persisted = not fields["tool_calls"]
                            segments.clear()
                        if cancelled_during_append:
                            raise asyncio.CancelledError
                    elif isinstance(output, RunResult):
                        result = output
        except asyncio.CancelledError:
            result = RunResult(STATUS_CANCELLED, "任务已停止", "cancelled")
        except Exception as exc:
            category, user_error, is_operational = classify_run_error(exc)
            result = RunResult(STATUS_FAILED, user_error, category)
            log_exception(
                exc,
                "对话执行终止 category={} model={}；原因：{}",
                category,
                runtime.model,
                error_reason(exc),
                include_traceback=not is_operational,
                user_id=claimed.user_id if claimed else "",
                conversation_id=claimed.conversation_id if claimed else "",
                run_id=run_id,
                category=category,
                model=runtime.model,
            )
        finally:
            try:
                final = result or RunResult(STATUS_FAILED, "运行异常中断", "internal_error")
                status, error, error_code = final.status, final.error, final.error_code
                if status == STATUS_COMPLETED and not final_persisted:
                    status, error, error_code = STATUS_FAILED, "运行结束但未保存最终回答", "empty_response"
                if self._closing and status != STATUS_COMPLETED:
                    status, error, error_code = "interrupted", "服务已关闭；未自动重放命令", "service_interrupted"
                partial = join_message_segments(segments)
                fallback: str | None = None
                if status != STATUS_COMPLETED and not final_persisted:
                    # 错误提示由 AgentRun.error/error_code 与前端错误卡片承载，严禁写入助手正文。
                    fallback = partial
                finalized_completed = False
                with contextlib.suppress(asyncio.CancelledError):
                    finalized_completed = await await_uninterruptible(
                        self._finalize(
                            run_id,
                            status=status,
                            error=error,
                            error_code=error_code,
                            fallback_text=fallback,
                        )
                    )
                if (
                    finalized_completed
                    and runtime is not None
                    and claimed is not None
                    and self._profile_updater is not None
                ):
                    self._profile_updater.schedule(
                        user_id=claimed.user_id,
                        run_id=run_id,
                        runtime=runtime,
                        reasoning=reasoning,
                    )
            finally:
                ACTIVE_RUN_ID.reset(scope)

    async def _finalize(
        self,
        run_id: str,
        *,
        status: str,
        error: str,
        error_code: str = "",
        fallback_text: str | None,
    ) -> bool:
        """提交唯一终态；仅本次真正完成状态转移时广播并返回是否成功完成。"""
        async with session_scope() as session:
            run, changed = await repo.finalize_run(
                session, run_id,
                status=status, error=error, error_code=error_code, fallback_text=fallback_text,
            )
        if run is None or not changed:
            return False
        await self._hub.publish_event(
            run_id, "end", {"status": run.status, "error": run.error, "error_code": run.error_code},
        )
        await self._hub.broadcast_status(run.user_id, run_status_payload(run))
        return run.status == STATUS_COMPLETED

    async def assert_run_access(self, user_id: str, run_id: str) -> None:
        """在建立 SSE 响应前校验运行归属，越权返回普通 404。"""
        async with readonly_session() as session:
            await repo.get_owned_run(session, user_id, run_id)

    async def get_conversation_context(
        self,
        session: AsyncSession,
        *,
        user_id: str,
        conversation_id: str,
    ) -> ConversationContextResp:
        """按当前所选模型返回会话主 Agent 的实时上下文占用；空白会话直接返回 0。"""
        await repo.assert_conversation_access(session, conversation_id, user_id)
        rows = await repo.list_messages(session, conversation_id)
        runtime = await self._runtime_for(user_id)
        caps = runtime.capabilities
        ctx_cfg = self.cfg.agent.context

        def empty_context() -> ConversationContextResp:
            """构造无历史或估算不可用时的零用量上下文响应。"""
            return ConversationContextResp(
                model=runtime.model,
                input_tokens=0,
                input_budget=caps.input_budget,
                context_window=caps.context_window,
                exceeds=False,
                breakdown=None,
                clear_tools_ratio=ctx_cfg.clear_tools_ratio,
                summarize_ratio=ctx_cfg.summarize_ratio,
            )

        if not rows:
            return empty_context()
        attachment_ids = [
            str(ref.get("attachment_id") or "")
            for row in rows
            for ref in row.attachments
        ]
        attachments = await repo.find_attachments(session, conversation_id, attachment_ids)
        stored = tuple(repo._stored_message(row) for row in rows)
        latest_user_id = max(
            (msg.id for msg in stored if msg.role == ROLE_USER),
            default=None,
        )
        snapshot = RunExecution(
            run_id="",
            user_id=user_id,
            conversation_id=conversation_id,
            action="estimate",
            created_at=utcnow(),
            messages=stored,
            attachments={att.id: repo._attachment_meta(att) for att in attachments},
            latest_user_message_id=latest_user_id,
        )
        workspace_dir = safe_join(
            self.cfg.chat_workspace_dir, user_id, conversation_id,
        )
        principal = ChatPrincipal(
            user_id,
            conversation_id,
            workspace_dir,
            safe_join(self.cfg.memory_dir, user_id),
        )
        history = await load_llm_history(
            snapshot,
            workspace_dir=workspace_dir,
            text_budget=self.cfg.chat.max_extract_chars,
        )
        facts = await self._agent.estimate_conversation_context(
            history,
            principal=principal,
            runtime=runtime,
            tools=RunToolBridge(snapshot),
        )
        if facts is None:
            return empty_context()
        return ConversationContextResp(
            model=str(facts.get("model") or runtime.model),
            input_tokens=int(facts["input_tokens"]),
            input_budget=int(facts["input_budget"]),
            context_window=int(facts["context_window"]),
            exceeds=bool(facts.get("exceeds", False)),
            breakdown=facts.get("breakdown"),
            clear_tools_ratio=ctx_cfg.clear_tools_ratio,
            summarize_ratio=ctx_cfg.summarize_ratio,
        )

    async def cancel_run(self, user_id: str, run_id: str) -> RunResp:
        """仅当前进程持有的活动运行可取消，并等待任务清理与终态落盘完成。"""
        async with readonly_session() as session:
            run = await repo.get_owned_run(session, user_id, run_id)
            active = run.active_key is not None
        if active:
            task = self._tasks.get(run_id)
            if task is None:
                raise RunNotLocalError("当前进程未持有该运行，不能取消")
            if not task.done() and not task.cancelling():
                task.cancel()
            await asyncio.shield(asyncio.gather(task, return_exceptions=True))
            with contextlib.suppress(asyncio.CancelledError):
                await await_uninterruptible(self._finalize(
                    run_id,
                    status=STATUS_CANCELLED,
                    error="任务已停止",
                    error_code="cancelled",
                    fallback_text="",
                ))
        async with readonly_session() as session:
            finished = await repo.get_owned_run(session, user_id, run_id)
        return RunResp.model_validate(finished, from_attributes=True)

    async def stream_events(
        self, user_id: str, run_id: str, after: str,
    ) -> AsyncGenerator[RunStreamEvent, None]:
        """订阅实时流；若热层过期或执行者未写结束帧，按数据库终态补齐 end。"""
        async def is_active() -> bool:
            """由服务查询数据库，实时传输层不依赖仓储。"""
            async with readonly_session() as session:
                return await repo.is_run_active(session, run_id)

        cursor = after
        async for event in self._hub.subscribe_run(run_id, after, is_active=is_active):
            cursor = event.cursor
            yield event
            if event.name == "end":
                return
        # 只有真实持久状态可以补结束帧；数据库读失败直接结束流，不能伪造执行失败。
        async with readonly_session() as session:
            run = await repo.get_owned_run(session, user_id, run_id)
        yield RunStreamEvent(
            cursor=cursor,
            name="end",
            data={"status": run.status, "error": run.error, "error_code": run.error_code},
        )

    async def user_run_events(
        self, user_id: str,
    ) -> AsyncGenerator[dict[str, Any], None]:
        """先发送当前活动运行快照，再持续转发用户级状态通知。"""
        async def load_snapshot() -> dict[str, Any]:
            """读取数据库当前活动运行，避免把快照缓存在传输层。"""
            async with readonly_session() as session:
                runs = await repo.list_active_runs(session, user_id)
            return {"type": "snapshot", "runs": [run_status_payload(run) for run in runs]}

        async for event in self._hub.subscribe_user(
            user_id,
            is_closing=lambda: self._closing,
            load_snapshot=load_snapshot,
        ):
            yield event


def extract_clean_text(text: str) -> str:
    """规范化助手或工具文本，仅去除首尾空白。"""
    return text.strip()


def extract_thinking_text(message: AIMessage) -> str:
    """提取助手消息的思考文本（仅用于前端回看展示，严禁回填 LLM 上下文）。"""
    return extract_reasoning_text(message).strip()


def _ordered_user_blocks(message: StoredMessage) -> list[dict[str, Any]]:
    """用文本偏移和块位置还原用户输入的图文/附件原始顺序。"""
    refs = sorted(message.attachments, key=lambda ref: int(ref.get("block_index") or 0))
    if not refs:
        return [{"type": "text", "text": message.content}] if message.content else []
    blocks: list[dict[str, Any]] = []
    cursor = 0
    for ref in refs:
        offset = max(cursor, min(len(message.content), int(ref.get("text_offset") or 0)))
        if offset > cursor:
            blocks.append({"type": "text", "text": message.content[cursor:offset]})
        attachment_id = str(ref.get("attachment_id") or "")
        if attachment_id:
            blocks.append({"type": "file", "attachment_id": attachment_id})
        cursor = offset
    if cursor < len(message.content):
        blocks.append({"type": "text", "text": message.content[cursor:]})
    return blocks


def persisted_message_fields(message: AIMessage | ToolMessage) -> dict[str, Any]:
    """构造单一消息落库所需的角色、纯净正文、展示用思考文本与工具字段。"""
    if isinstance(message, AIMessage):
        return {
            "role": ROLE_ASSISTANT,
            "content": extract_clean_text(str(message.text)),
            "thinking": extract_thinking_text(message),
            "tool_calls": [
                {
                    "id": str(call.get("id") or ""),
                    "name": str(call.get("name") or ""),
                    "args": call.get("args") if isinstance(call.get("args"), dict) else {},
                    "type": "tool_call",
                }
                for call in message.tool_calls
            ],
            "tool_call_id": "",
            "tool_name": "",
        }
    return {
        "role": ROLE_TOOL,
        "content": extract_clean_text(str(message.text)),
        "thinking": "",
        "tool_calls": [],
        "tool_call_id": message.tool_call_id,
        "tool_name": message.name or "",
    }


async def load_llm_history(
    execution: RunExecution,
    *,
    workspace_dir: Path,
    text_budget: int,
) -> list[BaseMessage]:
    """从消息事实重建 LLM 上下文；只展开最新用户轮的附件正文。"""
    history: list[BaseMessage] = []
    for stored in execution.messages:
        if stored.role == ROLE_USER:
            blocks = _ordered_user_blocks(stored)
            attachment_ids = [
                str(ref.get("attachment_id") or "") for ref in stored.attachments
            ]
            selected = {
                aid: execution.attachments[aid]
                for aid in attachment_ids
                if aid in execution.attachments
            }
            blocks = [
                block for block in blocks
                if block.get("type") == "text" or block.get("attachment_id") in selected
            ]
            history.append(await chat_service.build_user_message(
                blocks,
                attachments=selected,
                workspace_dir=workspace_dir,
                text_budget=text_budget,
                expand_attachments=stored.id == execution.latest_user_message_id,
            ))
        elif stored.role == ROLE_ASSISTANT:
            # 失败或取消留下的残缺文本行不进入下一轮上下文。
            if not stored.tool_calls and stored.status != "completed":
                continue
            calls = [
                {
                    "id": str(call.get("id") or "") or str(uuid4()),
                    "name": str(call.get("name") or ""),
                    "args": call.get("args") if isinstance(call.get("args"), dict) else {},
                    "type": "tool_call",
                }
                for call in stored.tool_calls
            ]
            history.append(AIMessage(
                id=str(uuid4()), content=stored.content, tool_calls=calls,
            ))
        elif stored.role == ROLE_TOOL:
            history.append(ToolMessage(
                id=str(uuid4()),
                content=stored.content,
                tool_call_id=stored.tool_call_id,
                name=stored.tool_name or None,
            ))
    return history


class RunToolBridge:
    """绑定当前用户、会话与消息边界的只读能力实现，供 Agent 工具单次调用。"""

    def __init__(self, execution: RunExecution) -> None:
        """绑定运行已授权的会话、消息边界和已发送附件快照。"""
        self.attachments = execution.attachments
        self._user_id = execution.user_id
        self._conversation_id = execution.conversation_id
        self._max_user_message_id = execution.latest_user_message_id or 0

    async def list_attachments(self) -> tuple[AttachmentMention, ...]:
        """在独立只读事务中按发送顺序列出截至本轮的全部已发送附件。"""
        async with readonly_session() as session:
            return await chat_service.list_conversation_attachments(
                session,
                user_id=self._user_id,
                conversation_id=self._conversation_id,
                max_user_message_id=self._max_user_message_id,
            )

FALLBACK_EVENT_TTL_SECONDS = 3600


def run_events_key(run_id: str) -> str:
    """返回单次运行的 Redis Stream 键名。"""
    return f"run:events:{run_id}"


def user_runs_channel(user_id: str) -> str:
    """返回用户级运行状态通知的 Pub/Sub 频道名。"""
    return f"user:runs:{user_id}"


def run_status_event(
    *,
    conversation_id: str,
    run_id: str,
    status: str,
    action: str,
    created_at: datetime,
    error: str = "",
    error_code: str = "",
) -> dict[str, Any]:
    """构造跨进程运行状态事件。"""
    return {
        "type": "run_status",
        "conversation_id": conversation_id,
        "run_id": run_id,
        "status": status,
        "action": action,
        "created_at": created_at.isoformat(),
        "error": error,
        "error_code": error_code,
    }


def run_status_payload(run: Any) -> dict[str, Any]:
    """从运行记录构造跨进程状态事件。"""
    return run_status_event(
        conversation_id=run.conversation_id,
        run_id=run.id,
        status=run.status,
        action=run.action,
        created_at=run.created_at,
        error=run.error,
        error_code=run.error_code,
    )


@dataclass(frozen=True)
class RunStreamEvent:
    """一条带不透明游标的运行实时事件。"""

    cursor: str
    name: str
    data: dict[str, Any]


class RedisRunHub:
    """基于 Redis Stream 与 Pub/Sub 的跨进程实时传输实现。"""

    def __init__(self, cfg: AppSettings = settings) -> None:
        """保存事件结束后保留时长，不持有数据库或业务服务引用。"""
        self._event_ttl = cfg.redis.event_ttl_seconds
        self._channel_counts: dict[str, int] = {}

    async def publish_event(self, run_id: str, name: str, data: dict[str, Any]) -> str:
        """原子追加事件并设置兜底 TTL，结束帧到达后再收紧为配置的保留时长。"""
        key = run_events_key(run_id)
        ttl = self._event_ttl if name == "end" else FALLBACK_EVENT_TTL_SECONDS
        payload = {"name": name, "data": json.dumps(data, ensure_ascii=False)}
        try:
            async with get_redis().pipeline(transaction=True) as pipe:
                pipe.xadd(key, payload, id="*")
                pipe.expire(key, ttl)
                results = await pipe.execute()
            return str(results[0])
        except Exception as exc:
            # 实时展示故障不得中断模型执行或已提交终态；订阅端可由服务补齐结束帧。
            logger.warning(
                "发布运行事件失败 run_id={} event={}；原因：{}",
                run_id, name, error_reason(exc),
            )
            return ""

    @staticmethod
    def _parse_entry(entry_id: str, fields: dict[str, str]) -> RunStreamEvent:
        """将 Redis Stream 条目转换为传输事件，不解释业务载荷。"""
        raw = fields.get("data", "{}")
        data = json.loads(raw) if raw else {}
        return RunStreamEvent(cursor=entry_id, name=fields.get("name", ""), data=data)

    async def subscribe_run(
        self,
        run_id: str,
        after: str,
        *,
        is_active: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[RunStreamEvent]:
        """按游标续读事件；确认运行结束后排空尾帧并立即返回。"""
        redis = get_redis()
        key = run_events_key(run_id)
        cursor = after
        active = await is_active()
        while True:
            batches = await redis.xread(
                {key: cursor},
                count=100,
                block=STREAM_READ_BLOCK_MS if active else None,
            )
            ended = False
            for _, entries in batches:
                for entry_id, fields in entries:
                    event = self._parse_entry(entry_id, fields)
                    cursor = event.cursor
                    yield event
                    ended = ended or event.name == "end"
            if ended:
                return
            if batches:
                continue
            if active:
                active = await is_active()
                continue
            # 非阻塞排空后仍没有 end，说明流已过期或执行者异常退出；由服务补发终态。
            return

    async def broadcast_status(self, user_id: str, payload: dict[str, Any]) -> None:
        """向用户频道发布运行状态，Redis 短暂故障不中断已提交的业务终态。"""
        try:
            await get_redis().publish(
                user_runs_channel(user_id),
                json.dumps(payload, ensure_ascii=False),
            )
        except Exception as exc:
            logger.warning("广播用户运行态事件失败 user_id={}；原因：{}", user_id, error_reason(exc))

    async def close_all(self) -> None:
        """向所有活跃订阅频道发送内部关闭帧，促使生成器立即退出。"""
        if not self._channel_counts:
            return
        close_message = json.dumps({"type": "_close"})
        redis = get_redis()
        for channel in list(self._channel_counts):
            with contextlib.suppress(Exception):
                await redis.publish(channel, close_message)

    async def subscribe_user(
        self,
        user_id: str,
        *,
        is_closing: Callable[[], bool],
        load_snapshot: Callable[[], Awaitable[dict[str, Any]]],
    ) -> AsyncIterator[dict[str, Any]]:
        """订阅运行状态通知；先订阅再读取快照以避免连接建立窗口内漏事件。"""
        if is_closing():
            return
        channel = user_runs_channel(user_id)
        pubsub = get_redis().pubsub()
        self._channel_counts[channel] = self._channel_counts.get(channel, 0) + 1
        try:
            await pubsub.subscribe(channel)
            yield await load_snapshot()
            while not is_closing():
                message = await pubsub.get_message(
                    ignore_subscribe_messages=True, timeout=STREAM_READ_BLOCK_MS / 1000,
                )
                if message is None:
                    continue
                raw = message.get("data")
                if not isinstance(raw, str):
                    continue
                try:
                    event = json.loads(raw)
                except ValueError:
                    logger.warning("忽略无法解析的用户运行态事件 user_id={}", user_id)
                    continue
                if not isinstance(event, dict):
                    continue
                if event.get("type") == "_close":
                    return
                yield event
        finally:
            remaining = self._channel_counts.get(channel, 0) - 1
            if remaining > 0:
                self._channel_counts[channel] = remaining
            else:
                self._channel_counts.pop(channel, None)

            async def _close_pubsub() -> None:
                """关闭当前连接并清理注册，避免取消后遗留 Redis 订阅。"""
                with contextlib.suppress(Exception):
                    await pubsub.unsubscribe(channel)
                with contextlib.suppress(Exception):
                    await pubsub.aclose()

            await await_uninterruptible(_close_pubsub())
