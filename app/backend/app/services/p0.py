"""P0 验证：样本、核对、指标、结论与导出。

指标与结论口径严格遵循 app/docs/API-CONTRACT.md 第 7 节。
查询进程（worker）不直接改 P0Sample；本模块在读取/创建时把终态查询结果快照到样本，
确保人工修改书目后仍能保留“自动完成/自动写入”的原始口径。
"""
from __future__ import annotations

import csv
import io
import re
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..constants import (
    BOOK_FIELDS,
    COPY_ON_SHELF,
    DEFAULT_TIMEZONE,
    INFO_COMPLETE,
    INFO_NEEDS_REVIEW,
    INFO_NOT_FOUND,
    INFO_PENDING,
    INFO_QUERYING,
    INFO_STATUS_LABELS,
    JOB_CANCELED,
    JOB_FAILED,
    JOB_NEEDS_REVIEW,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    P0_ACCEPTANCE,
    P0_MODE_CATEGORY,
    P0_MODE_SHELF,
    P0_SAMPLE_TYPE_MAP,
    P0_SAMPLE_TYPES,
    P0_SHELF_NOTE_PREFIX,
    P0_SHELF_SAMPLE_PREFIX,
    P0_TARGET_TOTAL,
)
from ..db import utcnow
from ..errors import AppError, conflict, not_found
from ..models import (
    AiUsage,
    Copy,
    Edition,
    Job,
    P0Batch,
    P0Sample,
    ShelfLevel,
    User,
)
from .audit import record_audit
from .budget import active_job_for_edition, enqueue_lookup_job, latest_job_for_edition
from .isbn import validate_isbn
from .rules import compute_missing_fields, get_authors, has_sourced_fields
from .serializers import _cover_url, copy_dict, edition_detail, job_dict

TERMINAL_JOB_STATUSES = {JOB_SUCCEEDED, JOB_NEEDS_REVIEW, JOB_FAILED, JOB_CANCELED}
# 已完成/归档批次视为验收快照：后续书目编辑、重新获取资料不再改写其样本记录
FROZEN_BATCH_STATUSES = ("completed", "archived")

_SHELF_LEVEL_RE = re.compile(r"shelf_level=([A-E]\d{2})")


def _mutable_samples_for_edition(db: Session, edition_id: int) -> list[P0Sample]:
    """仅返回属于进行中批次的关联样本；验收完成/归档批次冻结，不再随书目变化。"""
    return list(
        db.scalars(
            select(P0Sample)
            .join(P0Batch, P0Sample.batch_id == P0Batch.id)
            .where(
                P0Sample.edition_id == edition_id,
                P0Batch.status.notin_(FROZEN_BATCH_STATUSES),
            )
            .order_by(P0Sample.id)
        ).all()
    )


def batch_mode(batch: P0Batch | None) -> str:
    """批次模式：note 中约定 `shelf_level=A01` 即按架层入库验证，否则为原 7 类分层模式。"""
    if batch is None:
        return P0_MODE_CATEGORY
    if _SHELF_LEVEL_RE.search(batch.note or ""):
        return P0_MODE_SHELF
    return P0_MODE_CATEGORY


def batch_shelf_level(batch: P0Batch | None) -> str | None:
    if batch is None:
        return None
    m = _SHELF_LEVEL_RE.search(batch.note or "")
    return m.group(1).upper() if m else None


def shelf_sample_type(level_code: str) -> str:
    return f"{P0_SHELF_SAMPLE_PREFIX}{level_code.upper()}"


def sample_type_label(sample_type: str) -> str:
    info = P0_SAMPLE_TYPE_MAP.get(sample_type)
    if info is not None:
        return str(info["label"])
    if sample_type.startswith(P0_SHELF_SAMPLE_PREFIX):
        return f"{sample_type[len(P0_SHELF_SAMPLE_PREFIX):].upper()} 入库验证"
    return sample_type


# ---------------------------------------------------------------------------
# 批次基础
# ---------------------------------------------------------------------------
def list_batches(db: Session) -> list[dict]:
    batches = db.scalars(select(P0Batch).order_by(P0Batch.id.desc())).all()
    items = []
    for b in batches:
        samples = db.scalars(select(P0Sample).where(P0Sample.batch_id == b.id)).all()
        verified = sum(1 for s in samples if s.correct_version is not None)
        mode = batch_mode(b)
        shelf_level = batch_shelf_level(b)
        items.append(
            {
                "id": b.id,
                "name": b.name,
                "status": b.status,
                "mode": mode,
                "shelf_level_code": shelf_level,
                "created_at": b.created_at,
                "completed_at": b.completed_at,
                "total_samples": len(samples),
                "verified_count": verified,
                "target_total": len(samples) if mode == P0_MODE_SHELF else P0_TARGET_TOTAL,
            }
        )
    return items


def get_active_batch(db: Session) -> P0Batch | None:
    return db.scalar(
        select(P0Batch).where(P0Batch.status == "active").order_by(P0Batch.id.desc()).limit(1)
    ) or db.scalar(select(P0Batch).order_by(P0Batch.id.desc()).limit(1))


def create_batch(db: Session, name: str, user: User) -> P0Batch:
    batch = P0Batch(name=name.strip(), status="active", created_by=user.id)
    db.add(batch)
    db.flush()
    record_audit(db, user.id, "p0.batch.create", "p0_batch", batch.id, after={"name": batch.name})
    return batch


