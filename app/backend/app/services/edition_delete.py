"""彻底删除书目（如 ISBN 扫错等录入错误的清理）。

语义与边界：
- 删除书目本身 + 全部实体册（在架/已卖出/未收藏）+ 电子书记录与物理文件 + 封面文件
  + 作者/标签关联 + 查询任务/查询结果 + 仅属于该书的套装记录；
- 在架实体册删除后，受影响架层重新连续编号 1..N；
- **保留**操作审计（记录删除人/时间与完整删除前快照）与扫码流水（仅解除关联，raw_barcode/isbn 保留追溯）；
- **保留** AI 用量记录（费用统计不因删书而丢失；edition_id/job_id 置空）；
- 关联已归档 P0/A01 验证样本的书目禁止删除（保持 P0 记录与指标完整）；
- 资料查询进行中（queued/running）的书目暂不允许删除，避免 worker 回写冲突；
- 不提供网页/接口级“恢复”：这是不可恢复操作，需输入「删除」确认。
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import COPY_ON_SHELF, COPY_SOLD, COPY_UNCOLLECTED, JOB_QUEUED, JOB_RUNNING
from ..errors import AppError, conflict, not_found
from ..models import (
    AiUsage,
    BookSet,
    Copy,
    EbookFile,
    Edition,
    EditionContributor,
    EditionTag,
    Job,
    LookupResult,
    P0Sample,
    ScanEntry,
    User,
)
from .audit import record_audit
from .copies import COPY_LOCK, _renumber_level
from .scan import _LOCK as SCAN_LOCK

logger = logging.getLogger("yijiashu.edition_delete")

DELETE_CONFIRM_TEXT = "删除"


def _iso(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _p0_count(db: Session, edition_id: int) -> int:
    return int(db.scalar(select(func.count(P0Sample.id)).where(P0Sample.edition_id == edition_id)) or 0)


def _active_job(db: Session, edition_id: int) -> Job | None:
    return db.scalar(
        select(Job)
        .where(
            Job.target_type == "edition",
            Job.target_id == edition_id,
            Job.status.in_([JOB_QUEUED, JOB_RUNNING]),
        )
        .order_by(Job.id.desc())
        .limit(1)
    )


def delete_block_reason(db: Session, edition_id: int) -> str | None:
    """返回禁止删除的原因；可删除时返回 None（供详情页展示/禁用按钮）。"""
    if _p0_count(db, edition_id) > 0:
        return "该书目关联已归档的 P0/A01 验证样本，为保持验收记录完整，不能彻底删除。"
    active = _active_job(db, edition_id)
    if active is not None:
        return "该书的资料查询正在进行中，请等待查询完成后再彻底删除。"
    return None


def _safe_unlink(path: Path, base: Path) -> bool:
    """仅允许删除 base 目录内的文件；删除成功返回 True。"""
    try:
        resolved = path.resolve()
        base_resolved = base.resolve()
        if base_resolved not in resolved.parents:
            logger.warning("skip unlink outside base: %s", path)
            return False
        if not resolved.is_file():
            return False
        resolved.unlink()
        return True
    except Exception as exc:  # pragma: no cover - 文件系统异常兜底
        logger.warning("unlink failed %s: %s", path, exc)
        return False


def delete_edition(
    db: Session,
    user: User,
    edition_id: int,
    confirm: str,
    *,
    request_id: str | None = None,
) -> dict:
    """彻底删除书目；返回删除摘要。调用方负责 CSRF/登录（API 依赖）。"""
    if (confirm or "").strip() != DELETE_CONFIRM_TEXT:
        raise AppError(
            422,
            "DELETE_CONFIRM_REQUIRED",
            f"请输入「{DELETE_CONFIRM_TEXT}」确认彻底删除",
            {"field": "confirm"},
        )

    settings = get_settings()
    covers_path = Path(settings.covers_path)
    ebooks_path = Path(settings.ebooks_path)

    # 与扫码入库/实体册操作串行，避免删除过程中又有新复本写入。
    with SCAN_LOCK, COPY_LOCK:
        db.expire_all()
        edition = db.get(Edition, edition_id)
        if edition is None or edition.deleted_at is not None:
            raise not_found("书目不存在")

        if _p0_count(db, edition.id) > 0:
            raise conflict(
                "P0_FROZEN",
                "该书目关联已归档的 P0/A01 验证样本，为保持验收记录完整，不能彻底删除",
            )
        active = _active_job(db, edition.id)
        if active is not None:
            raise conflict(
                "DELETE_ACTIVE_JOB",
                "该书的资料查询正在进行中，请等待查询完成后再删除",
                {"job_id": active.id, "status": active.status},
            )

        copies = list(db.scalars(select(Copy).where(Copy.edition_id == edition.id).order_by(Copy.id)).all())
        copy_ids = [c.id for c in copies]
        on_shelf_levels = sorted({c.shelf_level_code for c in copies if c.status == COPY_ON_SHELF and c.shelf_level_code})
        ebooks = list(db.scalars(select(EbookFile).where(EbookFile.edition_id == edition.id).order_by(EbookFile.id)).all())
        ebook_ids = [e.id for e in ebooks]
        lookup_results = list(
            db.scalars(select(LookupResult).where(LookupResult.edition_id == edition.id).order_by(LookupResult.id)).all()
        )
        lookup_result_ids = [r.id for r in lookup_results]
        jobs = list(
            db.scalars(
                select(Job)
                .where(Job.target_type == "edition", Job.target_id == edition.id)
                .order_by(Job.id)
            ).all()
        )
        job_ids = {j.id for j in jobs}
        job_ids.update(int(r.job_id) for r in lookup_results if r.job_id is not None)
        scan_entries = list(
            db.scalars(
                select(ScanEntry)
                .where(
                    or_(
                        ScanEntry.edition_id == edition.id,
                        ScanEntry.copy_id.in_(copy_ids) if copy_ids else False,
                    )
                )
                .order_by(ScanEntry.id)
            ).all()
        )
        scan_entry_ids = [s.id for s in scan_entries]
        ai_usage_rows = list(db.scalars(select(AiUsage).where(AiUsage.edition_id == edition.id)).all())
        ai_usage_ids = [a.id for a in ai_usage_rows]
        author_links = list(edition.contributor_links or [])
        tag_links = list(edition.tag_links or [])
        set_id = edition.set_id
        set_row = db.get(BookSet, set_id) if set_id else None

        snapshot: dict[str, Any] = {
            "edition": {
                "id": edition.id,
                "isbn13": edition.isbn13,
                "isbn10": edition.isbn10,
                "raw_isbn": edition.raw_isbn,
                "title": edition.title,
                "subtitle": edition.subtitle,
                "edition_statement": edition.edition_statement,
                "publisher": edition.publisher,
                "publish_date": edition.publish_date,
                "binding": edition.binding,
                "pages": edition.pages,
                "price": edition.price,
                "language": edition.language,
                "authors": [{"name": link.contributor.name if link.contributor else None, "role": link.role} for link in author_links],
                "tags": [link.tag.name for link in tag_links if link.tag is not None],
                "set_id": set_id,
                "set_name": set_row.name if set_row is not None else None,
                "volume_label": edition.volume_label,
                "volume_index": edition.volume_index,
                "volume_total": edition.volume_total,
                "cover_path": edition.cover_path,
                "info_status": edition.info_status,
                "ebook_status": edition.ebook_status,
                "key_flag": edition.key_flag,
                "manual_fields": edition.manual_fields_json or [],
                "created_at": _iso(edition.created_at),
                "updated_at": _iso(edition.updated_at),
                "version": edition.version,
            },
            "copies": [
                {
                    "id": c.id,
                    "status": c.status,
                    "volume_label": c.volume_label,
                    "shelf_level_code": c.shelf_level_code,
                    "shelf_order": c.shelf_order,
                    "last_location_code": c.last_location_code,
                    "sold_at": _iso(c.sold_at),
                    "sold_note": c.sold_note,
                }
                for c in copies
            ],
            "ebooks": [
                {
                    "id": e.id,
                    "filename": e.filename,
                    "stored_name": e.stored_name,
                    "format": e.format,
                    "mime": e.mime,
                    "size_bytes": e.size_bytes,
                    "sha256": e.sha256,
                }
                for e in ebooks
            ],
            "jobs": sorted(job_ids),
            "lookup_result_ids": lookup_result_ids,
            "scan_entry_ids": scan_entry_ids,
            "ai_usage_ids": ai_usage_ids,
            "cover_path": edition.cover_path,
        }

        edition_pk = int(edition.id)
        title = edition.title or f"书目 #{edition_pk}"
        isbn13 = edition.isbn13
        cover_files: list[Path] = []
        if edition.cover_path:
            cover_files.append(covers_path / Path(edition.cover_path).name)
        # 清理同一书目遗留的封面文件（自动/手动封面可能换过名）
        try:
            cover_files.extend(p for p in covers_path.glob(f"cover_{edition_pk}_*.jpg") if p not in cover_files)
        except Exception:  # pragma: no cover
            pass
        ebook_files = [ebooks_path / Path(e.stored_name).name for e in ebooks]

        # 1) 扫码流水保留原始条码，仅解除关联（避免悬挂外键/复用 ID 误导）
        if scan_entry_ids:
            db.execute(
                update(ScanEntry)
                .where(ScanEntry.id.in_(scan_entry_ids))
                .values(edition_id=None, copy_id=None, job_id=None)
            )
        if job_ids:
            db.execute(update(ScanEntry).where(ScanEntry.job_id.in_(job_ids)).values(job_id=None))
            db.execute(update(AiUsage).where(AiUsage.job_id.in_(job_ids)).values(job_id=None))
        if ai_usage_ids:
            db.execute(update(AiUsage).where(AiUsage.id.in_(ai_usage_ids)).values(edition_id=None))

        # 2) 查询结果与任务（活动任务已在上方拦截）
        db.execute(delete(LookupResult).where(LookupResult.edition_id == edition.id))
        if job_ids:
            db.execute(delete(Job).where(Job.id.in_(job_ids)))

        # 3) 电子书记录、实体册、关联表与书目
        db.execute(delete(EbookFile).where(EbookFile.edition_id == edition.id))
        if copy_ids:
            db.execute(delete(Copy).where(Copy.id.in_(copy_ids)))
        db.execute(delete(EditionContributor).where(EditionContributor.edition_id == edition.id))
        db.execute(delete(EditionTag).where(EditionTag.edition_id == edition.id))
        db.execute(delete(Edition).where(Edition.id == edition.id))
        db.flush()

        # 4) 删除后无其他书目的套装记录一并清理
        set_deleted = False
        if set_row is not None:
            remaining = int(
                db.scalar(select(func.count(Edition.id)).where(Edition.set_id == set_row.id)) or 0
            )
            if remaining == 0:
                db.execute(delete(BookSet).where(BookSet.id == set_row.id))
                set_deleted = True

        # 5) 受影响层重新连续编号 1..N
        for code in on_shelf_levels:
            _renumber_level(db, code)

        # 6) 审计：保留完整删除前快照与删除摘要，供操作记录追溯
        summary = {
            "edition_id": edition_pk,
            "title": title,
            "isbn13": isbn13,
            "deleted": True,
            "copies_deleted": len(copies),
            "on_shelf_deleted": sum(1 for c in copies if c.status == COPY_ON_SHELF),
            "sold_deleted": sum(1 for c in copies if c.status == COPY_SOLD),
            "uncollected_deleted": sum(1 for c in copies if c.status == COPY_UNCOLLECTED),
            "ebooks_deleted": len(ebooks),
            "cover_files": [p.name for p in cover_files],
            "ebook_files": [p.name for p in ebook_files],
            "lookup_results_deleted": len(lookup_result_ids),
            "jobs_deleted": len(job_ids),
            "scan_entries_unlinked": len(scan_entry_ids),
            "ai_usage_kept": len(ai_usage_ids),
            "sets_deleted": set_deleted,
            "levels_reordered": on_shelf_levels,
        }
        before = snapshot
        record_audit(
            db,
            user.id,
            "edition.delete",
            "edition",
            edition_pk,
            before=before,
            after=summary,
            request_id=request_id,
        )
        db.commit()

        # 7) 提交成功后 best-effort 清理物理文件（封面 + 电子书）
        removed: list[str] = []
        failed: list[str] = []
        for path, base in [(p, covers_path) for p in cover_files] + [(p, ebooks_path) for p in ebook_files]:
            if _safe_unlink(path, base):
                removed.append(path.name)
            elif path.exists():
                failed.append(path.name)
        if failed:
            logger.warning("edition delete committed but files cleanup incomplete: %s", failed)
        # 清理该书封面缩略图缓存
        try:
            thumbs = covers_path / "thumbs"
            if thumbs.is_dir():
                for thumb in thumbs.glob(f"cover_{edition_pk}_*.jpg"):
                    try:
                        thumb.unlink()
                    except Exception:
                        pass
        except Exception:
            pass

        return {
            "ok": True,
            "deleted": {
                "edition_id": summary["edition_id"],
                "title": title,
                "isbn13": isbn13,
                "copies": len(copies),
                "on_shelf": summary["on_shelf_deleted"],
                "sold": summary["sold_deleted"],
                "uncollected": summary["uncollected_deleted"],
                "ebooks": len(ebooks),
                "cover_removed": len([f for f in removed if f.startswith(f"cover_{edition_pk}_")]) > 0,
                "lookup_results": len(lookup_result_ids),
                "jobs": len(job_ids),
                "levels_reordered": on_shelf_levels,
                "sets_deleted": set_deleted,
            },
            "files": {"removed": removed, "failed": failed},
            "message": f"已彻底删除《{title}》",
        }
