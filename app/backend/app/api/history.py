"""操作记录：按书目/全局查询操作人、时间与变更摘要（V1.0 补齐）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user
from ..models import User
from ..services import history as history_service

router = APIRouter(tags=["history"])


@router.get("/editions/{edition_id}/history")
def edition_history(
    edition_id: int,
    limit: int = Query(default=100, ge=1, le=500),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """书目历史：含书目本身、全部复本（含已卖出）、电子书及 after_json.edition_id 相关审计。"""
    return history_service.edition_history(db, edition_id, limit=limit)


@router.get("/history")
def global_history(
    limit: int = Query(default=100, ge=1, le=500),
    before_id: int | None = Query(default=None, ge=1),
    action: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """全局最近修改：排除 auth.*；action 支持精确/逗号多值/前缀通配/类别键（scan/move/sell/...）。"""
    return history_service.global_history(db, limit=limit, before_id=before_id, action=action)