def sync_shelf_validation_batch(
    db: Session,
    level_code: str,
    user: User,
    *,
    name: str | None = None,
) -> tuple[P0Batch, dict]:
    """按架层真实入库记录创建/同步「入库验证」批次（不改实体册、顺序、架位）。

    - 样本 = 该层所有在架实体册对应的唯一书目（同一 ISBN 多册只生成一个验证样本）；
    - 样本顺序 = 实体册在该层的 `shelf_order` 顺序（即扫码入库顺序）；
    - 新扫描追加到层尾时，再次调用即可只补新增样本；
    - 不新增数据库字段：批次 note 写 `shelf_level=A01`，样本类型 `shelf_A01`。
    """
    code = (level_code or "").strip().upper()
    level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == code))
    if level is None:
        raise not_found("架层不存在")
    note = f"{P0_SHELF_NOTE_PREFIX}{code}"
    batch = db.scalar(select(P0Batch).where(P0Batch.note == note).order_by(P0Batch.id.desc()).limit(1))
    created = False
    if batch is None:
        batch = P0Batch(
            name=(name or f"{code} 入库验证").strip(),
            note=note,
            status="active",
            created_by=user.id,
        )
        db.add(batch)
        db.flush()
        created = True
        record_audit(db, user.id, "p0.shelf_batch.create", "p0_batch", batch.id, after={"level": code, "name": batch.name})
    elif name:
        batch.name = name.strip()

    copies = list(
        db.scalars(
            select(Copy)
            .where(Copy.shelf_level_code == code, Copy.status == COPY_ON_SHELF)
            .order_by(Copy.shelf_order.asc(), Copy.id.asc())
        ).all()
    )
    ordered_edition_ids: list[int] = []
    seen_editions: set[int] = set()
    for c in copies:
        if c.edition_id not in seen_editions:
            seen_editions.add(c.edition_id)
            ordered_edition_ids.append(c.edition_id)

    existing_by_isbn = {
        s.isbn13: s
        for s in db.scalars(select(P0Sample).where(P0Sample.batch_id == batch.id)).all()
    }
    new_count = 0
    for edition_id in ordered_edition_ids:
        ed = db.get(Edition, edition_id)
        if ed is None or ed.deleted_at is not None:
            continue
        existing = existing_by_isbn.get(ed.isbn13)
        if existing is not None:
            # 已核对样本保留原查询证据；未核对的样本若后续重新查询，可跟随最新任务
            if existing.correct_version is None:
                latest = latest_job_for_edition(db, ed.id)
                if latest is not None and (existing.job_id is None or latest.id > existing.job_id):
                    existing.job_id = latest.id
                    snapshot_sample_if_ready(db, existing)
            continue
        job = active_job_for_edition(db, ed.id) or latest_job_for_edition(db, ed.id)
        sample = P0Sample(
            batch_id=batch.id,
            sample_type=shelf_sample_type(code),
            isbn13=ed.isbn13,
            raw_barcode=ed.isbn13,
            edition_id=ed.id,
            job_id=job.id if job is not None else None,
            created_by=user.id,
        )
        manual_fields = [str(f) for f in (ed.manual_fields_json or []) if f]
        if manual_fields:
            # 入库阶段已经人工改过书目字段（可能是为修正 AI 假冲突/缺项）：
            # 默认计入人工干预，并留痕；成员核对时可再次确认或恢复自动判断。
            sample.intervention_override = True
            sample.intervention_required = True
            sample.verification_note = (
                f"入库阶段已在图书详情人工修改字段：{', '.join(manual_fields)}；请确认是否计入人工干预"
            )
        db.add(sample)
        db.flush()
        snapshot_sample_if_ready(db, sample)
        existing_by_isbn[ed.isbn13] = sample
        new_count += 1

    # 只保留一个 active 批次；若同步了新增样本，已完成批次回到进行中
    for other in db.scalars(select(P0Batch).where(P0Batch.id != batch.id, P0Batch.status == "active")).all():
        other.status = "archived"
    if created or new_count > 0 or batch.status != "completed":
        batch.status = "active"
        batch.completed_at = None
    record_audit(
        db,
        user.id,
        "p0.shelf_batch.sync",
        "p0_batch",
        batch.id,
        after={"level": code, "copies": len(copies), "unique_editions": len(ordered_edition_ids), "new_samples": new_count},
    )
    return batch, {
        "created": created,
        "level_code": code,
        "copies": len(copies),
        "unique_editions": len(ordered_edition_ids),
        "new_samples": new_count,
    }


# ---------------------------------------------------------------------------
# 快照与样本序列化
# ---------------------------------------------------------------------------
def _job_cost(db: Session, job_id: int | None) -> float:
    if not job_id:
        return 0.0
    val = db.scalar(select(func.coalesce(func.sum(AiUsage.cost_estimate), 0.0)).where(AiUsage.job_id == job_id))
    return round(float(val or 0.0), 6)


def _duration_from_job(job: Job | None) -> int | None:
    if job is None or job.started_at is None or job.finished_at is None:
        return None
    try:
        return max(0, int((job.finished_at - job.started_at).total_seconds() * 1000))
    except Exception:
        return None


def _source_stats(edition: Edition | None) -> dict:
    if edition is None:
        return {"evidence_ok": False, "core_sources_ok": False, "sources_ok": False, "source_count": 0}
    evidence = edition.search_evidence_json or []
    sources = edition.sources_json or []
    urls: set[str] = set()
    for item in list(evidence) + list(sources):
        if isinstance(item, dict):
            u = (item.get("url") or "").strip()
            if u.startswith(("http://", "https://")):
                urls.add(u.split("#")[0])
    evidence_ok = bool(evidence) and bool(urls)
    core = has_sourced_fields(sources)
    core_sources_ok = all(core.values()) if core else False
    return {
        "evidence_ok": evidence_ok,
        "core_sources_ok": core_sources_ok,
        "sources_ok": evidence_ok and bool(urls),
        "source_count": len(urls),
    }


def snapshot_sample_if_ready(db: Session, sample: P0Sample) -> bool:
    """若查询已到终态/无任务但有结果，则把自动口径快照到样本；返回是否修改。"""
    if sample.info_status_snapshot is not None:
        return False
    edition = db.get(Edition, sample.edition_id) if sample.edition_id else None
    job = db.get(Job, sample.job_id) if sample.job_id else None
    if job is None and sample.job_id is None and edition is not None:
        latest = latest_job_for_edition(db, edition.id)
        if latest is not None:
            job = latest
            sample.job_id = latest.id

    if job is not None and job.status not in TERMINAL_JOB_STATUSES:
        return False

    changed = False
    stats = _source_stats(edition)

    if job is None:
        # 无任务：只有两种情况可快照——预算/创建错误，或已有书目资料（手工/历史）
        if sample.error:
            info_snapshot = edition.info_status if edition is not None else INFO_PENDING
            auto_completed = False
            auto_filled = False
            error = sample.error
        elif edition is not None and edition.last_fetched_at:
            info_snapshot = edition.info_status
            auto_completed = edition.info_status == INFO_COMPLETE
            auto_filled = bool(edition.auto_filled)
            error = None
        else:
            return False
        sample.info_status_snapshot = info_snapshot
        sample.auto_completed = auto_completed
        sample.auto_filled = auto_filled
        sample.intervention_required = sample.intervention_override if sample.intervention_override is not None else (not auto_completed)
        sample.cover_obtained = bool(edition.cover_path) if edition is not None else False
        sample.toc_obtained = bool(edition.toc_json) if edition is not None else False
        sample.evidence_ok = stats["evidence_ok"]
        sample.core_sources_ok = stats["core_sources_ok"]
        sample.sources_ok = stats["sources_ok"]
        sample.source_count = stats["source_count"]
        sample.cost_estimate = 0.0
        sample.duration_ms = None
        sample.error = error
        return True

    # 有终态任务
    if job.status in (JOB_FAILED, JOB_CANCELED):
        info_snapshot = edition.info_status if edition is not None else INFO_PENDING
        if info_snapshot == INFO_QUERYING:
            info_snapshot = INFO_PENDING
        auto_completed = False
        auto_filled = False
        error = job.error or ("查询已取消" if job.status == JOB_CANCELED else "资料查询失败")
        cost = _job_cost(db, job.id)
        duration = _duration_from_job(job)
    else:
        info_snapshot = edition.info_status if edition is not None else INFO_PENDING
        auto_completed = bool(edition is not None and info_snapshot == INFO_COMPLETE)
        auto_filled = bool(edition is not None and edition.auto_filled and job.status in (JOB_SUCCEEDED, JOB_NEEDS_REVIEW))
        error = None
        cost = _job_cost(db, job.id)
        duration = _duration_from_job(job)
        if duration is None or duration < 500:
            # 防御：若任务时间戳异常（历史上曾出现 finished_at 取到开始时刻），回退到 lookup_result 的处理耗时
            from .budget import latest_lookup_result

            lr = latest_lookup_result(db, edition.id) if edition is not None else None
            if lr is not None and lr.duration_ms is not None:
                duration = lr.duration_ms

    sample.info_status_snapshot = info_snapshot
    sample.auto_completed = auto_completed
    sample.auto_filled = auto_filled
    auto_intervention = (not auto_completed) or job.status in (JOB_FAILED, JOB_CANCELED)
    sample.intervention_required = (
        sample.intervention_override if sample.intervention_override is not None else auto_intervention
    )
    sample.cover_obtained = bool(edition.cover_path) if edition is not None else False
    sample.toc_obtained = bool(edition.toc_json) if edition is not None else False
    sample.evidence_ok = stats["evidence_ok"]
    sample.core_sources_ok = stats["core_sources_ok"]
    sample.sources_ok = stats["sources_ok"]
    sample.source_count = stats["source_count"]
    sample.cost_estimate = round(cost, 6)
    sample.duration_ms = duration
    sample.error = error
    return True


