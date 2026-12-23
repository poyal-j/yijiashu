"""扫码相关接口：查重、会话、提交、撤销、封存、新增复本。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError
from ..models import User
from ..schemas import CopyCreate, ScanEntryCreate, ScanSessionCreate
from ..services import scan as scan_service

router = APIRouter(tags=["scan"])


@router.get("/scan/check")
def scan_check(
    isbn: str | None = Query(default=None),
    raw_barcode: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    raw = isbn if isbn is not None else raw_barcode
    if raw is None or not str(raw).strip():
        raise AppError(422, "VALIDATION_ERROR", "请提供 ISBN 或条码内容")
    return scan_service.check_isbn(db, raw)


@router.post("/scan/sessions")
def create_scan_session(
    payload: ScanSessionCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return scan_service.create_session(db, user, payload.model_dump(), request_id=request_id)


@router.post("/scan/entries")
def submit_scan_entry(
    payload: ScanEntryCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return scan_service.submit_entry(db, user, payload.model_dump(), request_id=request_id)


@router.post("/scan/sessions/{session_id}/undo")
def undo_scan(
    session_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return scan_service.undo_last(db, user, session_id, request_id=request_id)


@router.post("/scan/sessions/{session_id}/finish")
def finish_scan(
    session_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return scan_service.finish_session(db, user, session_id, request_id=request_id)


@router.post("/editions/{edition_id}/copies")
def add_copy(
    edition_id: int,
    payload: CopyCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return scan_service.add_copy(db, user, edition_id, payload.model_dump(), request_id=request_id)
