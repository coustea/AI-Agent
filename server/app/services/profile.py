"""学习者画像服务：MySQL learner_profiles 与每用户 /memory/AGENTS.md 双向同步。"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import cast, get_args

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.database import utcnow
from app.models import LearnerProfile
from app.schemas.profile import (
    LearnerProfileResp,
    LearnerProfileUpdateReq,
    LearningStyle,
    ProficiencyLevel,
)
from app.storage.workspace import path_lock, safe_join, write_atomic

_MEMORY_START = "<!-- AGENT_MEMORY_START -->"
_MEMORY_END = "<!-- AGENT_MEMORY_END -->"
_MEMORY_HEADING = "## Agent 长期记忆与偏好沉淀"

_LEVEL_LABELS: dict[str, str] = {
    "beginner": "入门（需要循序渐进与直观类比）",
    "intermediate": "进阶（具备基础，重视工程实践与原理串联）",
    "advanced": "熟练（追求底层机制、权衡分析与边界细节）",
}

_STYLE_LABELS: dict[str, str] = {
    "code_first": "代码优先（先给最小可运行代码，再解释原理）",
    "theory_first": "原理优先（先讲核心概念与推导，再落到实现）",
    "example_driven": "案例驱动（通过具体实例逐步抽象规律）",
    "socratic": "苏格拉底引导（多用启发式追问引导独立思考）",
}


def user_agents_md_path(user_id: str, memory_root: Path) -> Path:
    """返回用户专属 AGENTS.md 物理路径（供 Tutor 按需读取长期记忆）。"""
    return safe_join(memory_root, user_id) / "AGENTS.md"


def _clean_tags(items: list[str], limit: int) -> list[str]:
    """清理并去重标签列表，保留原有顺序。"""
    seen: set[str] = set()
    out: list[str] = []
    for raw in items:
        item = raw.strip()[:60]
        if not item or item in seen:
            continue
        seen.add(item)
        out.append(item)
        if len(out) >= limit:
            break
    return out


_EMPTY_NOTES_PLACEHOLDER = "- 暂无记录（对话中发现长期学习偏好、薄弱点或纠正时请用 edit_file 追加在此处）"


def render_agents_md(profile: LearnerProfile) -> str:
    """将结构化学习画像与长期记忆笔记渲染为标准 AGENTS.md 正文。"""
    level_desc = _LEVEL_LABELS.get(profile.proficiency_level, profile.proficiency_level)
    style_desc = _STYLE_LABELS.get(profile.learning_style, profile.learning_style)
    langs = "、".join(profile.preferred_languages) if profile.preferred_languages else "未指定"
    weaks = "、".join(profile.weak_points) if profile.weak_points else "暂无"
    notes = profile.memory_notes.strip() or _EMPTY_NOTES_PLACEHOLDER

    return (
        "# 学习者画像与长期记忆\n\n"
        "## 学习者基础画像\n"
        f"- **学习背景**：{profile.background.strip() or '未填写'}\n"
        f"- **核心学习目标**：{profile.learning_goal.strip() or '未填写'}\n"
        f"- **当前基础水平**：{level_desc}\n"
        f"- **偏好教学风格**：{style_desc}\n"
        f"- **熟悉/偏好语言**：{langs}\n"
        f"- **薄弱知识点**：{weaks}\n\n"
        f"{_MEMORY_HEADING}\n"
        f"{_MEMORY_START}\n"
        f"{notes}\n"
        f"{_MEMORY_END}\n"
    )


def extract_memory_notes(content: str) -> str | None:
    """从 AGENTS.md 文本中解析 Agent 维护的长期记忆段落。"""
    pattern = re.compile(
        rf"{re.escape(_MEMORY_START)}\s*(.*?)\s*{re.escape(_MEMORY_END)}",
        re.DOTALL,
    )
    match = pattern.search(content)
    if match:
        extracted = match.group(1).strip()
        return "" if extracted == _EMPTY_NOTES_PLACEHOLDER else extracted
    if _MEMORY_HEADING in content:
        _, _, tail = content.partition(_MEMORY_HEADING)
        extracted = tail.strip()
        return "" if extracted == _EMPTY_NOTES_PLACEHOLDER else extracted
    return None


_VALID_LEVELS = frozenset(get_args(ProficiencyLevel))
_VALID_STYLES = frozenset(get_args(LearningStyle))


def _normalize_level(value: str) -> ProficiencyLevel:
    """将数据库存储的熟练度归一化为合法枚举字面量。"""
    return cast(ProficiencyLevel, value) if value in _VALID_LEVELS else "intermediate"


def _normalize_style(value: str) -> LearningStyle:
    """将数据库存储的教学风格归一化为合法枚举字面量。"""
    return cast(LearningStyle, value) if value in _VALID_STYLES else "example_driven"


def _to_resp(profile: LearnerProfile) -> LearnerProfileResp:
    """将 LearnerProfile 记录转换为响应 DTO。"""
    return LearnerProfileResp(
        user_id=profile.user_id,
        background=profile.background,
        learning_goal=profile.learning_goal,
        proficiency_level=_normalize_level(profile.proficiency_level),
        learning_style=_normalize_style(profile.learning_style),
        preferred_languages=list(profile.preferred_languages or []),
        weak_points=list(profile.weak_points or []),
        memory_notes=profile.memory_notes,
        updated_at=profile.updated_at,
    )


async def _get_or_create(session: AsyncSession, user_id: str) -> LearnerProfile:
    """读取或懒创建用户的默认学习者画像记录（使用 SAVEPOINT 避免破坏外层事务）。"""
    profile = await session.get(LearnerProfile, user_id)
    if profile is not None:
        return profile
    profile = LearnerProfile(user_id=user_id, updated_at=utcnow())
    try:
        async with session.begin_nested():
            session.add(profile)
            await session.flush()
        return profile
    except IntegrityError:
        existing = await session.get(LearnerProfile, user_id)
        if existing is None:
            raise
        return existing


async def ensure_memory(session: AsyncSession, user_id: str, memory_root: Path) -> Path:
    """只在用户画像文件缺失时从数据库创建，不重复执行磁盘回写。"""
    path = user_agents_md_path(user_id, memory_root)
    if path.exists():
        return path
    profile = await _get_or_create(session, user_id)
    await session.commit()
    rendered = render_agents_md(profile).encode("utf-8")
    async with path_lock(path):
        if not path.exists():
            await asyncio.to_thread(write_atomic, path, rendered, private=True)
    return path


async def sync_memory_from_disk(
    session: AsyncSession,
    user_id: str,
    memory_root: Path,
) -> tuple[LearnerProfile, Path]:
    """确保用户 `AGENTS.md` 存在，并将运行期通过 `edit_file` 修改的记忆段落回写至 MySQL。"""
    path = user_agents_md_path(user_id, memory_root)
    profile = await _get_or_create(session, user_id)
    raw: str | None = None
    async with path_lock(path):
        if path.exists():
            raw = await asyncio.to_thread(path.read_text, encoding="utf-8")
        else:
            await asyncio.to_thread(write_atomic, path, render_agents_md(profile).encode("utf-8"), private=True)
    if raw is not None:
        notes = extract_memory_notes(raw)
        if notes is not None and notes != profile.memory_notes.strip():
            profile.memory_notes = notes
            profile.updated_at = utcnow()
            session.add(profile)
            await session.commit()
            logger.bind(user_id=user_id).info("同步长期记忆至数据库 chars={}", len(notes))
            return profile, path
    await session.commit()
    return profile, path


async def get_learner_profile(
    session: AsyncSession,
    user_id: str,
    memory_root: Path,
) -> LearnerProfileResp:
    """同步磁盘最新记忆后返回完整学习者画像。"""
    profile, _ = await sync_memory_from_disk(session, user_id, memory_root)
    return _to_resp(profile)


async def update_learner_profile(
    session: AsyncSession,
    user_id: str,
    req: LearnerProfileUpdateReq,
    memory_root: Path,
) -> LearnerProfileResp:
    """更新学习者画像并即时覆写 /memory/AGENTS.md 供下一轮 Agent 生效。"""
    path = user_agents_md_path(user_id, memory_root)
    profile = await _get_or_create(session, user_id)
    profile.background = req.background.strip()
    profile.learning_goal = req.learning_goal.strip()
    profile.proficiency_level = req.proficiency_level
    profile.learning_style = req.learning_style
    profile.preferred_languages = _clean_tags(req.preferred_languages, 20)
    profile.weak_points = _clean_tags(req.weak_points, 30)
    profile.memory_notes = req.memory_notes.strip()
    profile.updated_at = utcnow()
    session.add(profile)
    await session.commit()
    rendered = render_agents_md(profile).encode("utf-8")
    async with path_lock(path):
        await asyncio.to_thread(write_atomic, path, rendered, private=True)
    return _to_resp(profile)
