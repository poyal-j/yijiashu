"""扫码业务：本地查重、会话、幂等提交、新增复本、撤销与封存。"""
from __future__ import annotations

import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from fastapi.encoders import jsonable_encoder
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import (
    COPY_ON_SHELF,
    COPY_SOLD,
    COPY_UNCOLLECTED,
    DEFAULT_TIMEZONE,
    INFO_COMPLETE,
    INFO_NEEDS_REVIEW,
    INFO_PENDING,
    INFO_QUERYING,
    JOB_CANCELED,
    JOB_FAILED,
    JOB_NEEDS_REVIEW,
    JOB_QUEUED,
    JOB_RUNNING,
    JOB_SUCCEEDED,
    P0_MODE_SHELF,
    P0_SAMPLE_TYPE_MAP,
    SCAN_CREATED,
    SCAN_DUPLICATE,
    SCAN_MODE_ADD,
    SCAN_MODE_CONTINUOUS,
    SCAN_MODE_P0,
)
from ..db import utcnow
from ..errors import AppError, conflict, not_found
from ..models import (
    Copy,
    Edition,
    Job,
    LookupResult,
    P0Batch,
    P0Sample,
    ScanEntry,
    ScanSession,
    ShelfLevel,
    User,
)
from .audit import record_audit
from .budget import active_job_for_edition, enqueue_lookup_job, latest_job_for_edition
from .isbn import is_serial_barcode, validate_isbn
from .p0 import batch_mode, ensure_p0_sample, sample_item_by_id
from .rules import compute_missing_fields
from .serializers import (
    copy_dict,
    edition_detail,
    job_dict,
    scan_entry_dict,
    scan_session_dict,
)

_LOCK = threading.Lock()


# ---------------------------------------------------------------------------
# 查重
# ---------------------------------------------------------------------------
def _editions_by_isbn(db: Session, isbn13: str) -> list[Edition]:
    return list(
        db.scalars(
            select(Edition).where(Edition.isbn13 == isbn13, Edition.deleted_at.is_(None)).order_by(Edition.id)
        ).all()
    )


def _choose_for_duplicate(editions: list[Edition]) -> Edition | None:
    if not editions:
        return None

    def score(e: Edition):
        on_shelf = sum(1 for c in e.copies or [] if c.status == COPY_ON_SHELF)
        sold = sum(1 for c in e.copies or [] if c.status == COPY_SOLD)
        return (
            1 if on_shelf > 0 else 0,
            1 if sold > 0 else 0,
            1 if e.last_fetched_at is not None else 0,
            1 if e.info_status == INFO_COMPLETE else 0,
            e.id,
        )

    return max(editions, key=score)