def _sample_status(sample: P0Sample, job: Job | None, edition: Edition | None) -> str:
    if sample.correct_version is not None:
        return "verified"
    if job is not None:
        if job.status in (JOB_QUEUED, JOB_RUNNING):
            return "pending"
        if job.status in (JOB_FAILED, JOB_CANCELED):
            return "failed"
    if sample.error and job is None:
        return "failed"
    if sample.info_status_snapshot is not None:
        # 快照存在但任务失败：按失败处理；否则已可核对
        if sample.error and sample.auto_completed is False and job is None:
            return "failed"
        return "ready"
    if job is not None and job.status in (JOB_SUCCEEDED, JOB_NEEDS_REVIEW):
        return "ready"
    if job is None and edition is not None and edition.last_fetched_at:
        return "ready"
    return "pending"


def _sample_item(
    sample: P0Sample,
    edition: Edition | None,
    job: Job | None,
    verifier_name: str | None,
    job_cost: float,
) -> dict:
    snapshot_ready = sample.info_status_snapshot is not None
    status = _sample_status(sample, job, edition)

    if snapshot_ready and sample.cost_estimate is not None:
        cost = sample.cost_estimate
    else:
        cost = job_cost if job is not None else (sample.cost_estimate or 0.0)
    duration = sample.duration_ms if snapshot_ready else _duration_from_job(job)
    error = sample.error
    if error is None and job is not None and job.status in (JOB_FAILED, JOB_CANCELED):
        error = job.error or ("查询已取消" if job.status == JOB_CANCELED else "资料查询失败")

    stats = _source_stats(edition)
    evidence_ok = sample.evidence_ok if snapshot_ready else stats["evidence_ok"]
    core_sources_ok = sample.core_sources_ok if snapshot_ready else stats["core_sources_ok"]
    sources_ok = sample.sources_ok if snapshot_ready else stats["sources_ok"]
    source_count = sample.source_count if snapshot_ready else stats["source_count"]
    cover_obtained = sample.cover_obtained if snapshot_ready else bool(edition.cover_path if edition else False)
    toc_obtained = sample.toc_obtained if snapshot_ready else bool(edition.toc_json if edition else False)
    auto_filled = sample.auto_filled if snapshot_ready else False
    auto_completed = sample.auto_completed if snapshot_ready else False
    if snapshot_ready:
        intervention_required = sample.intervention_required
    else:
        intervention_required = sample.intervention_override if sample.intervention_override is not None else True

    info_status = sample.info_status_snapshot if snapshot_ready else (edition.info_status if edition else None)
    ai_authors = get_authors(edition) if edition is not None else []
    return {
        "id": sample.id,
        "batch_id": sample.batch_id,
        "sample_type": sample.sample_type,
        "sample_type_label": sample_type_label(sample.sample_type),
        "isbn13": sample.isbn13,
        "raw_barcode": sample.raw_barcode,
        "edition_id": sample.edition_id,
        "job_id": sample.job_id,
        "status": status,
        "info_status": info_status,
        "info_status_label": INFO_STATUS_LABELS.get(info_status, info_status) if info_status else None,
        "ai_title": edition.title if edition else None,
        "ai_edition_statement": edition.edition_statement if edition else None,
        "ai_authors": ai_authors,
        "ai_publisher": edition.publisher if edition else None,
        "ai_publish_date": edition.publish_date if edition else None,
        "cover_url": _cover_url(edition) if edition else None,
        "source_count": int(source_count),
        "evidence_ok": bool(evidence_ok),
        "core_sources_ok": bool(core_sources_ok),
        "sources_ok": bool(sources_ok),
        "auto_filled": bool(auto_filled),
        "auto_completed": bool(auto_completed),
        "intervention_required": bool(intervention_required),
        "intervention_override": sample.intervention_override,
        "correct_version": sample.correct_version,
        "verified_at": sample.verified_at,
        "verified_by_name": verifier_name,
        "expected_title": sample.expected_title,
        "expected_author": sample.expected_author,
        "expected_publisher": sample.expected_publisher,
        "expected_edition": sample.expected_edition,
        "expected_publish_date": sample.expected_publish_date,
        "verification_note": sample.verification_note,
        "cost_estimate": round(float(cost or 0.0), 6),
        "duration_ms": duration,
        "cover_obtained": bool(cover_obtained),
        "toc_obtained": bool(toc_obtained),
        "created_at": sample.created_at,
        "error": error,
    }


def _job_cost_map(db: Session, job_ids: list[int]) -> dict[int, float]:
    if not job_ids:
        return {}
    rows = db.execute(
        select(AiUsage.job_id, func.coalesce(func.sum(AiUsage.cost_estimate), 0.0))
        .where(AiUsage.job_id.in_(job_ids))
        .group_by(AiUsage.job_id)
    ).all()
    return {int(jid): round(float(cost or 0), 6) for jid, cost in rows if jid is not None}


