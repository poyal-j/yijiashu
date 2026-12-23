"""书架与层管理、层位书单（V1.0 补齐）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError, not_found
from ..models import ShelfLevel, User
from ..services import level_photo as level_photo_service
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


# ---------------------------------------------------------------------------
# V1.1 层位实拍照片
# ---------------------------------------------------------------------------
@router.get("/shelves/levels/{code}/photo")
def get_level_photo(
    code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """读取层位实拍照片（需登录；仅返回本层照片）。"""
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == str(code or "").strip().upper()))
    if level is None:
        raise not_found("架位不存在")
    path = level_photo_service.level_photo_path(level)
    if path is None or not path.exists():
        raise not_found("本层暂无照片")
    data = path.read_bytes()
    return Response(
        content=data,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "private, max-age=604800, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/shelves/levels/{code}/photo")
async def upload_level_photo(
    code: str,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """上传/更换层位照片（JPEG/PNG/WebP，≤12MB；服务端压缩为 JPEG，最长边 ≤1800）。"""
    settings = get_settings()
    max_bytes = int(getattr(settings, "cover_upload_max_bytes", 12 * 1024 * 1024))
    data = await file.read(max_bytes + 1)
    await file.close()
    if not data:
        raise AppError(422, "INVALID_LEVEL_PHOTO", "图片为空，请重新选择")
    if len(data) > max_bytes:
        limit_mb = max(1, max_bytes // (1024 * 1024))
        raise AppError(422, "LEVEL_PHOTO_TOO_LARGE", f"图片不能超过 {limit_mb}MB，请压缩或重新拍摄")
    result = level_photo_service.save_level_photo(db, user, code, data, request_id=request_id)
    return {"level": shelf_service.level_books(db, code), "photo_url": result["photo_url"]}


@router.delete("/shelves/levels/{code}/photo")
def delete_level_photo(
    code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """移除层位照片（不影响书目与书单）。"""
    level_photo_service.delete_level_photo(db, user, code, request_id=request_id)
    return {"level": shelf_service.level_books(db, code), "photo_url": None}
