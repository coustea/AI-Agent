"""认证接口请求与响应 DTO（对齐 Mentorly 前端契约）。"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class RegisterReq(BaseModel):
    """邮箱注册请求。"""

    username: str
    email: str
    password: str


class LoginReq(BaseModel):
    """邮箱登录请求。"""

    email: str
    password: str


class UserResp(BaseModel):
    """用户基础信息响应。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    username: str
    email: str


class LoginResp(BaseModel):
    """登录与注册成功返回载荷。"""

    token: str
    user: UserResp
    # 仅注册成功且默认 Key 创建成功时返回一次；登录与其他接口永不返回明文。
    default_api_key: str | None = None
