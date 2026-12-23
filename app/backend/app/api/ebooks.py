"""电子书：上传、鉴权读取、删除、电子版状态与补全清单（V1.0 补齐）。

- 写接口需登录 Cookie + `X-Yijiashu-Request: 1`；
- 文件流只经 `GET /api/ebooks/{id}/file` 登录鉴权读取（inline + Range），不挂静态目录；
- 错误统一 `{code, message, details?}`。
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, File, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import not_found
from ..models import User
from ..services import ebooks as ebook_service

router = APIRouter(tags=["ebooks"])


class EbookStatusUpdate(BaseModel):
    ebook_status: str = Field(min_length=1, max_length=32)


@router.get("/ebooks/completion")
def ebook_completion(
    status: str | None = Query(default=None, description="电子版状态筛选，可逗号分隔；留空=全部"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """电子书补全清单：counts 为全量统计，items 为当前筛选结果（重点优先、wanted、missing 等）。"""
    return ebook_service.list_completion(db, status)


@router.post("/editions/{edition_id}/ebooks")
def upload_edition_ebook(
    edition_id: int,
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """上传 PDF/EPUB 电子书；扩展名 + 文件头校验、大小限制、sha256 判重、随机名存储。"""
    # 同步端点：UploadFile.file 为 SpooledTemporaryFile，按块读取避免把 300MB 文件读入内存
    return ebook_service.upload_ebook(
        db,
        user,
        edition_id,
        file.file,
        file.filename,
        request_id=request_id,
    )


@router.patch("/editions/{edition_id}/ebook-status")
def patch_ebook_status(
    edition_id: int,
    payload: EbookStatusUpdate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """设置电子版状态：有文件时只能 have，无文件时不能 have。"""
    return ebook_service.set_ebook_status(
        db, user, edition_id, payload.ebook_status, request_id=request_id
    )


@router.get("/ebooks/{ebook_id}/file")
def get_ebook_file(
    ebook_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """登录鉴权读取电子书文件：inline、正确 MIME/文件名、私有缓存、支持 Range。"""
    ebook = ebook_service.get_ebook_or_404(db, ebook_id)
    path = ebook_service.ebook_file_path(ebook)
    if path is None:
        raise not_found("电子书文件不存在或已被移除")
    return FileResponse(
        path,
        media_type=ebook_service.ebook_media_type(ebook),
        filename=ebook_service.safe_download_filename(ebook),
        content_disposition_type="inline",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.delete("/ebooks/{ebook_id}")
def delete_ebook(
    ebook_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """删除电子书文件与记录；若书目已无文件且状态为 have，回退为 missing。"""
    return ebook_service.delete_ebook(db, user, ebook_id, request_id=request_id)
