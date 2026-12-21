"""学习者画像与知识图谱的数据契约。"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_validator

ProfileNodeStatus = Literal["mastered", "learning", "weak"]
ProfileEdgeRelation = Literal["prerequisite", "related", "contrasts"]

_LIST_LIMITS = {
    "learning_goals": 5,
    "explanation_preferences": 5,
    "preferred_languages": 10,
}
_ITEM_LIMIT = 80
_TEXT_LIMIT = 300


class ProfileGraphNode(BaseModel):
    """学习画像图谱中的知识点节点。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=80)
    status: ProfileNodeStatus
    is_current_focus: bool = False
    note: str = Field(default="", max_length=160)


class ProfileGraphEdge(BaseModel):
    """知识点之间的关系边。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    id: str = Field(min_length=1, max_length=128)
    source: str = Field(min_length=1, max_length=64)
    target: str = Field(min_length=1, max_length=64)
    relation: ProfileEdgeRelation


class LearnerProfileGraph(BaseModel):
    """学习画像知识图谱；节点和关系均以语义标识交流，不包含布局坐标。"""

    model_config = ConfigDict(extra="forbid")

    nodes: list[ProfileGraphNode] = Field(default_factory=list, max_length=30)
    edges: list[ProfileGraphEdge] = Field(default_factory=list, max_length=60)

    @model_validator(mode="after")
    def validate_graph(self) -> LearnerProfileGraph:
        """校验节点唯一、关注数量、边引用、非自环和重复关系。"""
        node_ids = [node.id for node in self.nodes]
        if len(node_ids) != len(set(node_ids)):
            raise ValueError("图谱节点 id 必须唯一")
        if sum(1 for node in self.nodes if node.is_current_focus) > 3:
            raise ValueError("当前关注节点最多 3 个")
        known = set(node_ids)
        edge_ids: set[str] = set()
        relations: set[tuple[str, str, str]] = set()
        for edge in self.edges:
            if edge.id in edge_ids:
                raise ValueError("图谱边 id 必须唯一")
            edge_ids.add(edge.id)
            if edge.source not in known or edge.target not in known:
                raise ValueError("图谱边必须引用已存在节点")
            if edge.source == edge.target:
                raise ValueError("图谱边不能自环")
            relation_key = (edge.source, edge.target, edge.relation)
            if relation_key in relations:
                raise ValueError("图谱不能包含重复关系")
            relations.add(relation_key)
        return self


class LearnerProfileData(BaseModel):
    """学习画像正文：摘要、稳定教学信息与知识图谱。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    summary: str = Field(default="", max_length=_TEXT_LIMIT)
    learning_goals: list[str] = Field(
        default_factory=list, max_length=_LIST_LIMITS["learning_goals"],
    )
    background: str = Field(default="", max_length=_TEXT_LIMIT)
    explanation_preferences: list[str] = Field(
        default_factory=list, max_length=_LIST_LIMITS["explanation_preferences"],
    )
    preferred_languages: list[str] = Field(
        default_factory=list, max_length=_LIST_LIMITS["preferred_languages"],
    )
    graph: LearnerProfileGraph = Field(default_factory=LearnerProfileGraph)

    @field_validator("summary", "background", mode="before")
    @classmethod
    def trim_text(cls, value: object) -> object:
        """限制生成文本长度，避免模型超长输出破坏响应契约。"""
        if isinstance(value, str):
            return value.strip()[:_TEXT_LIMIT]
        return value

    @field_validator("learning_goals", "explanation_preferences", "preferred_languages", mode="before")
    @classmethod
    def normalize_items(cls, value: object, info: ValidationInfo) -> object:
        """清理标签列表：去空白、去空项、保序去重并按字段上限截断。"""
        if not isinstance(value, list):
            return value
        limit = _LIST_LIMITS[info.field_name]
        result: list[str] = []
        seen: set[str] = set()
        for raw in value:
            if not isinstance(raw, str):
                continue
            item = raw.strip()[:_ITEM_LIMIT]
            key = item.casefold()
            if not item or key in seen:
                continue
            seen.add(key)
            result.append(item)
            if len(result) >= limit:
                break
        return result


class LearnerProfileResp(LearnerProfileData):
    """对外返回的只读学习画像，附带最后更新时间。"""

    updated_at: datetime
