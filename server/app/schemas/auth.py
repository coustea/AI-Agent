"""认证接口请求与响应 DTO（对齐 Mentorly 前端契约）。"""

from __future__ import annotations

from pydantic import BaseModel, Field


class RegisterReq(BaseModel):
    """邮箱注册请求。"""

    username: str = Field(min_length=2, max_length=50)
    email: str = Field(min_length=5, max_length=100)
    password: str = Field(min_length=6, max_length=80)


class LoginReq(BaseModel):
    """邮箱登录请求。"""

    email: str = Field(min_length=3, max_length=100)
    password: str = Field(min_length=1, max_length=80)


class UserResp(BaseModel):
    """用户基础信息响应。"""

    id: str
    username: str
    email: str


class LoginResp(BaseModel):
    """登录与注册成功返回载荷。"""

    token: str
    user: UserResp
