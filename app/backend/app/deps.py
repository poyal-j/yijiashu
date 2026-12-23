"""FastAPI 依赖。"""
from __future__ import annotations

from fastapi import Depends, Request
from sqlalchemy.orm import Session

from .constants import SESSION_COOKIE_NAME
from .db import get_db
from .errors import AppError
from .models import User
from .security import resolve_session


def get_request_id(request: Request) -> str:
    rid = getattr(request.state, "request_id", None)
    return rid or "-"


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
) -> User:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    resolved = resolve_session(db, token)
    if resolved is None:
        raise AppError(401, "UNAUTHENTICATED", "请先登录")
    _sess, user = resolved
    return user
