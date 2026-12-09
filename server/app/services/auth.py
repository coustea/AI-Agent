"""认证业务逻辑：注册、登录与当前用户资料查询。"""

from __future__ import annotations

import asyncio
import re

from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.security import create_token, hash_password, verify_password
from app.models import User
from app.schemas.auth import LoginReq, LoginResp, RegisterReq, UserResp

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


class EmailTakenError(Exception):
    """邮箱已被注册异常。"""


class InvalidCredentialsError(Exception):
    """邮箱或密码错误异常。"""


class UserDisabledError(Exception):
    """账号已禁用异常。"""


class UserNotFoundError(Exception):
    """用户不存在异常。"""


def _to_user_resp(user: User) -> UserResp:
    """将 User ORM 记录转为对外 DTO。"""
    return UserResp(id=user.id, username=user.username, email=user.email)


async def register(session: AsyncSession, req: RegisterReq) -> LoginResp:
    """校验注册信息、创建用户并签发 JWT Token。

    Args:
        session: 当前数据库会话。
        req: 用户提交的注册信息。

    Returns:
        登录凭据与用户基础资料。

    Raises:
        ValueError: 邮箱格式或用户名长度不合法。
        EmailTakenError: 邮箱已被注册。
    """
    email = req.email.strip().lower()
    if not _EMAIL_RE.match(email):
        raise ValueError("请输入有效的邮箱地址")
    username = req.username.strip()
    if len(username) < 2:
        raise ValueError("用户名长度不能少于 2 个字符")

    if len(req.password.encode("utf-8")) > 72:
        raise ValueError("密码长度不能超过 72 字节")

    existing = (await session.exec(select(User).where(User.email == email))).first()
    if existing is not None:
        raise EmailTakenError("该邮箱已被注册")

    password_hash = await asyncio.to_thread(hash_password, req.password)
    user = User(
        email=email,
        username=username,
        password_hash=password_hash,
        status=1,
    )
    session.add(user)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise EmailTakenError("该邮箱已被注册") from exc
    logger.bind(user_id=user.id).info("用户注册成功")
    return LoginResp(token=create_token(user), user=_to_user_resp(user))


async def login(session: AsyncSession, req: LoginReq) -> LoginResp:
    """校验邮箱与密码并签发 JWT Token。"""
    email = req.email.strip().lower()
    user = (await session.exec(select(User).where(User.email == email))).first()
    if user is None or not await asyncio.to_thread(verify_password, req.password, user.password_hash):
        raise InvalidCredentialsError("邮箱或密码错误")
    if user.status != 1:
        raise UserDisabledError("当前账号已被禁用")
    logger.bind(user_id=user.id).info("用户登录成功")
    return LoginResp(token=create_token(user), user=_to_user_resp(user))


async def get_profile(session: AsyncSession, user_id: str) -> UserResp:
    """按用户 ID 查询基础账号资料。"""
    user = await session.get(User, user_id)
    if user is None:
        raise UserNotFoundError("用户不存在")
    return _to_user_resp(user)
