"""认证安全工具：密码哈希、JWT 签发与校验、协程级身份上下文。"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

import bcrypt
import jwt

from app.core.config import settings
from app.core.database import utcnow

if TYPE_CHECKING:
    from app.models import User


@dataclass(frozen=True)
class AuthIdentity:
    """已认证请求的用户身份快照。"""

    user_id: str
    username: str
    email: str


current_user_ctx: ContextVar[AuthIdentity | None] = ContextVar("current_user_ctx", default=None)


class AuthError(Exception):
    """认证失败业务异常。"""


def _jwt_secret() -> str:
    """读取 JWT 签名密钥，未配置时立即失败。"""
    if not settings.jwt_secret:
        raise RuntimeError("jwt.secret_key is required in server/config.yaml")
    return settings.jwt_secret


def hash_password(password: str) -> str:
    """使用 bcrypt 生成加盐密码哈希（显式限制 72 UTF-8 字节上限）。"""
    raw = password.encode("utf-8")
    if len(raw) > 72:
        raise ValueError("密码长度不能超过 72 字节")
    return bcrypt.hashpw(raw, bcrypt.gensalt()).decode("utf-8")


def verify_password(plain: str, hashed: str) -> bool:
    """校验明文密码与 bcrypt 哈希是否匹配。"""
    try:
        return bcrypt.checkpw(plain.encode("utf-8"), hashed.encode("utf-8"))
    except ValueError:
        return False


def create_token(user: User) -> str:
    """为用户签发 HS256 JWT Token。"""
    now = utcnow()
    expire = now + timedelta(days=settings.jwt_expire_days)
    payload = {
        "sub": user.id,
        "username": user.username,
        "email": user.email,
        "iat": int(now.timestamp()),
        "exp": int(expire.timestamp()),
    }
    return jwt.encode(payload, _jwt_secret(), algorithm=settings.jwt_algorithm)


def decode_token(token: str) -> AuthIdentity:
    """解码并验证 JWT Token，返回用户身份快照。"""
    # 密钥缺失属于服务端配置故障（RuntimeError），不应被吞掉伪装成 401。
    secret = _jwt_secret()
    try:
        payload = jwt.decode(token, secret, algorithms=[settings.jwt_algorithm])
        user_id = str(payload.get("sub") or "").strip()
        if not user_id:
            raise AuthError("无效的登录凭据")
        return AuthIdentity(
            user_id=user_id,
            username=str(payload.get("username") or ""),
            email=str(payload.get("email") or ""),
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("登录状态已过期，请重新登录") from exc
    except AuthError:
        raise
    except Exception as exc:
        raise AuthError("无效的登录凭据") from exc


def get_current_user() -> AuthIdentity:
    """从协程上下文提取已认证用户身份，缺失时抛出 AuthError。"""
    identity = current_user_ctx.get()
    if identity is None:
        raise AuthError("未登录或登录已过期")
    return identity
