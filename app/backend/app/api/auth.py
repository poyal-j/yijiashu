"""账号、登录、成员管理。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from ..constants import SESSION_COOKIE_NAME
from ..deps import get_current_user, get_request_id
from ..db import get_db
from ..errors import AppError, conflict, not_found
from ..models import AuthSession, User
from ..schemas import ChangePasswordRequest, LoginRequest, MemberCreateRequest, MemberUpdateRequest
from ..security import (
    clear_session_cookie,
    create_session,
    get_client_ip,
    hash_password,
    login_limiter,
    resolve_session,
    set_session_cookie,
    validate_password_strength,
    verify_password,
)
from ..services.audit import record_audit

router = APIRouter(tags=["auth"])


def user_dict(user: User) -> dict:
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name,
        "active": user.active,
        "created_at": user.created_at,
    }


@router.post("/auth/login")
def login(
    payload: LoginRequest,
    request: Request,
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    username = payload.username.strip().lower()
    key = f"{get_client_ip(request)}:{username}"
    login_limiter.assert_allowed(key)

    user = db.scalar(select(User).where(func.lower(User.username) == username))
    if user is None or not user.active or not verify_password(payload.password, user.password_hash):
        login_limiter.record_failure(key)
        raise AppError(401, "INVALID_CREDENTIALS", "账号或密码不正确")

    login_limiter.reset(key)
    sess, token = create_session(db, user, request)
    record_audit(db, user.id, "auth.login", "user", user.id, request_id=request_id)
    db.commit()

    resp = JSONResponse(content=jsonable_encoder({"user": user_dict(user)}))
    set_session_cookie(resp, token, request)
    return resp


@router.post("/auth/logout")
def logout(
    request: Request,
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    token = request.cookies.get(SESSION_COOKIE_NAME)
    resolved = resolve_session(db, token)
    if resolved is not None:
        sess, user = resolved
        record_audit(db, user.id, "auth.logout", "user", user.id, request_id=request_id)
        db.delete(sess)
        db.commit()
    resp = JSONResponse(content={"ok": True})
    clear_session_cookie(resp, request)
    return resp


@router.get("/auth/me")
def me(user: User = Depends(get_current_user)):
    return {"user": user_dict(user)}


@router.post("/auth/change-password")
def change_password(
    payload: ChangePasswordRequest,
    request: Request,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    if not verify_password(payload.current_password, user.password_hash):
        raise AppError(400, "INVALID_PASSWORD", "当前密码不正确")
    validate_password_strength(payload.new_password)
    user.password_hash = hash_password(payload.new_password)
    # 其他会话全部失效，然后为当前请求重新签发会话
    db.execute(delete(AuthSession).where(AuthSession.user_id == user.id))
    db.flush()
    _sess, token = create_session(db, user, request)
    record_audit(db, user.id, "auth.change_password", "user", user.id, request_id=request_id)
    db.commit()
    resp = JSONResponse(content={"ok": True})
    set_session_cookie(resp, token, request)
    return resp


@router.get("/members")
def list_members(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    members = db.scalars(select(User).order_by(User.id)).all()
    return {"items": [user_dict(m) for m in members]}


@router.post("/members")
def create_member(
    payload: MemberCreateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    username = payload.username.strip().lower()
    if db.scalar(select(User).where(func.lower(User.username) == username)) is not None:
        raise conflict("USERNAME_EXISTS", "该账号名已存在")
    validate_password_strength(payload.password)
    member = User(
        username=username,
        display_name=payload.display_name.strip(),
        password_hash=hash_password(payload.password),
        active=True,
    )
    db.add(member)
    db.flush()
    record_audit(db, user.id, "member.create", "user", member.id, after={"username": username}, request_id=request_id)
    db.commit()
    return {"user": user_dict(member)}


@router.patch("/members/{member_id}")
def update_member(
    member_id: int,
    payload: MemberUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    member = db.get(User, member_id)
    if member is None:
        raise not_found("成员不存在")
    fields_set = payload.model_fields_set
    before = {"display_name": member.display_name, "active": member.active}
    if "display_name" in fields_set and payload.display_name:
        member.display_name = payload.display_name.strip()
    if "active" in fields_set and payload.active is not None:
        if member.id == user.id and payload.active is False:
            raise conflict("CANNOT_DEACTIVATE_SELF", "不能停用当前登录的账号")
        member.active = payload.active
        if not payload.active:
            db.execute(delete(AuthSession).where(AuthSession.user_id == member.id))
    if "password" in fields_set and payload.password:
        validate_password_strength(payload.password)
        member.password_hash = hash_password(payload.password)
        db.execute(delete(AuthSession).where(AuthSession.user_id == member.id))
    member.updated_at = member.updated_at
    db.flush()
    record_audit(
        db,
        user.id,
        "member.update",
        "user",
        member.id,
        before=before,
        after={"display_name": member.display_name, "active": member.active},
        request_id=request_id,
    )
    db.commit()
    return {"user": user_dict(member)}