def build_sample_items(db: Session, batch_id: int) -> tuple[list[dict], list[P0Sample]]:
    """构建某批次全部样本项；会就地刷新终态快照（调用方负责 commit）。"""
    samples = list(
        db.scalars(select(P0Sample).where(P0Sample.batch_id == batch_id).order_by(P0Sample.id.asc())).all()
    )
    for s in samples:
        snapshot_sample_if_ready(db, s)
    db.flush()

    job_ids = sorted({s.job_id for s in samples if s.job_id is not None})
    jobs: dict[int, Job] = {}
    if job_ids:
        for j in db.scalars(select(Job).where(Job.id.in_(job_ids))).all():
            jobs[j.id] = j
    edition_ids = sorted({s.edition_id for s in samples if s.edition_id is not None})
    editions: dict[int, Edition] = {}
    for eid in edition_ids:
        ed = db.get(Edition, eid)
        if ed is not None:
            editions[eid] = ed
    user_ids = sorted({s.verified_by for s in samples if s.verified_by is not None})
    users: dict[int, str] = {}
    if user_ids:
        for u in db.scalars(select(User).where(User.id.in_(user_ids))).all():
            users[u.id] = u.display_name
    costs = _job_cost_map(db, job_ids)

    items = []
    for s in samples:
        ed = editions.get(s.edition_id) if s.edition_id else None
        job = jobs.get(s.job_id) if s.job_id else None
        verifier = users.get(s.verified_by) if s.verified_by else None
        items.append(_sample_item(s, ed, job, verifier, costs.get(s.job_id or 0, 0.0)))
    return items, samples


# ---------------------------------------------------------------------------
# 指标与结论
# ---------------------------------------------------------------------------
def compute_types(
    items: list[dict],
    *,
    mode: str = P0_MODE_CATEGORY,
    shelf_level_code: str | None = None,
) -> list[dict]:
    if mode == P0_MODE_SHELF:
        level = (shelf_level_code or "A01").upper()
        verified = sum(1 for i in items if i["correct_version"] is not None)
        return [
            {
                "key": shelf_sample_type(level),
                "label": f"{level} 入库验证",
                "target": len(items),
                "scanned": len(items),
                "verified": verified,
                "description": "按 A01 层内位置顺序；样本为全部入库书目（唯一 ISBN），不分类、不重扫",
            }
        ]
    out = []
    for t in P0_SAMPLE_TYPES:
        scanned = sum(1 for i in items if i["sample_type"] == t["key"])
        verified = sum(1 for i in items if i["sample_type"] == t["key"] and i["correct_version"] is not None)
        out.append({**t, "scanned": scanned, "verified": verified})
    return out


def compute_metrics(
    items: list[dict],
    types: list[dict],
    *,
    mode: str = P0_MODE_CATEGORY,
    target_total: int | None = None,
) -> dict:
    total = len(items)
    verified_items = [i for i in items if i["correct_version"] is not None]
    verified_count = len(verified_items)
    correct_count = sum(1 for i in verified_items if i["correct_version"] is True)
    wrong_count = sum(1 for i in verified_items if i["correct_version"] is False)
    wrong_auto = sum(
        1 for i in verified_items if i["correct_version"] is False and i["auto_filled"] is True
    )
    intervention_count = sum(1 for i in verified_items if i["intervention_required"])

    completed = [i for i in items if i["status"] in ("ready", "verified", "failed")]
    completed_count = len(completed)
    failed_count = sum(1 for i in items if i["status"] == "failed")
    ready_count = sum(1 for i in items if i["status"] == "ready")
    pending_count = sum(1 for i in items if i["status"] == "pending")
    verified_status_count = sum(1 for i in items if i["status"] == "verified")

    total_cost = sum(float(i.get("cost_estimate") or 0.0) for i in items)
    durations = [int(i["duration_ms"]) for i in items if i.get("duration_ms") is not None]

    def rate(numerator: int, denominator: int) -> float | None:
        if denominator <= 0:
            return None
        return round(numerator / denominator, 4)

    if mode == P0_MODE_SHELF:
        expected_total = int(target_total if target_total is not None else total)
        categories_complete = expected_total > 0 and verified_count >= expected_total
    else:
        expected_total = P0_TARGET_TOTAL
        categories_complete = all(t["verified"] >= t["target"] for t in types) and verified_count >= P0_TARGET_TOTAL

    status_distribution = {
        "complete": 0,
        "needs_review": 0,
        "pending_info": 0,
        "not_found": 0,
        "querying": 0,
        "failed": 0,
    }
    for i in items:
        if i["status"] == "failed":
            status_distribution["failed"] += 1
        elif i["status"] == "pending":
            status_distribution["querying"] += 1
        else:
            st = i.get("info_status")
            if st in status_distribution and st != "querying":
                status_distribution[st] += 1
            elif st == "querying":
                status_distribution["querying"] += 1
            else:
                status_distribution["pending_info"] += 1

    if mode == P0_MODE_SHELF:
        remaining_to_target = max(0, expected_total - verified_count)
    else:
        remaining_to_target = sum(max(0, t["target"] - t["verified"]) for t in types)

    return {
        "total_samples": total,
        "scanned_count": total,
        "target_total": expected_total,
        "mode": mode,
        "lookup_done_count": completed_count,
        "verified_count": verified_count,
        "correct_version_count": correct_count,
        "correct_version_rate": rate(correct_count, verified_count),
        "wrong_version_count": wrong_count,
        "wrong_auto_accepted_count": wrong_auto,
        "intervention_count": intervention_count,
        "intervention_rate": rate(intervention_count, verified_count),
        "avg_cost_cny": round(total_cost / total, 6) if total > 0 else None,
        "total_cost_cny": round(total_cost, 6),
        "avg_duration_ms": round(sum(durations) / len(durations)) if durations else None,
        "auto_complete_rate": rate(sum(1 for i in completed if i["auto_completed"]), completed_count),
        "evidence_rate": rate(sum(1 for i in completed if i["evidence_ok"]), completed_count),
        "core_source_rate": rate(sum(1 for i in completed if i["core_sources_ok"]), completed_count),
        "cover_rate": rate(sum(1 for i in completed if i["cover_obtained"]), completed_count),
        "toc_rate": rate(sum(1 for i in completed if i["toc_obtained"]), completed_count),
        "status_distribution": status_distribution,
        "categories_complete": categories_complete,
        "remaining_to_target": remaining_to_target,
        "counts": {
            "total_scanned": total,
            "pending_lookup": pending_count,
            "ready": ready_count,
            "failed": failed_count,
            "verified": verified_status_count,
            "remaining_to_target": remaining_to_target,
        },
    }