def _sold_message(editions: list[Edition]) -> str:
    sold_copies: list[Copy] = []
    for e in editions:
        sold_copies.extend([c for c in (e.copies or []) if c.status == COPY_SOLD])
    if not sold_copies:
        return "曾经收藏，已卖出"
    sold_copies.sort(key=lambda c: (c.sold_at or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    latest = sold_copies[0]
    when = ""
    if latest.sold_at:
        dt = latest.sold_at
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        when = dt.astimezone(ZoneInfo(DEFAULT_TIMEZONE)).strftime("%Y-%m")
    loc = latest.last_location_code
    if when and loc:
        return f"曾经收藏，已于 {when} 卖出，最后位置 {loc}"
    if when:
        return f"曾经收藏，已于 {when} 卖出"
    return "曾经收藏，已卖出"


def check_isbn(db: Session, raw: str) -> dict:
    validation = validate_isbn(raw)
    if not validation.valid or not validation.isbn13:
        err = {
            "code": validation.error_code or "INVALID_ISBN",
            "message": validation.error_message or "ISBN 无效",
        }
        return {
            "valid": False,
            "isbn13": None,
            "isbn10": None,
            "raw_isbn": validation.raw_isbn,
            "error": err,
            "exists": False,
            "message": err["message"],
            "on_shelf_count": 0,
            "sold_count": 0,
            "uncollected_count": 0,
            "editions": [],
            "other_versions": [],
        }

    editions = _editions_by_isbn(db, validation.isbn13)
    details = [edition_detail(db, e) for e in editions]
    on_shelf = sold = uncollected = 0
    for d in details:
        on_shelf += int(d["on_shelf_count"])
        sold += int(d["sold_count"])
        uncollected += int(d["uncollected_count"])

    if on_shelf > 0:
        message = "已收藏此版本"
    elif sold > 0:
        message = _sold_message(editions)
    elif editions:
        message = "已有书目记录（未收藏）"
    else:
        message = "工作室未收藏此书"

    return {
        "valid": True,
        "isbn13": validation.isbn13,
        "isbn10": validation.isbn10,
        "raw_isbn": validation.raw_isbn,
        "error": None,
        "exists": bool(editions),
        "message": message,
        "on_shelf_count": on_shelf,
        "sold_count": sold,
        "uncollected_count": uncollected,
        "editions": details,
        "other_versions": [],
    }


# ---------------------------------------------------------------------------
# 会话
# ---------------------------------------------------------------------------
def create_session(db: Session, user: User, payload: dict, request_id: str | None = None) -> dict:
    mode = payload["mode"]
    target = (payload.get("target_level_code") or "").strip() or None
    p0_batch_id = payload.get("p0_batch_id")
    if mode in (SCAN_MODE_CONTINUOUS, SCAN_MODE_ADD):
        if not target:
            raise AppError(422, "VALIDATION_ERROR", "请先选择要录入的书架层位", {"field": "target_level_code"})
        level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == target))
        if level is None:
            raise AppError(422, "VALIDATION_ERROR", f"架位 {target} 不存在", {"target_level_code": target})
        p0_batch_id = None
    elif mode == SCAN_MODE_P0:
        if not get_settings().p0_validation_enabled:
            raise AppError(
                422,
                "P0_CLOSED",
                "P0 验证已结束，P0 专属扫码入口已关闭；请使用连续录入正常入库",
            )
        if p0_batch_id is None:
            raise AppError(422, "VALIDATION_ERROR", "P0 扫码需要指定验证批次", {"field": "p0_batch_id"})
        batch = db.get(P0Batch, p0_batch_id)
        if batch is None:
            raise not_found("P0 验证批次不存在")
        if batch_mode(batch) == P0_MODE_SHELF:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "当前为架层入库验证批次：请使用连续录入在该架层正常入库，无需使用 P0 扫码模式",
            )
        target = None
    else:
        raise AppError(422, "VALIDATION_ERROR", "扫码模式不正确")

    with _LOCK:
        sess = ScanSession(
            mode=mode,
            target_level_code=target,
            p0_batch_id=p0_batch_id,
            created_by=user.id,
            device_id=(payload.get("device_id") or None),
            started_at=utcnow(),
        )
        db.add(sess)
        db.flush()
        record_audit(
            db,
            user.id,
            "scan.session.create",
            "scan_session",
            sess.id,
            after={"mode": mode, "target_level_code": target, "p0_batch_id": p0_batch_id},
            request_id=request_id,
        )
        db.commit()
        return {"session": scan_session_dict(db, sess)}


def finish_session(db: Session, user: User, session_id: int, request_id: str | None = None) -> dict:
    with _LOCK:
        sess = db.get(ScanSession, session_id)
        if sess is None:
            raise not_found("扫码会话不存在")
        if sess.finished_at is None:
            sess.finished_at = utcnow()
            db.flush()
            record_audit(
                db,
                user.id,
                "scan.session.finish",
                "scan_session",
                sess.id,
                after={"target_level_code": sess.target_level_code, "mode": sess.mode},
                request_id=request_id,
            )
            db.commit()
        entries = list(db.scalars(select(ScanEntry).where(ScanEntry.session_id == sess.id)).all())
        summary = {
            "scanned_count": len(entries),
            "created_count": sum(1 for e in entries if e.result == SCAN_CREATED),
            "duplicate_count": sum(1 for e in entries if e.result == SCAN_DUPLICATE),
            "p0_sample_count": sum(1 for e in entries if e.p0_sample_id is not None),
        }
        return {"session": scan_session_dict(db, sess), "summary": summary}


