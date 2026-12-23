"""V1.1 发现：月报、推荐反馈、想买清单、重点候选。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from ..db import get_db
from ..deps import get_current_user, get_request_id
from ..errors import not_found
from ..models import ResearchReport, User
from ..schemas import (
    KeyCandidateDecisionRequest,
    RecommendationFeedbackRequest,
    ResearchReportGenerateRequest,
    WishlistConvertRequest,
    WishlistCreateRequest,
    WishlistUpdateRequest,
)
from ..services import discover as discover_service

router = APIRouter(tags=["discover"])


@router.get("/discover")
def get_discover_overview(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return discover_service.discover_overview(db)


@router.get("/discover/reports/{report_id}")
def get_research_report(
    report_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    report = db.get(ResearchReport, report_id)
    if report is None:
        raise not_found("月报不存在")
    return discover_service.report_detail(db, report)


@router.post("/discover/reports")
def generate_research_report(
    payload: ResearchReportGenerateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """手动生成当月月报（同步，可能耗时数十秒；会使用 AI 与月度预算）。"""
    return discover_service.generate_monthly_report(
        db,
        user=user,
        trigger=discover_service.RESEARCH_TRIGGER_MANUAL,
        confirm=payload.confirm,
        request_id=request_id,
    )


@router.post("/discover/recommendations/{recommendation_id}/feedback")
def feedback_recommendation(
    recommendation_id: int,
    payload: RecommendationFeedbackRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return discover_service.feedback_recommendation(
        db, user, recommendation_id, payload.decision, request_id=request_id
    )


@router.get("/discover/wishlist")
def list_wishlist(
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return discover_service.wishlist_list(db)


@router.post("/discover/wishlist")
def create_wishlist_item(
    payload: WishlistCreateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return discover_service.wishlist_create(db, user, payload.model_dump(), request_id=request_id)


@router.patch("/discover/wishlist/{item_id}")
def update_wishlist_item(
    item_id: int,
    payload: WishlistUpdateRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return discover_service.wishlist_update(
        db, user, item_id, payload.model_dump(exclude_unset=True), request_id=request_id
    )


@router.delete("/discover/wishlist/{item_id}")
def delete_wishlist_item(
    item_id: int,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return discover_service.wishlist_delete(db, user, item_id, request_id=request_id)


@router.post("/discover/wishlist/{item_id}/convert")
def convert_wishlist_item(
    item_id: int,
    payload: WishlistConvertRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    """已购想买条目转馆藏：关联已有 ISBN 书目或新建书目，可选在架复本；幂等。"""
    return discover_service.wishlist_convert(
        db, user, item_id, payload.model_dump(), request_id=request_id
    )


@router.get("/discover/key-candidates")
def list_key_candidates(
    status: str | None = Query(default=None),
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    return discover_service.key_candidates_list(db, status=status)


@router.post("/discover/key-candidates/{candidate_id}/decide")
def decide_key_candidate(
    candidate_id: int,
    payload: KeyCandidateDecisionRequest,
    user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
    request_id: str = Depends(get_request_id),
):
    return discover_service.decide_key_candidate(
        db, user, candidate_id, payload.decision, request_id=request_id
    )