def compute_conclusion(
    metrics: dict,
    *,
    mode: str = P0_MODE_CATEGORY,
    target_total: int | None = None,
    shelf_level_code: str | None = None,
) -> dict:
    categories_complete = bool(metrics["categories_complete"])
    target = int(target_total if target_total is not None else metrics.get("target_total") or P0_TARGET_TOTAL)
    level = (shelf_level_code or "A01").upper()
    verified_count = metrics["verified_count"]
    correct_rate = metrics["correct_version_rate"]
    intervention_rate = metrics["intervention_rate"]
    avg_cost = metrics["avg_cost_cny"]
    wrong_auto = metrics["wrong_auto_accepted_count"]

    c1_met = correct_rate is not None and correct_rate >= P0_ACCEPTANCE["correct_version_rate"]
    c2_met = wrong_auto == P0_ACCEPTANCE["wrong_auto_accepted_count"]
    c3_met = intervention_rate is not None and intervention_rate <= P0_ACCEPTANCE["intervention_rate"]
    c4_met = avg_cost is not None and avg_cost <= P0_ACCEPTANCE["avg_cost_cny"]

    criteria = [
        {
            "key": "correct_version_rate",
            "label": "正确匹配版本",
            "target": "≥ 95%",
            "actual": correct_rate,
            "met": c1_met,
        },
        {
            "key": "wrong_auto_accepted_count",
            "label": "自动入库的错误版本",
            "target": "= 0",
            "actual": wrong_auto,
            "met": c2_met,
        },
        {
            "key": "intervention_rate",
            "label": "人工干预比例",
            "target": "≤ 10%",
            "actual": intervention_rate,
            "met": c3_met,
        },
        {
            "key": "avg_cost_cny",
            "label": "平均单本资料查询费用",
            "target": "≤ ¥0.10",
            "actual": avg_cost,
            "met": c4_met,
        },
    ]

    if not categories_complete:
        done = verified_count
        # 进行中不宣告任何指标“达标”；实际值照常展示，便于提前观察
        for crit in criteria:
            crit["met"] = False
        if mode == P0_MODE_SHELF:
            summary = (
                f"已完成 {done}/{target} 本核对；请先完成 {level} 全部入库样本核对，"
                "再生成 ISBN 接口采购结论。"
            )
            recommendation = f"完成 {level} 全部入库样本核对后生成结论；进行中不提前宣告通过。"
        else:
            summary = (
                f"已完成 {done}/{target} 本核对；请先完成 7 类样本各自的核对目标，"
                "再生成 ISBN 接口采购结论。"
            )
            recommendation = "完成全部 50 本样本核对后生成结论；进行中不提前宣告通过。"
        return {
            "eligible": False,
            "status": "in_progress",
            "title": f"{level} 入库验证进行中" if mode == P0_MODE_SHELF else "P0 验证进行中",
            "summary": summary,
            "criteria": criteria,
            "isbn_api": "undecided",
            "recommendation": recommendation,
        }

    if c1_met and c2_met and c3_met and c4_met:
        summary = (
            f"{level} 全部入库书籍（{target} 本）经 DeepSeek 联网检索 + 服务端来源核验 + 人工核对，"
            f"已达到 {level} 入库验证全部验收指标。"
            if mode == P0_MODE_SHELF
            else "DeepSeek 联网检索 + 服务端来源核验 + 人工复核方案已达到 P0 全部验收指标。"
        )
        return {
            "eligible": True,
            "status": "pass",
            "title": "不需要单独购买 ISBN 接口",
            "summary": summary,
            "criteria": criteria,
            "isbn_api": "not_needed",
            "recommendation": (
                "继续使用当前 DeepSeek 检索与核对方案，不采购 ISBN 接口；"
                "后续全量建库仍保留来源校验与人工复核，并持续记录平均单本费用。"
            ),
        }

    failed_labels = [c["label"] for c in criteria if not c["met"]]
    return {
        "eligible": True,
        "status": "fail",
        "title": "当前未达 P0 验收指标",
        "summary": f"未达标项：{'、'.join(failed_labels)}。",
        "criteria": criteria,
        "isbn_api": "optimize_first",
        "recommendation": (
            "暂不采购 ISBN 接口：先优化提示词、来源核验与人工确认流程并复测；"
            "若复测仍不达标，再评估备用 ISBN 接口（可先使用其免费测试额度）。"
        ),
    }


def _batch_status_update(db: Session, batch: P0Batch, categories_complete: bool) -> bool:
    changed = False
    if categories_complete and batch.status != "completed":
        batch.status = "completed"
        batch.completed_at = utcnow()
        changed = True
    elif not categories_complete and batch.status == "completed":
        batch.status = "active"
        batch.completed_at = None
        changed = True
    return changed


def get_batch_detail(db: Session, batch_id: int) -> dict:
    batch = db.get(P0Batch, batch_id)
    if batch is None:
        raise not_found("P0 验证批次不存在")
    items, samples = build_sample_items(db, batch_id)
    mode = batch_mode(batch)
    shelf_level = batch_shelf_level(batch)
    target_total = len(items) if mode == P0_MODE_SHELF else P0_TARGET_TOTAL
    types = compute_types(items, mode=mode, shelf_level_code=shelf_level)
    metrics = compute_metrics(items, types, mode=mode, target_total=target_total)
    conclusion = compute_conclusion(
        metrics,
        mode=mode,
        target_total=target_total,
        shelf_level_code=shelf_level,
    )
    changed = _batch_status_update(db, batch, metrics["categories_complete"])
    shelf_copies_count: int | None = None
    if mode == P0_MODE_SHELF and shelf_level:
        shelf_copies_count = int(
            db.scalar(
                select(func.count(Copy.id)).where(
                    Copy.shelf_level_code == shelf_level,
                    Copy.status == COPY_ON_SHELF,
                )
            )
            or 0
        )
    db.commit()
    return {
        "batch": {
            "id": batch.id,
            "name": batch.name,
            "status": batch.status,
            "note": batch.note,
            "mode": mode,
            "shelf_level_code": shelf_level,
            "created_at": batch.created_at,
            "completed_at": batch.completed_at,
        },
        "mode": mode,
        "shelf_level_code": shelf_level,
        "target_total": target_total,
        "shelf_copies_count": shelf_copies_count,
        "types": types,
        "counts": metrics["counts"],
        "metrics": metrics,
        "conclusion": conclusion,
        "samples": items,
    }


def sample_item_by_id(db: Session, sample_id: int) -> dict | None:
    sample = db.get(P0Sample, sample_id)
    if sample is None:
        return None
    items, _ = build_sample_items(db, sample.batch_id)
    for item in items:
        if item["id"] == sample_id:
            return item
    return None


