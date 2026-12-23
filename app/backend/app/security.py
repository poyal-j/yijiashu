"""密码哈希、会话与登录限流。"""
from __future__ import annotations

import hashlib
import secrets
import threading
from datetime import datetime, timedelta, timezone
from urllib.parse import urlparse

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from .config import get_settings
from .constants import SESSION_COOKIE_NAME
from .db import utcnow
from .errors import AppError
from .models import AuthSession, User

_hasher = PasswordHasher()
_settings = get_settings()


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def verify_password(password: str, password_hash: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, InvalidHashError, ValueError):
        return False


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def create_session(
    db: Session,
    user: User,
    request: Request,
    *,
    ttl_days: int | None = None,
) -> tuple[AuthSession, str]:
    ttl = ttl_days if ttl_days is not None else _settings.session_ttl_days
    token = secrets.token_urlsafe(32)
    sess = AuthSession(
        user_id=user.id,
        token_hash=hash_token(token),
        expires_at=utcnow() + timedelta(days=ttl),
        ip=get_client_ip(request),
        user_agent=(request.headers.get("user-agent") or "")[:255] or None,
    )
    db.add(sess)
    db.flush()
    return sess, token


def get_client_ip(request: Request) -> str:
    cf = request.headers.get("cf-connecting-ip")
    if cf:
        return cf.strip()
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def should_use_secure_cookie(request: Request) -> bool:
    mode = (_settings.cookie_secure or "auto").strip().lower()
    if mode in {"1", "true", "yes", "on"}:
        return True
    if mode in {"0", "false", "no", "off"}:
        return False
    proto = (request.headers.get("x-forwarded-proto") or request.url.scheme or "").lower()
    return proto == "https"


def set_session_cookie(response: Response, token: str, request: Request, max_age: int | None = None) -> None:
    age = max_age if max_age is not None else _settings.session_ttl_days * 24 * 3600
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=age,
        httponly=True,
        secure=should_use_secure_cookie(request),
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response, request: Request) -> None:
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=should_use_secure_cookie(request),
        samesite="lax",
    )


def resolve_session(db: Session, token: str | None) -> tuple[AuthSession, User] | None:
    if not token:
        return None
    token_hash = hash_token(token)
    sess = db.scalar(select(AuthSession).where(AuthSession.token_hash == token_hash))
    if sess is None:
        return None
    now = utcnow()
    expires = sess.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if expires <= now:
        db.delete(sess)
        db.commit()
        return None
    user = db.get(User, sess.user_id)
    if user is None or not user.active:
        return None
    return sess, user


def validate_password_strength(password: str) -> None:
    if password is None or len(password) < 8:
        raise AppError(422, "WEAK_PASSWORD", "密码至少需要 8 位字符")
    if len(password) > 128:
        raise AppError(422, "WEAK_PASSWORD", "密码长度不能超过 128 位")


class LoginRateLimiter:
    """进程内登录限流：同一 IP + 账号 15 分钟内连续失败 5 次。"""

    def __init__(self, max_failures: int = 5, window_seconds: int = 15 * 60) -> None:
        self.max_failures = max_failures
        self.window_seconds = window_seconds
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now_ts: float) -> list[float]:
        cutoff = now_ts - self.window_seconds
        vals = [t for t in self._failures.get(key, []) if t > cutoff]
        if vals:
            self._failures[key] = vals
        else:
            self._failures.pop(key, None)
        return vals

    def assert_allowed(self, key: str) -> None:
        import time

        now_ts = time.monotonic()
        with self._lock:
            vals = self._prune(key, now_ts)
            if len(vals) >= self.max_failures:
                retry = max(1, int(self.window_seconds - (now_ts - vals[0])))
                raise AppError(
                    429,
                    "LOGIN_RATE_LIMITED",
                    f"登录失败次数过多，请 {max(1, retry // 60)} 分钟后再试",
                    {"retry_after_seconds": retry},
                    headers={"Retry-After": str(retry)},
                )

    def record_failure(self, key: str) -> None:
        import time

        now_ts = time.monotonic()
        with self._lock:
            vals = self._prune(key, now_ts)
            vals.append(now_ts)
            self._failures[key] = vals

    def reset(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


login_limiter = LoginRateLimiter()


def same_origin_allowed(request: Request) -> bool:
    """写请求的 Origin 若存在，必须与当前 Host 一致（同源部署）。"""
    origin = request.headers.get("origin")
    if not origin:
        return True
    host = request.headers.get("host") or ""
    try:
        o = urlparse(origin)
    except Exception:
        return False
    if o.netloc.lower() == host.lower():
        return True
    base = urlparse(_settings.app_base_url)
    if base.netloc and o.netloc.lower() == base.netloc.lower():
        return True
    return False
