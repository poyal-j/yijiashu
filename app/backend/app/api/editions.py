"""书目检索、详情、编辑、重新获取、重点标记与封面。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Query, Response, UploadFile
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError, not_found
from ..models import User
from ..schemas import (
    EditionDeleteRequest,
    EditionPatch,
    KeyToggleRequest,
    ManualEditionCreate,
    VolumeCreateRequest,
)
from ..services import edition_delete as edition_delete_service
from ..services import editions as edition_service
from ..services import volumes as volume_service
from ..services.cover import ensure_cover_thumbnail

router = APIRouter(tags=["editions"])


@router.get("/editions")
def list_editions(
    q: str | None = Query(default=None),
    filter_key: str = Query(default="all", alias="filter"),
    status: str | None = Query(default=None),
    category_l1: str | None = Query(default=None),
    shelf: str | None = Query(default=None),
    key_flag: bool | None = Query(default=None),
    has_ebook: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return edition_service.list_editions(
        db,
        {
            "q": q,
            "filter": filter_key,
            "status": status,
            "category_l1": category_l1,
            "shelf": shelf,
            "key_flag": key_flag,
            "has_ebook": has_ebook,
            "page": page,
            "page_size": page_size,
        },
    )


@router.post("/editions/manual")
def create_manual_edition(
    payload: ManualEditionCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """无 ISBN 图书手动入库：用户填写书目信息并追加到指定架层（不联网查询、不伪造 ISBN）。"""
    return edition_service.create_manual_edition(db, user, payload.model_dump(), request_id=request_id)


@router.get("/editions/{edition_id}")
def get_edition(
    edition_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return edition_service.get_detail(db, edition_id)


@router.post("/editions/{edition_id}/volumes")
def create_edition_volume(
    edition_id: int,
    payload: VolumeCreateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """同一 ISBN 的套书分册：新建独立分册书目（同套装）并在目标层新增一册实体册。"""
    return volume_service.create_volume(
        db, user, edition_id, payload.model_dump(exclude_unset=True), request_id=request_id
    )


@router.delete("/editions/{edition_id}")
def delete_edition(
    edition_id: int,
    payload: EditionDeleteRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """彻底删除书目（含全部实体册/电子书/封面/查询记录）；需输入「删除」确认，保留操作审计。"""
    return edition_delete_service.delete_edition(
        db, user, edition_id, payload.confirm, request_id=request_id
    )


@router.post("/editions/{edition_id}/delete")
def delete_edition_via_post(
    edition_id: int,
    payload: EditionDeleteRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """同 DELETE /editions/{id} 的 POST 别名：部分手机 WebView/隧道代理会拒绝带 body 的 DELETE（400）。"""
    return edition_delete_service.delete_edition(
        db, user, edition_id, payload.confirm, request_id=request_id
    )


@router.patch("/editions/{edition_id}")
def patch_edition(
    edition_id: int,
    payload: EditionPatch,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    data = payload.model_dump(exclude_unset=True)
    return edition_service.patch_edition(db, user, edition_id, data, request_id=request_id)


@router.post("/editions/{edition_id}/refresh")
def refresh_edition(
    edition_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return edition_service.refresh_edition(db, user, edition_id, request_id=request_id)


@router.post("/editions/{edition_id}/key")
def set_key(
    edition_id: int,
    payload: KeyToggleRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return {"edition": edition_service.set_key_flag(db, user, edition_id, payload.key_flag, request_id=request_id)}


@router.post("/editions/{edition_id}/cover")
async def upload_edition_cover(
    edition_id: int,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """用户上传/拍摄封面；仅接受真实图片，保存后版本 +1（缓存刷新）。"""
    settings = get_settings()
    max_bytes = int(getattr(settings, "cover_upload_max_bytes", 12 * 1024 * 1024))
    data = await file.read(max_bytes + 1)
    await file.close()
    if not data:
        raise AppError(422, "INVALID_COVER_IMAGE", "图片为空，请重新选择")
    if len(data) > max_bytes:
        limit_mb = max(1, max_bytes // (1024 * 1024))
        raise AppError(422, "COVER_TOO_LARGE", f"图片不能超过 {limit_mb}MB，请压缩或重新拍摄")
    return {"edition": edition_service.upload_edition_cover(db, user, edition_id, data, request_id=request_id)}


@router.delete("/editions/{edition_id}/cover")
def delete_edition_cover(
    edition_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return {"edition": edition_service.remove_edition_cover(db, user, edition_id, request_id=request_id)}


@router.get("/covers/{edition_id}")
def get_cover(
    edition_id: int,
    size: str | None = Query(default=None, description="thumb=列表/卡片缩略图（≤300px）；默认原图"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    found = edition_service.get_cover_path(db, edition_id)
    if found is None:
        raise not_found("暂无封面")
    path, media = found
    variant = (size or "").strip().lower()
    if variant not in ("", "thumb"):
        raise AppError(422, "VALIDATION_ERROR", "不支持的封面尺寸（仅支持 thumb 或不传）", {"field": "size"})
    if variant == "thumb":
        # 列表/卡片小图：按需生成并缓存到 covers/thumbs，显著减少移动网络/隧道传输量
        target = get_settings().covers_path / "thumbs" / f"{path.stem}_w300.jpg"
        path = ensure_cover_thumbnail(path, target, max_width=300)
        media = "image/jpeg"
    data = path.read_bytes()
    return Response(
        content=data,
        media_type=media,
        headers={
            # URL 带版本/封面摘要（h），封面变化即换 URL，可安全长缓存（仅浏览器私有缓存，不进 SW）
            "Cache-Control": "private, max-age=604800, immutable",
            "X-Content-Type-Options": "nosniff",
        },
    )
