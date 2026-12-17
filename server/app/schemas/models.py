"""模型目录与当前运行模型切换的 HTTP 数据模型。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field


class SelectModelReq(BaseModel):
    """选择后续聊天运行使用的 ModelGate 模型。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    model: str = Field(min_length=1, max_length=191)
