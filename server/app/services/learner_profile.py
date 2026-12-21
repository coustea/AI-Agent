"""聊天自动生成的学习画像服务、Tutor 只读记忆投影与后台更新调度。"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

from langchain_core.messages import HumanMessage, SystemMessage
from loguru import logger
from pydantic import ValidationError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.prompts.loader import load_prompt
from app.agent.model.client import build_model, close_model_client
from app.agent.model.runtime import ACTIVE_RUN_ID, ModelRuntime
from app.core.config import AppSettings, settings
from app.core.database import readonly_session, session_scope, utcnow
from app.core.logger import error_reason
from app.models import LearnerProfile
from app.repositories import chat as repo
from app.repositories.chat import ROLE_ASSISTANT, ROLE_USER, StoredMessage
from app.schemas.profile import LearnerProfileData, LearnerProfileResp
from app.storage.workspace import path_lock, safe_join, write_atomic

_MAX_SOURCE_MESSAGES = 40
_MAX_SOURCE_CHARS = 12_000
_MAX_MESSAGE_CHARS = 2_000
_JSON_FENCE_RE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.IGNORECASE)
_STATUS_LABELS = {"mastered": "已掌握", "learning": "学习中", "weak": "待加强"}
_RELATION_LABELS = {
    "prerequisite": "前置知识",
    "related": "相关",
    "contrasts": "易混淆",
}
_STATUS_ORDER = ("mastered", "learning", "weak")


def user_agents_md_path(user_id: str, memory_root: Path) -> Path:
    """返回用户专属学习画像文件路径。"""
    return safe_join(memory_root, user_id) / "AGENTS.md"


def render_agents_md(profile: LearnerProfileData) -> str:
    """把结构化学习画像渲染为 Tutor 只读的 Markdown 记忆投影。"""
    lines: list[str] = ["# 学习者画像", ""]
    lines.extend(["## 摘要", profile.summary.strip() or "暂无", ""])
    for title, items in (
        ("学习目标", profile.learning_goals),
        ("背景与经验", [profile.background] if profile.background.strip() else []),
        ("讲解偏好", profile.explanation_preferences),
        ("常用编程语言", profile.preferred_languages),
    ):
        lines.append(f"## {title}")
        lines.extend([f"- {item}" for item in items] or ["- 暂无"])
        lines.append("")

    lines.append("## 当前关注")
    focus_nodes = [node for node in profile.graph.nodes if node.is_current_focus]
    lines.extend(
        [
            f"- {node.label}" + (f"：{node.note}" if node.note else "")
            for node in focus_nodes
        ]
        or ["- 暂无"]
    )
    lines.append("")

    for status in _STATUS_ORDER:
        nodes = [node for node in profile.graph.nodes if node.status == status]
        lines.append(f"## {_STATUS_LABELS[status]}")
        lines.extend(
            [
                f"- {node.label}" + (f"：{node.note}" if node.note else "")
                for node in nodes
            ]
            or ["- 暂无"]
        )
        lines.append("")

    lines.append("## 主题关系")
    labels = {node.id: node.label for node in profile.graph.nodes}
    relation_lines = [
        f"- {labels[edge.source]} → {labels[edge.target]}（{_RELATION_LABELS[edge.relation]}）"
        for edge in profile.graph.edges
    ]
    lines.extend(relation_lines or ["- 暂无"])
    return "\n".join(lines).rstrip() + "\n"


def _load_profile_data(row: LearnerProfile) -> LearnerProfileData | None:
    """从持久化行解析画像；数据损坏时记录警告并视为尚无画像。"""
    try:
        return LearnerProfileData.model_validate(row.data or {})
    except ValidationError as exc:
        logger.bind(user_id=row.user_id).warning(
            "学习画像数据无法解析，等待下次对话重建；原因：{}", error_reason(exc),
        )
        return None


async def get_learner_profile(
    session: AsyncSession,
    user_id: str,
) -> LearnerProfileResp | None:
    """读取只读学习画像；尚未从聊天生成时返回 None。"""
    row = await session.get(LearnerProfile, user_id)
    if row is None:
        return None
    data = _load_profile_data(row)
    if data is None:
        return None
    return LearnerProfileResp(**data.model_dump(), updated_at=row.updated_at)


async def sync_memory_projection(
    profile: LearnerProfileData,
    user_id: str,
    memory_root: Path,
) -> Path:
    """将画像原子写入用户只读记忆文件，内容未变化时不重写。"""
    path = user_agents_md_path(user_id, memory_root)
    rendered = render_agents_md(profile)
    async with path_lock(path):
        try:
            current = await asyncio.to_thread(path.read_text, encoding="utf-8")
        except OSError:
            current = None
        if current != rendered:
            await asyncio.to_thread(write_atomic, path, rendered.encode("utf-8"), private=True)
    return path


async def ensure_memory(user_id: str, memory_root: Path) -> Path | None:
    """运行入口按已有画像同步只读投影；无画像时不创建文件。"""
    async with readonly_session() as session:
        row = await session.get(LearnerProfile, user_id)
        data = _load_profile_data(row) if row is not None else None
    if data is None:
        return None
    return await sync_memory_projection(data, user_id, memory_root)


async def _save_profile(
    user_id: str,
    data: LearnerProfileData,
    last_synced_message_id: int,
    memory_root: Path,
) -> None:
    """原子写入画像及增量游标，再刷新只读记忆投影。"""
    async with session_scope() as session:
        row = await session.get(LearnerProfile, user_id)
        now = utcnow()
        if row is None:
            row = LearnerProfile(
                user_id=user_id,
                data=data.model_dump(mode="json"),
                last_synced_message_id=last_synced_message_id,
                updated_at=now,
            )
        else:
            row.data = data.model_dump(mode="json")
            row.last_synced_message_id = last_synced_message_id
            row.updated_at = now
        session.add(row)
    try:
        await sync_memory_projection(data, user_id, memory_root)
    except OSError as exc:
        logger.bind(user_id=user_id).warning(
            "同步学习画像记忆文件失败，等待下次运行重试；原因：{}", error_reason(exc),
        )


async def _read_existing_profile(user_id: str) -> tuple[LearnerProfileData | None, int]:
    """读取已有画像与最后同步消息 ID；损坏的数据从游标 0 重建。"""
    async with readonly_session() as session:
        row = await session.get(LearnerProfile, user_id)
    if row is None:
        return None, 0
    data = _load_profile_data(row)
    if data is None:
        return None, 0
    return data, int(row.last_synced_message_id or 0)


def _select_conversation(messages: list[StoredMessage]) -> tuple[list[dict[str, str]], int]:
    """按最新消息优先、消息数与字符预算截取增量对话。"""
    selected: list[dict[str, str]] = []
    used_chars = 0
    latest_id = 0
    for message in reversed(messages):
        if message.role == ROLE_ASSISTANT and message.tool_calls:
            continue
        content = message.content.strip()[:_MAX_MESSAGE_CHARS]
        if not content:
            continue
        if selected and used_chars + len(content) > _MAX_SOURCE_CHARS:
            break
        selected.append({"role": message.role, "content": content})
        used_chars += len(content)
        latest_id = max(latest_id, message.id)
        if len(selected) >= _MAX_SOURCE_MESSAGES:
            break
    selected.reverse()
    return selected, latest_id


def _decode_profile_response(text: str) -> LearnerProfileData:
    """移除可选 Markdown 代码围栏并校验模型返回的 JSON 画像。"""
    raw = text.strip()
    fence = _JSON_FENCE_RE.match(raw)
    if fence is not None:
        raw = fence.group(1).strip()
    payload = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("学习画像模型输出必须是 JSON 对象")
    return LearnerProfileData.model_validate(payload)


async def _extract_profile(
    existing: LearnerProfileData | None,
    conversation: list[dict[str, str]],
    *,
    runtime: ModelRuntime,
    reasoning: str,
) -> LearnerProfileData:
    """调用当前用户模型抽取完整画像 JSON，并关闭本次独立客户端。"""
    prompt = load_prompt("profile/extract")
    data_message = json.dumps(
        {
            "existing_profile": existing.model_dump(mode="json") if existing is not None else None,
            "conversation": conversation,
        },
        ensure_ascii=False,
    )
    model = build_model(runtime, streaming=False, reasoning=reasoning)
    try:
        response = await model.ainvoke([
            SystemMessage(content=prompt.body),
            HumanMessage(content=data_message),
        ])
    finally:
        await close_model_client(model)
    return _decode_profile_response(str(response.text))


async def update_profile_for_user(
    user_id: str,
    *,
    runtime: ModelRuntime,
    reasoning: str,
    memory_root: Path,
) -> bool:
    """按未同步聊天消息增量更新画像；无可更新消息或失败时保留旧画像。"""
    try:
        existing, cursor = await _read_existing_profile(user_id)
        async with readonly_session() as session:
            source_messages = await repo.list_profile_source_messages(
                session, user_id, after_id=cursor,
            )
        conversation, latest_id = _select_conversation(source_messages)
        if latest_id <= cursor or not any(
            item["role"] == ROLE_USER for item in conversation
        ):
            return False
        updated = await _extract_profile(
            existing,
            conversation,
            runtime=runtime,
            reasoning=reasoning,
        )
        await _save_profile(user_id, updated, latest_id, memory_root)
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.bind(user_id=user_id).warning(
            "学习画像更新失败，保留旧画像与同步游标；原因：{}", error_reason(exc),
        )
        return False


class _RefreshRequest:
    """一次已完成运行触发的画像刷新上下文，仅在内存中短暂保存。"""

    def __init__(
        self,
        *,
        run_id: str,
        runtime: ModelRuntime,
        reasoning: str,
    ) -> None:
        self.run_id = run_id
        self.runtime = runtime
        self.reasoning = reasoning


class LearnerProfileUpdater:
    """后台画像更新器：按用户串行、合并待刷新请求，复用触发运行的模型上下文。"""

    def __init__(self, cfg: AppSettings = settings) -> None:
        """保存应用配置，不持有数据库会话或模型连接。"""
        self._cfg = cfg
        self._pending: dict[str, _RefreshRequest] = {}
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._closing = False

    def schedule(
        self,
        *,
        user_id: str,
        run_id: str,
        runtime: ModelRuntime,
        reasoning: str,
    ) -> None:
        """登记画像刷新；同一用户已有任务时由当前任务合并处理最新请求。"""
        if self._closing:
            return
        self._pending[user_id] = _RefreshRequest(
            run_id=run_id,
            runtime=runtime,
            reasoning=reasoning,
        )
        task = self._tasks.get(user_id)
        if task is None or task.done():
            self._tasks[user_id] = asyncio.create_task(
                self._drain(user_id),
                name=f"profile-update:{user_id}",
            )

    async def _drain(self, user_id: str) -> None:
        """串行消费该用户的待刷新请求，不阻塞对话回复或终态事件。"""
        try:
            while request := self._pending.pop(user_id, None):
                token = ACTIVE_RUN_ID.set(request.run_id)
                try:
                    await update_profile_for_user(
                        user_id,
                        runtime=request.runtime,
                        reasoning=request.reasoning,
                        memory_root=self._cfg.memory_dir,
                    )
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.bind(user_id=user_id, run_id=request.run_id).warning(
                        "后台学习画像更新异常；原因：{}", error_reason(exc),
                    )
                finally:
                    ACTIVE_RUN_ID.reset(token)
        finally:
            self._tasks.pop(user_id, None)

    async def close(self) -> None:
        """取消并等待后台更新任务，未完成更新留给下次成功运行补齐。"""
        self._closing = True
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done() and not task.cancelling():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._pending.clear()
        self._tasks.clear()