# ---------------------------------------------------------------------------
# 提交扫码
# ---------------------------------------------------------------------------
def _store_response(entry: ScanEntry, response: dict) -> dict:
    encoded = jsonable_encoder(response)
    entry.response_json = encoded
    return encoded


def submit_entry(db: Session, user: User, payload: dict, request_id: str | None = None) -> dict:
    client_uuid = payload["client_uuid"].strip()
    with _LOCK:
        existing = db.scalar(select(ScanEntry).where(ScanEntry.client_uuid == client_uuid))
        if existing is not None:
            if existing.response_json:
                return existing.response_json
            raise conflict("DUPLICATE_REQUEST", "该扫码记录已处理，请刷新查看")

        sess = db.get(ScanSession, payload["session_id"])
        if sess is None:
            raise not_found("扫码会话不存在")
        if sess.finished_at is not None:
            raise conflict("SESSION_CLOSED", "本次扫码已封存，不能继续提交；请重新开始一次会话")

        validation = validate_isbn(payload["raw_barcode"])
        if not validation.valid or not validation.isbn13:
            raise AppError(
                422,
                validation.error_code or "INVALID_ISBN",
                validation.error_message or "ISBN 无效",
                {"raw_barcode": payload["raw_barcode"], "reason": validation.error_code},
            )
        isbn13 = validation.isbn13
        raw = (validation.raw_isbn or payload["raw_barcode"]).strip()
        isbn_payload = {"isbn13": isbn13, "isbn10": validation.isbn10, "raw_isbn": raw}
        # V1.1 杂志支持：977 开头为期刊/杂志条码（ISSN 条码）；可入库但不自动创建 AI 查询任务
        serial_barcode = is_serial_barcode(isbn13)

        entry = ScanEntry(
            session_id=sess.id,
            client_uuid=client_uuid,
            raw_barcode=raw,
            isbn13=isbn13,
            scanned_at=utcnow(),
            result=SCAN_CREATED,
        )

        if sess.mode in (SCAN_MODE_CONTINUOUS, SCAN_MODE_ADD):
            target = sess.target_level_code
            level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == target)) if target else None
            if level is None:
                raise AppError(422, "VALIDATION_ERROR", "目标架位不存在，请重新选择层位")

            existing_editions = _editions_by_isbn(db, isbn13)
            if existing_editions:
                edition = _choose_for_duplicate(existing_editions)
                entry.result = SCAN_DUPLICATE
                entry.edition_id = edition.id
                db.add(entry)
                db.flush()
                job = active_job_for_edition(db, edition.id) or latest_job_for_edition(db, edition.id)
                record_audit(
                    db,
                    user.id,
                    "scan.duplicate",
                    "edition",
                    edition.id,
                    after={"isbn13": isbn13, "target_level_code": target, "entry_id": entry.id},
                    request_id=request_id,
                )
                resp = {
                    "entry": scan_entry_dict(entry),
                    "action": "duplicate",
                    "duplicate": True,
                    "isbn": isbn_payload,
                    "edition": edition_detail(db, edition),
                    "copy": None,
                    "job": job_dict(job),
                    "p0_sample": None,
                    "budget_paused": False,
                    "serial_barcode": serial_barcode,
                    "lookup_skipped": serial_barcode,
                }
                stored = _store_response(entry, resp)
                db.commit()
                return stored

            edition = Edition(
                isbn13=isbn13,
                isbn10=validation.isbn10,
                raw_isbn=raw,
                info_status=INFO_PENDING if serial_barcode else INFO_QUERYING,
                language="zh-CN",
            )
            db.add(edition)
            db.flush()
            edition.missing_fields_json = compute_missing_fields(edition)

            max_order = db.scalar(
                select(func.max(Copy.shelf_order)).where(
                    Copy.shelf_level_code == target, Copy.status == COPY_ON_SHELF
                )
            )
            order = int(max_order or 0) + 1
            copy = Copy(
                edition_id=edition.id,
                status=COPY_ON_SHELF,
                shelf_level_code=target,
                shelf_order=order,
                acquired_at=utcnow(),
                created_by=user.id,
                client_uuid=client_uuid,
            )
            db.add(copy)
            db.flush()

            if serial_barcode:
                # 期刊/杂志条码：直接入库（待补充），不创建 AI 查询任务、不消耗首次建库预算
                job, created, budget_paused = None, False, False
                edition.info_status = INFO_PENDING
                edition.missing_fields_json = compute_missing_fields(edition)
            else:
                job, created, budget_paused = enqueue_lookup_job(db, edition, created_by=user.id)
                if budget_paused:
                    edition.info_status = INFO_PENDING
                    edition.missing_fields_json = compute_missing_fields(edition)
                    edition.version += 1
            entry.edition_id = edition.id
            entry.copy_id = copy.id
            entry.job_id = job.id if (job is not None and created) else None
            entry.result = SCAN_CREATED
            entry.created_edition = True
            db.add(entry)
            db.flush()

            record_audit(
                db,
                user.id,
                "scan.create",
                "edition",
                edition.id,
                after={
                    "isbn13": isbn13,
                    "target_level_code": target,
                    "copy_id": copy.id,
                    "shelf_order": order,
                    "entry_id": entry.id,
                    "job_id": entry.job_id,
                    "budget_paused": bool(budget_paused),
                    "serial_barcode": serial_barcode,
                    "lookup_skipped": serial_barcode,
                },
                request_id=request_id,
            )
            resp = {
                "entry": scan_entry_dict(entry),
                "action": "created",
                "duplicate": False,
                "isbn": isbn_payload,
                "edition": edition_detail(db, edition),
                "copy": copy_dict(copy),
                "job": job_dict(job),
                "p0_sample": None,
                "budget_paused": bool(budget_paused),
                "serial_barcode": serial_barcode,
                "lookup_skipped": serial_barcode,
            }
            stored = _store_response(entry, resp)
            db.commit()
            return stored

        # ---- P0 模式 ----
        if not get_settings().p0_validation_enabled:
            raise AppError(
                422,
                "P0_CLOSED",
                "P0 验证已结束，P0 专属扫码入口已关闭；请使用连续录入正常入库",
            )
        batch = db.get(P0Batch, sess.p0_batch_id) if sess.p0_batch_id else None
        if batch is None:
            raise not_found("P0 验证批次不存在")
        if batch_mode(batch) == P0_MODE_SHELF:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "当前为架层入库验证批次：请使用连续录入在该架层正常入库，无需使用 P0 扫码模式",
            )
        sample_type = (payload.get("p0_sample_type") or "").strip()
        if not sample_type or sample_type not in P0_SAMPLE_TYPE_MAP:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                "P0 扫码需要选择样本类型",
                {"field": "p0_sample_type", "allowed": list(P0_SAMPLE_TYPE_MAP)},
            )
        result = ensure_p0_sample(
            db,
            batch,
            isbn_raw=payload["raw_barcode"],
            sample_type=sample_type,
            raw_barcode=raw,
            user=user,
        )
        sample: P0Sample = result["sample"]
        edition: Edition = result["edition"]
        job: Job | None = result["job"]
        duplicate = bool(result["duplicate"])
        entry.result = SCAN_DUPLICATE if duplicate else SCAN_CREATED
        entry.edition_id = edition.id
        entry.p0_sample_id = sample.id
        entry.job_id = job.id if (job is not None and result.get("job_created")) else None
        entry.created_edition = bool(result.get("edition_created"))
        db.add(entry)
        db.flush()

        p0_item = sample_item_by_id(db, sample.id) or {}
        record_audit(
            db,
            user.id,
            "scan.p0" if not duplicate else "scan.p0.duplicate",
            "p0_sample",
            sample.id,
            after={
                "isbn13": isbn13,
                "sample_type": sample_type,
                "edition_id": edition.id,
                "entry_id": entry.id,
                "budget_paused": bool(result["budget_paused"]),
            },
            request_id=request_id,
        )
        resp = {
            "entry": scan_entry_dict(entry),
            "action": "duplicate" if duplicate else "created",
            "duplicate": duplicate,
            "isbn": isbn_payload,
            "edition": edition_detail(db, edition),
            "copy": None,
            "job": job_dict(job),
            "p0_sample": p0_item,
            "budget_paused": bool(result["budget_paused"]),
        }
        stored = _store_response(entry, resp)
        db.commit()
        return stored