# ---------------------------------------------------------------------------
# 创建样本（供扫码 P0 与手动添加共用）
# ---------------------------------------------------------------------------
def _pick_edition(db: Session, isbn13: str) -> Edition | None:
    editions = list(
        db.scalars(
            select(Edition).where(Edition.isbn13 == isbn13, Edition.deleted_at.is_(None)).order_by(Edition.id)
        ).all()
    )
    if not editions:
        return None

    def score(e: Edition):
        return (
            1 if e.last_fetched_at is not None else 0,
            1 if e.info_status == INFO_COMPLETE else 0,
            1 if e.info_status in (INFO_NEEDS_REVIEW, INFO_PENDING) else 0,
            len(e.copies or []),
            e.id,
        )

    return max(editions, key=score)


def ensure_p0_sample(
    db: Session,
    batch: P0Batch,
    *,
    isbn_raw: str,
    sample_type: str,
    raw_barcode: str | None,
    user: User,
) -> dict:
    """为 P0 批次创建（或返回已有）样本；不 commit，不创建实体册。

    返回 dict: sample, edition, job, duplicate, budget_paused, error。
    """
    if sample_type not in P0_SAMPLE_TYPE_MAP:
        raise AppError(422, "VALIDATION_ERROR", "P0 样本类型不正确", {"sample_type": sample_type})
    validation = validate_isbn(isbn_raw)
    if not validation.valid or not validation.isbn13:
        raise AppError(
            422,
            validation.error_code or "INVALID_ISBN",
            validation.error_message or "ISBN 无效",
            {"raw_barcode": isbn_raw, "reason": validation.error_code},
        )
    isbn13 = validation.isbn13
    raw = (raw_barcode or isbn_raw or isbn13).strip()

    existing = db.scalar(
        select(P0Sample).where(P0Sample.batch_id == batch.id, P0Sample.isbn13 == isbn13)
    )
    if existing is not None:
        edition = db.get(Edition, existing.edition_id) if existing.edition_id else None
        job = db.get(Job, existing.job_id) if existing.job_id else None
        return {
            "sample": existing,
            "edition": edition,
            "job": job,
            "duplicate": True,
            "budget_paused": False,
            "error": existing.error,
            "edition_created": False,
            "job_created": False,
        }

    edition = _pick_edition(db, isbn13)
    edition_created = False
    job_created = False
    budget_paused = False
    sample_error: str | None = None
    job: Job | None = None
    budget_message = "首次建库预算已用完，资料查询未发起；请提高预算后在图书详情页重新获取资料"

    if edition is None:
        edition_created = True
        edition = Edition(
            isbn13=isbn13,
            isbn10=validation.isbn10,
            raw_isbn=raw,
            info_status=INFO_QUERYING,
            language="zh-CN",
        )
        db.add(edition)
        db.flush()
        edition.missing_fields_json = compute_missing_fields(edition)
        job, created, budget_paused = enqueue_lookup_job(db, edition, created_by=user.id)
        job_created = bool(created and job is not None)
        if budget_paused:
            edition.info_status = INFO_PENDING
            edition.missing_fields_json = compute_missing_fields(edition)
            edition.version += 1
            sample_error = budget_message
    else:
        job = active_job_for_edition(db, edition.id)
        if job is None:
            latest = latest_job_for_edition(db, edition.id)
            if latest is None and edition.last_fetched_at is None:
                job, created, budget_paused = enqueue_lookup_job(db, edition, created_by=user.id)
                job_created = bool(created and job is not None)
                if budget_paused:
                    edition.info_status = INFO_PENDING
                    edition.missing_fields_json = compute_missing_fields(edition)
                    edition.version += 1
                    sample_error = budget_message
            else:
                job = latest

    sample = P0Sample(
        batch_id=batch.id,
        sample_type=sample_type,
        isbn13=isbn13,
        raw_barcode=raw,
        edition_id=edition.id,
        job_id=job.id if job is not None else None,
        created_by=user.id,
        error=sample_error,
    )
    db.add(sample)
    db.flush()
    snapshot_sample_if_ready(db, sample)
    record_audit(
        db,
        user.id,
        "p0.sample.create",
        "p0_sample",
        sample.id,
        after={"batch_id": batch.id, "isbn13": isbn13, "sample_type": sample_type, "job_id": sample.job_id},
    )
    return {
        "sample": sample,
        "edition": edition,
        "job": job,
        "duplicate": False,
        "budget_paused": budget_paused,
        "error": sample.error,
        "edition_created": edition_created,
        "job_created": job_created,
    }


def create_p0_sample(db: Session, batch: P0Batch, payload: dict, user: User) -> dict:
    result = ensure_p0_sample(
        db,
        batch,
        isbn_raw=payload["isbn"],
        sample_type=payload["sample_type"],
        raw_barcode=payload.get("raw_barcode"),
        user=user,
    )
    sample: P0Sample = result["sample"]
    edition: Edition = result["edition"]
    job: Job | None = result["job"]
    db.commit()

    item = sample_item_by_id(db, sample.id) or {}
    db.commit()
    return {
        "sample": item,
        "edition": edition_detail(db, db.get(Edition, edition.id)),
        "job": job_dict(db.get(Job, job.id)) if job is not None else None,
        "duplicate": bool(result["duplicate"]),
        "budget_paused": bool(result["budget_paused"]),
    }


# ---------------------------------------------------------------------------
# 人工核对 / 删除
# ---------------------------------------------------------------------------
def _refresh_intervention(sample: P0Sample) -> None:
    if sample.intervention_override is not None:
        sample.intervention_required = sample.intervention_override
    else:
        sample.intervention_required = not sample.auto_completed


def patch_sample(db: Session, sample: P0Sample, payload: dict, user: User) -> dict:
    fields_set = set(payload.get("_fields_set", []))
    snapshot_sample_if_ready(db, sample)

    if "correct_version" in fields_set:
        val = payload.get("correct_version")
        sample.correct_version = val
        if val is None:
            sample.verified_by = None
            sample.verified_at = None
        else:
            sample.verified_by = user.id
            sample.verified_at = utcnow()

    if "intervention_required" in fields_set:
        val = payload.get("intervention_required")
        if val is None:
            sample.intervention_override = None
        else:
            sample.intervention_override = bool(val)
        _refresh_intervention(sample)

    if "verification_note" in fields_set:
        sample.verification_note = payload.get("verification_note")
    for key in (
        "expected_title",
        "expected_author",
        "expected_publisher",
        "expected_edition",
        "expected_publish_date",
    ):
        if key in fields_set:
            setattr(sample, key, payload.get(key))

    edition = db.get(Edition, sample.edition_id) if sample.edition_id else None
    for key, attr in (("cover_obtained", "cover_obtained"), ("toc_obtained", "toc_obtained"), ("sources_ok", "sources_ok")):
        if key in fields_set:
            val = payload.get(key)
            if val is None:
                if key == "cover_obtained":
                    val = bool(edition.cover_path) if edition else False
                elif key == "toc_obtained":
                    val = bool(edition.toc_json) if edition else False
                else:
                    val = _source_stats(edition)["sources_ok"]
            setattr(sample, attr, bool(val))

    before = {
        "correct_version": sample.correct_version,
        "intervention_required": sample.intervention_required,
    }
    db.flush()
    record_audit(
        db,
        user.id,
        "p0.sample.verify",
        "p0_sample",
        sample.id,
        after={
            "correct_version": sample.correct_version,
            "intervention_required": sample.intervention_required,
            "intervention_override": sample.intervention_override,
        },
    )
    sample_id = sample.id
    db.commit()
    item = sample_item_by_id(db, sample_id) or {}
    db.commit()
    return {"sample": item}


