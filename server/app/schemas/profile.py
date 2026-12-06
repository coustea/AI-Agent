"""学习者画像 DTO 定义。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

ProficiencyLevel = Literal["beginner", "intermediate", "advanced"]
LearningStyle = Literal["code_first", "theory_first", "example_driven", "socratic"]


class LearnerProfileResp(BaseModel):
    """学习者画像与 Agent 记忆响应。"""

    user_id: str
    background: str
    learning_goal: str
    proficiency_level: ProficiencyLevel
    learning_style: LearningStyle
    preferred_languages: list[str]
    weak_points: list[str]
    memory_notes: str
    updated_at: datetime


class LearnerProfileUpdateReq(BaseModel):
    """更新学习者画像与长期记忆请求。"""

    background: str = Field(default="", max_length=200)
    learning_goal: str = Field(default="", max_length=1000)
    proficiency_level: ProficiencyLevel = "intermediate"
    learning_style: LearningStyle = "example_driven"
    preferred_languages: list[str] = Field(default_factory=list, max_length=20)
    weak_points: list[str] = Field(default_factory=list, max_length=30)
    memory_notes: str = Field(default="", max_length=8000)
