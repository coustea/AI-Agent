"""账号认证与用户模型 API Key 获取：注册、登录与基础账号资料查询。

默认 API Key 由 ModelGate 独占签发、加密保存和复用；每个用户的 API Key 仅归属本人，互不共享。
本模块只通过用户 JWT 调用网关管理接口，按当前用户获取其自己的 Key 明文；JWT 仅用于账号与
网关管理接口，不作为模型聊天凭据。
"""

from __future__ import annotations

import asyncio

from httpx import HTTPError
from loguru import logger
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.agent.llm import ModelGateError, gateway_http_client
from app.core.config import settings
from app.core.database import readonly_session
from app.core.logger import error_reason, redact_log
from app.core.security import create_token, hash_password, verify_password
from app.models import User
from app.schemas.auth import LoginReq, LoginResp, RegisterReq, UserResp


class EmailTakenError(Exception):
    """邮箱已被注册异常。"""


class InvalidCredentialsError(Exception):
    """邮箱或密码错误异常。"""


class UserDisabledError(Exception):
    """账号已禁用异常。"""


class UserNotFoundError(Exception):
    """用户不存在异常。"""


async def resolve_user_api_key(user_id: str) -> str:
    """以用户 JWT 请求 ModelGate 幂等复用或创建默认 Key，并只在内存返回明文。"""
    async with readonly_session() as session:
        user = await session.get(User, user_id)
        if user is None or user.status != 1:
            raise ModelGateError("用户不存在或已停用")
        # 沿用现有 JWT 有效期，只在本次管理请求中临时生成，不写入 Run、日志或缓存。
        token = create_token(user)
    url = f"{settings.model_gate.root_url}/api-keys/default"
    timeout = min(10.0, settings.model_gate.timeout_seconds)
    try:
        response = await gateway_http_client().post(
            url, headers={"Authorization": f"Bearer {token}"}, timeout=timeout,
        )
    except HTTPError as exc:
        logger.warning("ModelGate 默认 Key 接口连接失败；原因：{}", error_reason(exc))
        raise ModelGateError("模型服务连接失败，请稍后重试") from exc
    if response.status_code != 200:
        detail = response.text.strip().replace("\n", " ")[:200]
        logger.warning(
            "ModelGate 默认 Key 接口返回非 200 status_code={} detail={}",
            response.status_code, redact_log(detail),
        )
        raise ModelGateError("模型服务暂时不可用，请稍后重试")
    try:
        payload = response.json()
    except ValueError:
        payload = None
    data = payload.get("data") if isinstance(payload, dict) else None
    api_key = data.get("api_key") if isinstance(data, dict) else None
    if not isinstance(api_key, str):
        raise ModelGateError("ModelGate 返回的默认 API Key 响应格式无效")
    return api_key


async def register(
    session: AsyncSession,
    req: RegisterReq,
) -> LoginResp:
    """创建用户并提交后向 ModelGate 申请默认 API Key。

    Args:
        session: 当前数据库会话。
        req: 用户提交的注册信息。

    Returns:
        登录凭据、用户基础资料与一次性返回的默认 API Key。

    Raises:
        EmailTakenError: 邮箱已被注册。
    """
    email = req.email.strip().lower()
    username = req.username.strip()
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
    # 管理接口会查 users 表，必须先提交用户，再请求网关。
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        raise EmailTakenError("该邮箱已被注册") from exc
    default_key: str | None = None
    try:
        default_key = await resolve_user_api_key(user.id)
    except Exception as exc:
        # 注册已成功，网关暂不可用时由首次创建模型客户端重新申请。
        logger.bind(user_id=user.id).warning("注册时申请模型 Key 失败：{}", error_reason(exc))
    logger.bind(user_id=user.id).info("用户注册成功")
    return LoginResp(
        token=create_token(user),
        user=UserResp.model_validate(user),
        default_api_key=default_key,
    )


async def login(session: AsyncSession, req: LoginReq) -> LoginResp:
    """校验邮箱与密码并签发 JWT Token。"""
    email = req.email.strip().lower()
    user = (await session.exec(select(User).where(User.email == email))).first()
    if user is None or not await asyncio.to_thread(verify_password, req.password, user.password_hash):
        raise InvalidCredentialsError("邮箱或密码错误")
    if user.status != 1:
        raise UserDisabledError("当前账号已被禁用")
    logger.bind(user_id=user.id).info("用户登录成功")
    return LoginResp(token=create_token(user), user=UserResp.model_validate(user))


async def get_profile(session: AsyncSession, user_id: str) -> UserResp:
    """按用户 ID 查询基础账号资料。"""
    user = await session.get(User, user_id)
    if user is None:
        raise UserNotFoundError("用户不存在")
    return UserResp.model_validate(user)
