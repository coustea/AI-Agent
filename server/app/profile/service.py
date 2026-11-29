"""学习者画像服务：MySQL learner_profiles 与每用户 /memory/AGENTS.md 双向同步。"""

from __future__ import annotations

import re
from pathlib import Path

from loguru import logger
from sqlmodel.ext.asyncio.session import AsyncSession

from app.chat.workspace import safe_join
from app.config import settings
from app.db import utcnow
from app.models import LearnerProfile
from app.profile.schemas import LearnerProfileResp, LearnerProfileUpdateReq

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


def user_agents_md_path(user_id: str, memory_root: Path | None = None) -> Path:
    """返回用户专属 AGENTS.md 物理路径（供 DeepAgents MemoryMiddleware 加载）。"""
    return safe_join(memory_root or settings.memory_dir, user_id) / "AGENTS.md"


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


def render_agents_md(profile: LearnerProfile) -> str:
    """将结构化学习画像与长期记忆笔记渲染为标准 AGENTS.md 正文。"""
    level_desc = _LEVEL_LABELS.get(profile.proficiency_level, profile.proficiency_level)
    style_desc = _STYLE_LABELS.get(profile.learning_style, profile.learning_style)
    langs = "、".join(profile.preferred_languages) if profile.preferred_languages else "未指定"
    weaks = "、".join(profile.weak_points) if profile.weak_points else "暂无"
    notes = (
        profile.memory_notes.strip()
        or "- 暂无记录（对话中发现长期学习偏好、薄弱点或纠正时请用 edit_file 追加在此处）"
    )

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
        return match.group(1).strip()
    if _MEMORY_HEADING in content:
        _, _, tail = content.partition(_MEMORY_HEADING)
        return tail.strip()
    return None


def _to_resp(profile: LearnerProfile) -> LearnerProfileResp:
    """将 LearnerProfile 记录转换为响应 DTO。"""
    level = (
        profile.proficiency_level if profile.proficiency_level in _LEVEL_LABELS else "intermediate"
    )
    style = profile.learning_style if profile.learning_style in _STYLE_LABELS else "example_driven"
    return LearnerProfileResp(
        user_id=profile.user_id,
        background=profile.background,
        learning_goal=profile.learning_goal,
        proficiency_level=level,  # type: ignore[arg-type]
        learning_style=style,  # type: ignore[arg-type]
        preferred_languages=list(profile.preferred_languages or []),
        weak_points=list(profile.weak_points or []),
        memory_notes=profile.memory_notes,
        updated_at=profile.updated_at,
    )


async def _get_or_create(session: AsyncSession, user_id: str) -> LearnerProfile:
    """读取或懒创建用户的默认学习者画像记录。"""
    profile = await session.get(LearnerProfile, user_id)
    if profile is not None:
        return profile
    profile = LearnerProfile(user_id=user_id, updated_at=utcnow())
    session.add(profile)
    await session.commit()
    await session.refresh(profile)
    return profile


async def ensure_memory(session: AsyncSession, user_id: str, memory_root: Path) -> Path:
    """只在用户画像文件缺失时从数据库创建，不重复执行磁盘回写。"""
    path = user_agents_md_path(user_id, memory_root)
    if not path.exists():
        profile = await _get_or_create(session, user_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_agents_md(profile), encoding="utf-8")
    return path


async def sync_memory_from_disk(
    session: AsyncSession,
    user_id: str,
    memory_root: Path | None = None,
) -> tuple[LearnerProfile, Path]:
    """确保用户 `AGENTS.md` 存在，并将运行期通过 `edit_file` 修改的记忆段落回写至 MySQL。"""
    profile = await _get_or_create(session, user_id)
    path = user_agents_md_path(user_id, memory_root)
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(render_agents_md(profile), encoding="utf-8")
        return profile, path

    raw = path.read_text(encoding="utf-8")
    notes = extract_memory_notes(raw)
    if notes is not None and notes != profile.memory_notes.strip():
        profile.memory_notes = notes
        profile.updated_at = utcnow()
        session.add(profile)
        await session.commit()
        await session.refresh(profile)
        logger.info("同步长期记忆至数据库 user_id={} chars={}", user_id, len(notes))
    return profile, path


async def get_learner_profile(
    session: AsyncSession,
    user_id: str,
    memory_root: Path | None = None,
) -> LearnerProfileResp:
    """同步磁盘最新记忆后返回完整学习者画像。"""
    profile, _ = await sync_memory_from_disk(session, user_id, memory_root)
    return _to_resp(profile)


async def update_learner_profile(
    session: AsyncSession,
    user_id: str,
    req: LearnerProfileUpdateReq,
    memory_root: Path | None = None,
) -> LearnerProfileResp:
    """更新学习者画像并即时覆写 /memory/AGENTS.md 供下一轮 Agent 生效。"""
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
    await session.refresh(profile)

    path = user_agents_md_path(user_id, memory_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_agents_md(profile), encoding="utf-8")
    return _to_resp(profile)
