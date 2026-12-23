"""异步任务查询。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user
from ..errors import not_found
from ..models import Job, User
from ..services.serializers import job_dict

router = APIRouter(tags=["jobs"])


@router.get("/jobs")
def list_jobs(
    ids: str = Query(default=""),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    job_ids = []
    for part in ids.split(","):
        part = part.strip()
        if part.isdigit():
            job_ids.append(int(part))
    if not job_ids:
        return {"items": []}
    jobs = db.scalars(select(Job).where(Job.id.in_(job_ids)).order_by(Job.id)).all()
    return {"items": [job_dict(j) for j in jobs]}


@router.get("/jobs/{job_id}")
def get_job(
    job_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    job = db.get(Job, job_id)
    if job is None:
        raise not_found("任务不存在")
    return {"job": job_dict(job)}
