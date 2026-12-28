"""认证接口请求与响应 DTO（对齐 Mentorly 前端契约）。"""

from __future__ import annotations

from typing import Annotated

from pydantic import BaseModel, ConfigDict, StringConstraints

UsernameField = Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=50)]
EmailField = Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=191)]
PasswordField = Annotated[str, StringConstraints(min_length=6, max_length=72)]


class RegisterReq(BaseModel):
    """邮箱注册请求。"""

    username: UsernameField
    email: EmailField
    password: PasswordField


class LoginReq(BaseModel):
    """邮箱登录请求。"""

    email: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=191)]
    password: Annotated[str, StringConstraints(min_length=1, max_length=72)]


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
