"""模型目录与当前运行模型切换的 HTTP 数据模型。"""

from __future__ import annotations

from pydantic import BaseModel


class SelectModelReq(BaseModel):
    """选择后续聊天运行使用的已配置模型。"""

    model: str
