"""P0 验证接口。"""
from __future__ import annotations

from urllib.parse import quote

from fastapi import APIRouter, Depends, Response
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import AppError, not_found
from ..models import P0Batch, P0Sample, User
from ..schemas import P0BatchCreate, P0SampleCreate, P0SamplePatch
from ..services import p0 as p0_service
from ..services.audit import record_audit

router = APIRouter(tags=["p0"])


@router.get("/p0/batches")
def list_batches(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {"items": p0_service.list_batches(db)}


@router.post("/p0/batches")
def create_batch(
    payload: P0BatchCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    batch = p0_service.create_batch(db, payload.name, user)
    db.commit()
    items = p0_service.list_batches(db)
    item = next((b for b in items if b["id"] == batch.id), None)
    return {"batch": item}


@router.get("/p0/batches/{batch_id}")
def batch_detail(
    batch_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return p0_service.get_batch_detail(db, batch_id)


@router.post("/p0/batches/{batch_id}/sync-shelf")
def sync_shelf_batch(
    batch_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """按架层真实入库记录同步验证样本（只补新增书目，不改实体册与层内顺序）。"""
    batch = db.get(P0Batch, batch_id)
    if batch is None:
        raise not_found("P0 验证批次不存在")
    if p0_service.batch_mode(batch) != "shelf":
        raise AppError(422, "VALIDATION_ERROR", "该批次为 7 类抽样批次，不能按架层同步")
    level = p0_service.batch_shelf_level(batch)
    if not level:
        raise AppError(422, "VALIDATION_ERROR", "批次缺少架层信息")
    batch, info = p0_service.sync_shelf_validation_batch(db, level, user)
    db.commit()
    detail = p0_service.get_batch_detail(db, batch.id)
    detail["sync"] = info
    return detail


@router.post("/p0/batches/{batch_id}/samples")
def add_sample(
    batch_id: int,
    payload: P0SampleCreate,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    batch = db.get(P0Batch, batch_id)
    if batch is None:
        raise not_found("P0 验证批次不存在")
    if p0_service.batch_mode(batch) == "shelf":
        raise AppError(
            422,
            "VALIDATION_ERROR",
            "A01 入库验证批次由 A01 真实入库记录同步生成，不支持手动添加样本；请在 A01 连续录入后同步",
        )
    return p0_service.create_p0_sample(db, batch, payload.model_dump(), user)


@router.patch("/p0/samples/{sample_id}")
def patch_sample(
    sample_id: int,
    payload: P0SamplePatch,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    sample = db.get(P0Sample, sample_id)
    if sample is None:
        raise not_found("P0 样本不存在")
    data = payload.model_dump(exclude_unset=True)
    data["_fields_set"] = list(payload.model_fields_set)
    return p0_service.patch_sample(db, sample, data, user)


@router.delete("/p0/samples/{sample_id}")
def delete_sample(
    sample_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    sample = db.get(P0Sample, sample_id)
    if sample is None:
        raise not_found("P0 样本不存在")
    batch_id = sample.batch_id
    p0_service.delete_sample(db, sample, user)
    # 若删除了已核对样本导致不再满足 50 本目标，批次回到进行中
    detail = p0_service.get_batch_detail(db, batch_id)
    return {"ok": True, "batch_status": detail["batch"]["status"]}


def _attachment_name(batch_id: int, ext: str) -> str:
    cn = quote(f"P0验证记录-{batch_id}.{ext}")
    return f"attachment; filename=\"p0-validation-batch-{batch_id}.{ext}\"; filename*=UTF-8''{cn}"


@router.get("/p0/batches/{batch_id}/export.csv")
def export_csv(
    batch_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    detail = p0_service.get_batch_detail(db, batch_id)
    data = p0_service.export_csv_bytes(detail)
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": _attachment_name(batch_id, "csv"),
            "X-Content-Type-Options": "nosniff",
        },
    )


@router.get("/p0/batches/{batch_id}/export.xlsx")
def export_xlsx(
    batch_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    detail = p0_service.get_batch_detail(db, batch_id)
    data = p0_service.export_xlsx_bytes(detail)
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": _attachment_name(batch_id, "xlsx"),
            "X-Content-Type-Options": "nosniff",
        },
    )