# ---------------------------------------------------------------------------
# 新增复本
# ---------------------------------------------------------------------------
def add_copy(db: Session, user: User, edition_id: int, payload: dict, request_id: str | None = None) -> dict:
    client_uuid = payload["client_uuid"].strip()
    with _LOCK:
        existing_copy = db.scalar(select(Copy).where(Copy.client_uuid == client_uuid))
        if existing_copy is not None:
            edition = db.get(Edition, existing_copy.edition_id)
            if edition is None:
                raise not_found("书目不存在")
            return {"copy": copy_dict(existing_copy), "edition": edition_detail(db, edition)}

        edition = db.get(Edition, edition_id)
        if edition is None or edition.deleted_at is not None:
            raise not_found("书目不存在")
        level_code = (payload.get("shelf_level_code") or "").strip()
        level = db.scalar(select(ShelfLevel).where(ShelfLevel.code == level_code))
        if level is None:
            raise AppError(422, "VALIDATION_ERROR", f"架位 {level_code} 不存在", {"shelf_level_code": level_code})
        if db.scalar(select(ScanEntry).where(ScanEntry.client_uuid == client_uuid)) is not None:
            raise conflict("DUPLICATE_REQUEST", "该请求编号已用于一次扫码，请刷新后重试")

        max_order = db.scalar(
            select(func.max(Copy.shelf_order)).where(
                Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF
            )
        )
        order = int(max_order or 0) + 1
        copy = Copy(
            edition_id=edition.id,
            volume_label=(payload.get("volume_label") or None),
            status=COPY_ON_SHELF,
            shelf_level_code=level_code,
            shelf_order=order,
            acquired_at=utcnow(),
            created_by=user.id,
            client_uuid=client_uuid,
        )
        db.add(copy)
        db.flush()
        record_audit(
            db,
            user.id,
            "copy.add",
            "copy",
            copy.id,
            after={
                "edition_id": edition.id,
                "shelf_level_code": level_code,
                "shelf_order": order,
                "scan_session_id": payload.get("scan_session_id"),
            },
            request_id=request_id,
        )
        resp = {"copy": copy_dict(copy), "edition": edition_detail(db, edition)}
        db.commit()
        return resp


