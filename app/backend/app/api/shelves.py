"""书架与层管理、层位书单（V1.0 补齐）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..models import User
from ..services import shelves as shelf_service

router = APIRouter(tags=["shelves"])


class ShelfCreateRequest(BaseModel):
    code: str
    name: str | None = None
    levels: int | None = None


class ShelfUpdateRequest(BaseModel):
    name: str


@router.get("/shelves")
def list_shelves(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return shelf_service.list_shelves(db)


@router.post("/shelves")
def create_shelf(
    payload: ShelfCreateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """新增书架：code 为单个大写字母 A–Z；默认 3 层（可指定 1–5 层）。"""
    return shelf_service.create_shelf(db, user, payload.model_dump(), request_id=request_id)


@router.get("/shelves/levels/{code}")
def level_books(
    code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return shelf_service.level_books(db, code)


@router.patch("/shelves/{shelf_code}")
def update_shelf(
    shelf_code: str,
    payload: ShelfUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return shelf_service.update_shelf(db, user, shelf_code, payload.model_dump(), request_id=request_id)


@router.delete("/shelves/{shelf_code}")
def delete_shelf(
    shelf_code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """删除空书架（任一层有在架实体册时 409 SHELF_NOT_EMPTY）。"""
    return shelf_service.delete_shelf(db, user, shelf_code, request_id=request_id)


@router.post("/shelves/{shelf_code}/levels")
def add_level(
    shelf_code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """在末尾追加下一层（最多 5 层）。"""
    return shelf_service.add_level(db, user, shelf_code, request_id=request_id)


@router.delete("/shelves/{shelf_code}/levels/{level_code}")
def delete_level(
    shelf_code: str,
    level_code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """删除空层：有在架实体册 409 LEVEL_NOT_EMPTY；最少保留 3 层 409 MIN_LEVELS；删中间层后重编号并同步实体册。"""
    return shelf_service.delete_level(db, user, shelf_code, level_code, request_id=request_id)