def delete_sample(db: Session, sample: P0Sample, user: User) -> None:
    batch_id = sample.batch_id
    sample_id = sample.id
    record_audit(
        db,
        user.id,
        "p0.sample.delete",
        "p0_sample",
        sample_id,
        before={"batch_id": batch_id, "isbn13": sample.isbn13, "correct_version": sample.correct_version},
    )
    db.delete(sample)
    db.commit()


# ---------------------------------------------------------------------------
# 与书目刷新联动
# ---------------------------------------------------------------------------
def reset_samples_for_refresh(db: Session, edition_id: int, new_job_id: int | None) -> None:
    # 已完成/归档批次冻结：重新获取资料只重置进行中批次的样本
    samples = _mutable_samples_for_edition(db, edition_id)
    for s in samples:
        s.job_id = new_job_id
        s.info_status_snapshot = None
        s.auto_filled = False
        s.auto_completed = False
        s.cover_obtained = False
        s.toc_obtained = False
        s.sources_ok = False
        s.core_sources_ok = False
        s.evidence_ok = False
        s.source_count = 0
        s.cost_estimate = None
        s.duration_ms = None
        s.error = None
        s.intervention_required = s.intervention_override if s.intervention_override is not None else True


def snapshot_linked_samples(db: Session, edition_id: int) -> None:
    """在人工编辑前先把已到终态的查询结果快照下来，避免把人工补齐误记为“自动完成”。

    已完成/归档批次已冻结，不再参与后续快照/人工干预标记。
    """
    samples = _mutable_samples_for_edition(db, edition_id)
    for s in samples:
        snapshot_sample_if_ready(db, s)
    db.flush()


def mark_manual_edit_on_samples(db: Session, edition_id: int) -> None:
    """人工编辑书目即视为人工干预；保留 auto_completed/auto_filled 快照不变。

    验收已完成/归档的批次为只读快照：后续完善 A01 信息不再改写其干预记录。
    """
    samples = _mutable_samples_for_edition(db, edition_id)
    for s in samples:
        s.intervention_override = True
        s.intervention_required = True


# ---------------------------------------------------------------------------
# 导出
# ---------------------------------------------------------------------------
_EXPORT_COLUMNS: list[tuple[str, str]] = [
    ("sample_type_label", "样本类型"),
    ("isbn13", "ISBN-13"),
    ("raw_barcode", "原始条码"),
    ("ai_title", "AI 书名"),
    ("ai_edition_statement", "AI 版次"),
    ("ai_authors_text", "AI 作者"),
    ("ai_publisher", "AI 出版社"),
    ("ai_publish_date", "AI 出版日期"),
    ("status", "查询/核对状态"),
    ("info_status_label", "书目信息状态"),
    ("auto_filled", "自动写入事实"),
    ("auto_completed", "自动完善"),
    ("intervention_required", "需人工干预"),
    ("correct_version", "版本正确"),
    ("verified_by_name", "核对人"),
    ("verified_at_bj", "核对时间（北京时间）"),
    ("expected_title", "实物书名（人工填写）"),
    ("expected_author", "实物作者（人工填写）"),
    ("expected_publisher", "实物出版社（人工填写）"),
    ("expected_edition", "实物版次（人工填写）"),
    ("expected_publish_date", "实物出版日期（人工填写）"),
    ("verification_note", "核对备注"),
    ("sources_ok", "有可追溯来源"),
    ("core_sources_ok", "关键字段有来源"),
    ("source_count", "来源数量"),
    ("cover_obtained", "获取封面"),
    ("toc_obtained", "获取目录"),
    ("cost_estimate", "估算费用（元）"),
    ("duration_ms", "查询耗时（ms）"),
    ("error", "错误/说明"),
    ("edition_id", "书目ID"),
    ("job_id", "任务ID"),
]


def _bj_time(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).strftime("%Y-%m-%d %H:%M:%S")


def _export_rows(detail: dict) -> list[dict]:
    rows = []
    for item in detail["samples"]:
        row = dict(item)
        authors = item.get("ai_authors") or []
        row["ai_authors_text"] = "、".join(
            (f"{a.get('name')}（{a.get('role')}）" if a.get("role") else str(a.get("name"))) for a in authors
        )
        row["ai_title"] = item.get("ai_title") or ""
        row["ai_edition_statement"] = item.get("ai_edition_statement") or ""
        row["ai_publisher"] = item.get("ai_publisher") or ""
        row["ai_publish_date"] = item.get("ai_publish_date") or ""
        row["status"] = {
            "pending": "查询中",
            "ready": "待核对",
            "failed": "查询失败",
            "verified": "已核对",
        }.get(item.get("status"), item.get("status"))
        row["info_status_label"] = item.get("info_status_label") or ""
        row["correct_version"] = {True: "是", False: "否", None: "未核对"}.get(item.get("correct_version"))
        row["auto_filled"] = "是" if item.get("auto_filled") else "否"
        row["auto_completed"] = "是" if item.get("auto_completed") else "否"
        row["intervention_required"] = "是" if item.get("intervention_required") else "否"
        row["sources_ok"] = "是" if item.get("sources_ok") else "否"
        row["core_sources_ok"] = "是" if item.get("core_sources_ok") else "否"
        row["cover_obtained"] = "是" if item.get("cover_obtained") else "否"
        row["toc_obtained"] = "是" if item.get("toc_obtained") else "否"
        row["verified_at_bj"] = _bj_time(item.get("verified_at"))
        row["cost_estimate"] = round(float(item.get("cost_estimate") or 0.0), 6)
        row["duration_ms"] = item.get("duration_ms") if item.get("duration_ms") is not None else ""
        row["error"] = item.get("error") or ""
        row["edition_id"] = item.get("edition_id") or ""
        row["job_id"] = item.get("job_id") or ""
        rows.append(row)
    return rows


def export_csv_bytes(detail: dict) -> bytes:
    rows = _export_rows(detail)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([label for _, label in _EXPORT_COLUMNS])
    for row in rows:
        writer.writerow([row.get(key, "") for key, _ in _EXPORT_COLUMNS])
    return ("\ufeff" + buf.getvalue()).encode("utf-8")


