"""V1.2 书架拍照整理 API：任务、照片/裁剪、识别、校对、缺失、应用、撤销。"""
from __future__ import annotations

from fastapi import APIRouter, Body, Depends, File, Form, Query, UploadFile
from fastapi.responses import Response
from sqlalchemy.orm import Session

from ..config import get_settings
from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError
from ..models import User
from ..services import rearrange as service

router = APIRouter(tags=["rearrange"])


@router.get("/rearrange/status")
def rearrange_status(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.status_info(db)


@router.post("/rearrange/scope-preview")
def rearrange_scope_preview(
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.preview_scope(db, payload)


@router.get("/rearrange/tasks")
def rearrange_tasks(
    limit: int = Query(30, ge=1, le=100),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.list_tasks(db, limit=limit)


@router.post("/rearrange/tasks")
def rearrange_create_task(
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.create_task(db, user, payload, request_id=request_id)


@router.get("/rearrange/tasks/{task_id}")
def rearrange_get_task(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return service.get_task(db, task_id)


@router.post("/rearrange/tasks/{task_id}/photos")
async def rearrange_add_photo(
    task_id: int,
    target_level_code: str = Form(...),
    crop: str | None = Form(None),
    file: UploadFile = File(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    data = await file.read()
    if len(data) > get_settings().rearrange_max_photo_bytes:
        raise AppError(413, "REARRANGE_PHOTO_TOO_LARGE", "照片过大，请压缩后重试（建议手机原图或 2–5MB）")
    return service.add_photo(db, user, task_id, target_level_code, data, crop=crop, request_id=request_id)


@router.patch("/rearrange/tasks/{task_id}/photos/{photo_id}")
def rearrange_update_photo(
    task_id: int,
    photo_id: int,
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.update_photo(db, user, task_id, photo_id, payload, request_id=request_id)


@router.delete("/rearrange/tasks/{task_id}/photos/{photo_id}")
def rearrange_delete_photo(
    task_id: int,
    photo_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.delete_photo(db, user, task_id, photo_id, request_id=request_id)


@router.get("/rearrange/tasks/{task_id}/photos/{photo_id}/image")
def rearrange_photo_image(
    task_id: int,
    photo_id: int,
    kind: str = Query("crop"),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    path, cache = service.photo_file(db, task_id, photo_id, kind)
    return Response(content=path.read_bytes(), media_type="image/jpeg", headers={"Cache-Control": cache})


@router.post("/rearrange/tasks/{task_id}/levels/{level_code}/rebuild")
def rearrange_rebuild_level(
    task_id: int,
    level_code: str,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.rebuild_level_slots(db, user, task_id, level_code, request_id=request_id)


@router.post("/rearrange/tasks/{task_id}/photos/{photo_id}/recognize")
def rearrange_recognize_photo(
    task_id: int,
    photo_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.recognize_photo(db, user, task_id, photo_id, request_id=request_id)


@router.get("/rearrange/tasks/{task_id}/search")
def rearrange_search(
    task_id: int,
    q: str = Query(""),
    mode: str = Query("all"),
    limit: int = Query(20, ge=1, le=50),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    task = service._task_or_404(db, task_id)  # noqa: SLF001
    return service.search_editions(db, task, q, mode=mode, limit=limit)


@router.post("/rearrange/tasks/{task_id}/slots")
def rearrange_insert_slot(
    task_id: int,
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.insert_slot(db, user, task_id, payload, request_id=request_id)


@router.patch("/rearrange/tasks/{task_id}/slots/{slot_id}")
def rearrange_update_slot(
    task_id: int,
    slot_id: int,
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.update_slot(db, user, task_id, slot_id, payload, request_id=request_id)


@router.delete("/rearrange/tasks/{task_id}/slots/{slot_id}")
def rearrange_delete_slot(
    task_id: int,
    slot_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.delete_slot(db, user, task_id, slot_id, request_id=request_id)


@router.post("/rearrange/tasks/{task_id}/order")
def rearrange_order_slots(
    task_id: int,
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.reorder_slots(db, user, task_id, payload, request_id=request_id)


@router.post("/rearrange/tasks/{task_id}/missing/{copy_id}/resolve")
def rearrange_resolve_missing(
    task_id: int,
    copy_id: int,
    payload: dict = Body(...),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.resolve_missing(db, user, task_id, copy_id, payload, request_id=request_id)


@router.post("/rearrange/tasks/{task_id}/apply")
def rearrange_apply(
    task_id: int,
    payload: dict | None = Body(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.apply_task(db, user, task_id, payload or {}, request_id=request_id)


@router.post("/rearrange/tasks/{task_id}/undo")
def rearrange_undo(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.undo_task(db, user, task_id, request_id=request_id)


@router.post("/rearrange/tasks/{task_id}/cancel")
def rearrange_cancel(
    task_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return service.cancel_task(db, user, task_id, request_id=request_id)
