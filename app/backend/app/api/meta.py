"""元信息、统计与健康检查。"""
from __future__ import annotations

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import APP_VERSION, P0_SAMPLE_TYPES, P0_TARGET_TOTAL
from ..db import get_db, utcnow
from ..deps import get_current_user
from ..models import Category, User
from ..seed import SEED_MEMBERS
from ..services.budget import ai_settings_payload, get_ai_settings
from ..services.ai_key import key_configured
from ..services.editions import stats_overview
from ..services.p0 import get_active_batch, list_batches

router = APIRouter(tags=["meta"])


def _taxonomy(db: Session) -> list[dict]:
    roots = list(
        db.scalars(
            select(Category).where(Category.parent_id.is_(None)).order_by(Category.sort_order, Category.id)
        ).all()
    )
    out = []
    for root in roots:
        children = list(
            db.scalars(
                select(Category)
                .where(Category.parent_id == root.id)
                .order_by(Category.sort_order, Category.id)
            ).all()
        )
        out.append(
            {
                "id": root.id,
                "name": root.name,
                "children": [{"id": c.id, "name": c.name} for c in children],
            }
        )
    return out


def _p0_summary(db: Session) -> dict:
    if not get_settings().p0_validation_enabled:
        return {"enabled": False, "active_batch": None, "target_total": P0_TARGET_TOTAL}
    batches = list_batches(db)
    active = next((b for b in batches if b["status"] == "active"), batches[0] if batches else None)
    if active is None:
        return {"enabled": True, "active_batch": None, "target_total": P0_TARGET_TOTAL}
    target = int(active.get("target_total") or 0)
    return {
        "enabled": True,
        "active_batch": {
            "id": active["id"],
            "name": active["name"],
            "status": active["status"],
            "mode": active.get("mode") or "category",
            "shelf_level_code": active.get("shelf_level_code"),
            "verified_count": active["verified_count"],
            "total_samples": active["total_samples"],
            "target_total": target,
        },
        "target_total": target,
    }


@router.get("/meta/public")
def meta_public():
    settings = get_settings()
    creds = []
    if settings.dev_show_credentials and not settings.is_production:
        creds = [
            {"username": u, "display_name": n, "password": settings.seed_member_password}
            for u, n in SEED_MEMBERS
        ]
    return {
        "app_name": settings.app_name,
        "version": APP_VERSION,
        "environment": settings.app_env,
        "dev_credentials": creds,
    }


@router.get("/meta")
def meta(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    settings = get_settings()
    ai = get_ai_settings(db)
    stats = stats_overview(db)
    p0 = _p0_summary(db)
    return {
        "app_name": settings.app_name,
        "version": APP_VERSION,
        "user": {"id": user.id, "username": user.username, "display_name": user.display_name},
        "taxonomy": _taxonomy(db),
        "sample_types": P0_SAMPLE_TYPES if settings.p0_validation_enabled else [],
        "p0": p0,
        "ai": {
            "provider": "deepseek",
            "model": settings.deepseek_model,
            "lookup_mode": ai["lookup_mode"],
            "configured": key_configured(db),
        },
        "stats": stats,
    }


@router.get("/stats/overview")
def stats(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return {**stats_overview(db), "p0": _p0_summary(db)}


@router.get("/healthz")
def healthz():
    return {"status": "ok", "version": APP_VERSION, "time": utcnow()}
