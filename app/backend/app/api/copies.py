"""实体册操作：移动位置、层内排序、卖出、重新上架、分册标签（V1.0 补齐）。"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..models import User
from ..schemas import CopySplitRequest
from ..services import copies as copy_service
from ..services import volumes as volume_service

router = APIRouter(tags=["copies"])


class CopyMoveRequest(BaseModel):
    shelf_level_code: str


class CopyReorderRequest(BaseModel):
    direction: Literal["up", "down"]


class CopySellRequest(BaseModel):
    note: str | None = None


class CopyReshelveRequest(BaseModel):
    shelf_level_code: str


class CopyPatchRequest(BaseModel):
    volume_label: str | None = None


@router.patch("/copies/{copy_id}")
def patch_copy(
    copy_id: int,
    payload: CopyPatchRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """设置/清空单个实体册的分册标签（不改状态/位置；≤64 字；null 或空串=清空）。"""
    data = payload.model_dump(exclude_unset=True)
    return copy_service.edit_copy(db, user, copy_id, data, request_id=request_id)


@router.post("/copies/{copy_id}/move")
def move_copy(
    copy_id: int,
    payload: CopyMoveRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """仅 on_shelf：从源层移除并追加到目标层末尾；源/目标层重排 1..N。"""
    return copy_service.move_copy(db, user, copy_id, payload.model_dump(), request_id=request_id)


@router.post("/copies/{copy_id}/reorder")
def reorder_copy(
    copy_id: int,
    payload: CopyReorderRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """仅 on_shelf：与相邻副本交换（up/down）；到顶/到底返回 409 STATE_CONFLICT。"""
    return copy_service.reorder_copy(db, user, copy_id, payload.direction, request_id=request_id)


@router.post("/copies/{copy_id}/sell")
def sell_copy(
    copy_id: int,
    payload: CopySellRequest | None = None,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """仅 on_shelf：标记已卖出，记录原位置/时间/备注，源层重排。"""
    data = payload.model_dump() if payload is not None else {}
    return copy_service.sell_copy(db, user, copy_id, data, request_id=request_id)


@router.post("/copies/{copy_id}/reshelve")
def reshelve_copy(
    copy_id: int,
    payload: CopyReshelveRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """仅 sold：必须指定存在层位；追加到目标层末尾，保留原位置记录，清空售出信息。"""
    return copy_service.reshelve_copy(db, user, copy_id, payload.model_dump(), request_id=request_id)


@router.post("/copies/{copy_id}/split")
def split_copy(
    copy_id: int,
    payload: CopySplitRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """把现有复本拆为独立分册书目（同 ISBN、同套装，保留原状态/架位/层内顺序）。"""
    return volume_service.split_copy(
        db, user, copy_id, payload.model_dump(exclude_unset=True), request_id=request_id
    )