# ---------------------------------------------------------------------------
# 撤销与层内重排
# ---------------------------------------------------------------------------
def renumber_level(db: Session, level_code: str) -> None:
    copies = list(
        db.scalars(
            select(Copy)
            .where(Copy.shelf_level_code == level_code, Copy.status == COPY_ON_SHELF)
            .order_by(Copy.shelf_order, Copy.id)
        ).all()
    )
    if not copies:
        return
    for idx, c in enumerate(copies, start=1):
        c.shelf_order = -idx
    db.flush()
    for idx, c in enumerate(copies, start=1):
        c.shelf_order = idx
    db.flush()


def _edition_has_refs(db: Session, edition_id: int) -> bool:
    checks = [
        select(func.count(Copy.id)).where(Copy.edition_id == edition_id),
        select(func.count(P0Sample.id)).where(P0Sample.edition_id == edition_id),
        select(func.count(LookupResult.id)).where(LookupResult.edition_id == edition_id),
        select(func.count(ScanEntry.id)).where(ScanEntry.edition_id == edition_id),
    ]
    return any((db.scalar(q) or 0) > 0 for q in checks)


def undo_last(db: Session, user: User, session_id: int, request_id: str | None = None) -> dict:
    with _LOCK:
        sess = db.get(ScanSession, session_id)
        if sess is None:
            raise not_found("扫码会话不存在")
        if sess.finished_at is not None:
            raise conflict(
                "UNDO_NOT_AVAILABLE",
                "本次扫描已封存，不能撤销；请到图书详情页处理",
            )
        last = db.scalar(
            select(ScanEntry).where(ScanEntry.session_id == sess.id).order_by(ScanEntry.id.desc()).limit(1)
        )
        if last is None:
            raise conflict("UNDO_NOT_AVAILABLE", "本次会话还没有可撤销的扫码记录")

        job = db.get(Job, last.job_id) if last.job_id else None
        if last.result == SCAN_CREATED and job is not None:
            if job.status == JOB_QUEUED:
                job.status = JOB_CANCELED
                job.finished_at = utcnow()
                job.error = "用户撤销扫码，任务取消"
            elif job.status == JOB_RUNNING:
                raise conflict(
                    "UNDO_NOT_AVAILABLE",
                    "资料查询正在进行，不能通过扫码撤销；请稍后到图书详情页处理",
                )
            else:
                raise conflict(
                    "UNDO_NOT_AVAILABLE",
                    "资料查询已完成，不能通过扫码撤销；请到图书详情页处理",
                )

        entry_id = last.id
        edition_id = last.edition_id
        copy_id = last.copy_id
        sample_id = last.p0_sample_id
        # 只有“新建样本”的扫码记录才能撤销时删除样本；重复扫码（duplicate）只是指向已有样本，
        # 撤销该记录绝不能删除既有样本（尤其是已核对样本）。
        delete_sample_on_undo = bool(sample_id and last.result == SCAN_CREATED)
        created_edition = bool(last.created_edition)
        level_code: str | None = None
        if copy_id:
            copy = db.get(Copy, copy_id)
            if copy is not None:
                level_code = copy.shelf_level_code

        # 先解除外键引用，再删记录，避免 SQLite 外键约束顺序问题
        last.edition_id = None
        last.copy_id = None
        last.p0_sample_id = None
        last.job_id = None
        db.flush()
        db.delete(last)
        db.flush()

        if delete_sample_on_undo and sample_id:
            sample = db.get(P0Sample, sample_id)
            if sample is not None:
                db.delete(sample)
                db.flush()
        if copy_id:
            copy = db.get(Copy, copy_id)
            if copy is not None:
                db.delete(copy)
                db.flush()
            if level_code:
                renumber_level(db, level_code)
        if created_edition and edition_id:
            if not _edition_has_refs(db, edition_id):
                edition = db.get(Edition, edition_id)
                if edition is not None:
                    db.delete(edition)
                    db.flush()

        record_audit(
            db,
            user.id,
            "scan.undo",
            "scan_entry",
            entry_id,
            after={
                "session_id": sess.id,
                "edition_id": edition_id,
                "copy_id": copy_id,
                "p0_sample_id": sample_id,
                "canceled_job_id": job.id if job is not None and job.status == JOB_CANCELED else None,
            },
            request_id=request_id,
        )
        db.commit()
        return {"ok": True, "undone_entry_id": entry_id, "message": "已撤销上一本"}