def export_xlsx_bytes(detail: dict) -> bytes:
    rows = _export_rows(detail)
    metrics = detail["metrics"]
    conclusion = detail["conclusion"]
    batch = detail["batch"]
    mode = detail.get("mode") or "category"
    shelf_level = detail.get("shelf_level_code")
    wb = Workbook()

    ws = wb.active
    ws.title = "概览"
    green = "09734F"
    title_font = Font(bold=True, size=16, color="171B19")
    label_font = Font(bold=True, color="171B19")
    head_fill = PatternFill("solid", fgColor="E9F5EF")
    ws["A1"] = (
        f"「一架书」{shelf_level} 入库验证记录"
        if mode == P0_MODE_SHELF
        else "「一架书」P0 真实验证记录"
    )
    ws["A1"].font = title_font
    ws.merge_cells("A1:C1")
    ws["A2"] = f"批次：{batch['name']}"
    ws["A3"] = f"导出时间（北京时间）：{_bj_time(utcnow())}"
    ws["A4"] = f"结论：{conclusion['title']}"
    ws["A5"] = f"判定状态：{conclusion['status']}（eligible={conclusion['eligible']}）"
    ws["A6"] = f"ISBN 接口建议：{conclusion['isbn_api']}"
    ws["A7"] = f"说明：{conclusion['summary']}"
    ws["A8"] = f"建议：{conclusion['recommendation']}"
    ws["A8"].alignment = Alignment(wrap_text=True, vertical="top")
    ws.merge_cells("A4:C4")
    ws.merge_cells("A5:C5")
    ws.merge_cells("A6:C6")
    ws.merge_cells("A7:C7")
    ws.merge_cells("A8:C8")
    ws.row_dimensions[8].height = 44

    r = 10
    ws.cell(row=r, column=1, value="验收指标").font = title_font
    r += 1
    for col, text in ((1, "指标"), (2, "目标"), (3, "实际"), (4, "是否达标")):
        c = ws.cell(row=r, column=col, value=text)
        c.font = label_font
        c.fill = head_fill
    for crit in conclusion["criteria"]:
        r += 1
        actual = crit["actual"]
        if crit["key"] in ("correct_version_rate", "intervention_rate") and actual is not None:
            actual_text = f"{actual * 100:.1f}%"
        elif crit["key"] == "avg_cost_cny" and actual is not None:
            actual_text = f"¥{actual:.4f}"
        elif actual is None:
            actual_text = "—"
        else:
            actual_text = str(actual)
        ws.cell(row=r, column=1, value=crit["label"])
        ws.cell(row=r, column=2, value=crit["target"])
        ws.cell(row=r, column=3, value=actual_text)
        ws.cell(row=r, column=4, value="达标" if crit["met"] else "未达标")

    r += 2
    ws.cell(row=r, column=1, value=(f"验证范围（{shelf_level}）" if mode == P0_MODE_SHELF else "样本进度（7 类）")).font = title_font
    r += 1
    for col, text in ((1, "样本类型"), (2, "目标数量"), (3, "已录入"), (4, "已核对")):
        c = ws.cell(row=r, column=col, value=text)
        c.font = label_font
        c.fill = head_fill
    for t in detail["types"]:
        r += 1
        ws.cell(row=r, column=1, value=t["label"])
        ws.cell(row=r, column=2, value=t["target"])
        ws.cell(row=r, column=3, value=t["scanned"])
        ws.cell(row=r, column=4, value=t["verified"])

    r += 2
    ws.cell(row=r, column=1, value="统计补充").font = title_font
    r += 1
    extras = [
        ("已录入样本", metrics["scanned_count"]),
        ("已核对样本", metrics["verified_count"]),
        ("待核对/已核对", metrics["lookup_done_count"]),
        ("版本错误数", metrics["wrong_version_count"]),
        ("自动写入且版本错误", metrics["wrong_auto_accepted_count"]),
        ("人工干预数", metrics["intervention_count"]),
        ("总估算费用（元）", metrics["total_cost_cny"]),
        ("平均费用（元/本）", metrics["avg_cost_cny"] if metrics["avg_cost_cny"] is not None else "—"),
        ("平均耗时（ms）", metrics["avg_duration_ms"] if metrics["avg_duration_ms"] is not None else "—"),
        ("自动完善率", f"{metrics['auto_complete_rate'] * 100:.1f}%" if metrics["auto_complete_rate"] is not None else "—"),
        ("来源可追溯率", f"{metrics['evidence_rate'] * 100:.1f}%" if metrics["evidence_rate"] is not None else "—"),
        ("关键字段有来源率", f"{metrics['core_source_rate'] * 100:.1f}%" if metrics["core_source_rate"] is not None else "—"),
        ("封面获取率", f"{metrics['cover_rate'] * 100:.1f}%" if metrics["cover_rate"] is not None else "—"),
        ("目录获取率", f"{metrics['toc_rate'] * 100:.1f}%" if metrics["toc_rate"] is not None else "—"),
        ("说明", "所有金额为估算，实际以服务商账单为准；平均费用按全部已录入样本计。"),
    ]
    for k, v in extras:
        ws.cell(row=r, column=1, value=k).font = label_font
        ws.cell(row=r, column=2, value=v)
        if k == "说明":
            ws.merge_cells(start_row=r, start_column=2, end_row=r, end_column=4)
            ws.cell(row=r, column=2).alignment = Alignment(wrap_text=True)
        r += 1

    ws.column_dimensions["A"].width = 28
    ws.column_dimensions["B"].width = 22
    ws.column_dimensions["C"].width = 18
    ws.column_dimensions["D"].width = 18

    # 样本明细
    ws2 = wb.create_sheet("样本明细")
    for idx, (_, label) in enumerate(_EXPORT_COLUMNS, start=1):
        c = ws2.cell(row=1, column=idx, value=label)
        c.font = Font(bold=True, color="FFFFFF")
        c.fill = PatternFill("solid", fgColor=green)
        c.alignment = Alignment(horizontal="center", vertical="center")
        ws2.column_dimensions[get_column_letter(idx)].width = max(12, min(46, len(label) * 2 + 6))
    for ridx, row in enumerate(rows, start=2):
        for cidx, (key, _) in enumerate(_EXPORT_COLUMNS, start=1):
            val = row.get(key, "")
            c = ws2.cell(row=ridx, column=cidx, value=val)
            c.alignment = Alignment(vertical="top", wrap_text=key in ("error", "verification_note", "ai_title"))
    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = f"A1:{get_column_letter(len(_EXPORT_COLUMNS))}{max(1, len(rows) + 1)}"

    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()
