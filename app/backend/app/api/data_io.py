"""Excel/CSV 导入预览/提交/错误行与藏书清单导出（V1.0 补齐）。"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, File, Form, Query, Response, UploadFile
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..config import get_settings
from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError
from ..models import User
from ..services import data_io as data_io_service

router = APIRouter(tags=["data-io"])

_MEDIA_XLSX = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"


def _attachment_name(filename_cn: str, filename_ascii: str) -> str:
    """Content-Disposition：ASCII 回退名 + RFC 5987 中文名（文件名含日期/中文）。"""
    return f"attachment; filename=\"{filename_ascii}\"; filename*=UTF-8''{quote(filename_cn)}"


async def _read_upload(file: UploadFile) -> bytes:
    """读取上传文件并做大小限制（默认 5MB，来自 import_max_bytes）。"""
    settings = get_settings()
    max_bytes = int(getattr(settings, "import_max_bytes", 5 * 1024 * 1024))
    data = await file.read(max_bytes + 1)
    await file.close()
    if not data:
        raise AppError(422, "IMPORT_EMPTY_FILE", "文件为空，请选择要导入的文件")
    if len(data) > max_bytes:
        limit_mb = max(1, max_bytes // (1024 * 1024))
        raise AppError(422, "IMPORT_TOO_LARGE", f"文件不能超过 {limit_mb}MB，请拆分后重试")
    return data


@router.get("/export")
def export_books(
    format: str = Query(default="xlsx", description="导出格式：xlsx 或 csv"),
    q: str | None = Query(default=None),
    filter_key: str = Query(default="all", alias="filter"),
    status: str | None = Query(default=None),
    category_l1: str | None = Query(default=None),
    shelf: str | None = Query(default=None),
    key_flag: bool | None = Query(default=None),
    has_ebook: bool | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """导出藏书清单（xlsx / CSV UTF-8 BOM）；筛选参数与 GET /api/editions 一致，不传=全部。"""
    output = data_io_service.export_file(
        db,
        {
            "format": format,
            "q": q,
            "filter": filter_key,
            "status": status,
            "category_l1": category_l1,
            "shelf": shelf,
            "key_flag": key_flag,
            "has_ebook": has_ebook,
        },
    )
    return Response(
        content=output["data"],
        media_type=output["media_type"],
        headers={
            "Content-Disposition": _attachment_name(output["filename_cn"], output["filename_ascii"]),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/import/template")
def import_template(user: User = Depends(get_current_user)):
    """下载导入模板（xlsx）：表头 + “填写说明”sheet（含示例行）。"""
    data = data_io_service.build_template_xlsx()
    return Response(
        content=data,
        media_type=_MEDIA_XLSX,
        headers={
            "Content-Disposition": _attachment_name("一架书-导入模板.xlsx", "yijiashu-import-template.xlsx"),
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.post("/import/preview")
async def preview_import(
    file: UploadFile = File(...),
    default_shelf_code: str | None = Form(default=None),
    # 兼容把默认层位放在 query string 的调用方式（契约推荐 form；两者同时传时 form 优先）
    default_shelf_code_query: str | None = Query(default=None, alias="default_shelf_code"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """解析 + 校验上传文件（不落库）：返回行数、有效行、错误行与预览行。"""
    data = await _read_upload(file)
    resolved_default_shelf = default_shelf_code or default_shelf_code_query or None
    # 解析/校验最多 2000 行，放到线程池避免阻塞事件循环
    return await run_in_threadpool(
        data_io_service.preview_import,
        db,
        file.filename or "import",
        data,
        default_shelf_code=resolved_default_shelf,
    )


@router.post("/import/commit")
async def commit_import(
    file: UploadFile = File(...),
    default_shelf_code: str | None = Form(default=None),
    default_shelf_code_query: str | None = Query(default=None, alias="default_shelf_code"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """逐行落库（错误行跳过并返回）：返回结果摘要、成功行结果与错误行（供错误 CSV 下载）。"""
    data = await _read_upload(file)
    resolved_default_shelf = default_shelf_code or default_shelf_code_query or None
    # 逐行写入最多 2000 行，放到线程池执行（导入间由服务内锁串行化）
    return await run_in_threadpool(
        data_io_service.commit_import,
        db,
        user,
        file.filename or "import",
        data,
        default_shelf_code=resolved_default_shelf,
        request_id=request_id,
    )
