"""ORM → API 响应字典。字段口径遵循 app/docs/API-CONTRACT.md。"""
from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..constants import (
    COPY_ON_SHELF,
    COPY_PENDING_LOCATION,
    COPY_SOLD,
    COPY_UNCOLLECTED,
    INFO_STATUS_LABELS,
    JOB_QUEUED,
    JOB_RUNNING,
)
from ..models import (
    Copy,
    EbookFile,
    Edition,
    Job,
    P0Sample,
    ScanEntry,
    ScanSession,
    User,
)
from .rules import get_authors


def level_label(code: str | None, order: int | None = None) -> str | None:
    if not code:
        return None
    shelf = code[0].upper()
    try:
        level_no = int(code[1:])
    except Exception:
        level_no = 0
    base = f"{shelf} 架第 {level_no} 层"
    if order is not None:
        return f"{base}，左起第 {order} 本"
    return base


def copy_dict(copy: Copy) -> dict:
    on_shelf = copy.status == COPY_ON_SHELF and copy.shelf_level_code is not None
    return {
        "id": copy.id,
        "edition_id": copy.edition_id,
        "volume_label": copy.volume_label,
        "status": copy.status,
        "shelf_level_code": copy.shelf_level_code,
        "shelf_order": copy.shelf_order,
        "location_label": level_label(copy.shelf_level_code, copy.shelf_order) if on_shelf else None,
        "last_location_code": copy.last_location_code,
        "sold_at": copy.sold_at,
        "sold_note": copy.sold_note,
        "acquired_at": copy.acquired_at,
        "created_at": copy.created_at,
    }


def _copy_counts(edition: Edition) -> dict:
    copies = list(edition.copies or [])
    on_shelf = [c for c in copies if c.status == COPY_ON_SHELF]
    sold = [c for c in copies if c.status == COPY_SOLD]
    uncollected = [c for c in copies if c.status == COPY_UNCOLLECTED]
    pending = [c for c in copies if c.status == COPY_PENDING_LOCATION]
    if on_shelf:
        summary = "on_shelf"
    elif sold:
        summary = "sold"
    elif pending:
        summary = COPY_PENDING_LOCATION
    else:
        summary = "uncollected"
    first = sorted(on_shelf, key=lambda c: (c.shelf_level_code or "", c.shelf_order or 0))[0] if on_shelf else None
    return {
        "status_summary": summary,
        "copy_count": len(copies),
        "on_shelf_count": len(on_shelf),
        "sold_count": len(sold),
        "uncollected_count": len(uncollected),
        "pending_location_count": len(pending),
        "first_on_shelf": first,
    }


def _category_names(edition: Edition) -> tuple[str | None, str | None]:
    cat = edition.category
    if cat is None:
        return None, None
    if cat.parent_id and cat.parent is not None:
        return cat.parent.name, cat.name
    return cat.name, None


def _tag_names(edition: Edition) -> list[str]:
    links = list(edition.tag_links or [])
    names = []
    for link in links:
        tag = getattr(link, "tag", None)
        if tag is not None and tag.name not in names:
            names.append(tag.name)
    return names


def _cover_url(edition: Edition, *, thumb: bool = False) -> str | None:
    if edition.cover_path:
        # manual=1 让前端 BookCover 对用户手动上传/拍摄的封面跳过“自动抓取图”的比例/亮度过滤；
        # h=封面文件摘要：封面替换后 URL 立即变化，可安全长缓存；thumb=列表/卡片小图（≤300px）
        manual = "&manual=1" if str(edition.cover_source_url or "").startswith("manual") else ""
        stem = str(edition.cover_path).replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        digest = stem.rsplit("_", 1)[-1] if "_" in stem else ""
        h = f"&h={digest}" if digest else ""
        size = "&size=thumb" if thumb else ""
        return f"/api/covers/{edition.id}?v={edition.version}{manual}{h}{size}"
    return None


def job_dict(job: Job | None) -> dict | None:
    if job is None:
        return None
    return {
        "id": job.id,
        "type": job.type,
        "status": job.status,
        "target_type": job.target_type,
        "target_id": job.target_id,
        "attempts": job.attempts,
        "max_attempts": job.max_attempts,
        "error": job.error,
        "created_at": job.created_at,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
        "result": job.result_json,
    }


def _user_display_names(db: Session, user_ids: set[int]) -> dict[int, str]:
    ids = {uid for uid in user_ids if uid is not None}
    if not ids:
        return {}
    rows = db.execute(select(User.id, User.display_name).where(User.id.in_(ids))).all()
    return {int(row[0]): row[1] for row in rows}


def ebook_dict(ebook: EbookFile, uploaded_by_name: str | None = None) -> dict:
    """电子书文件响应字典（V1.0 补齐；下载地址需登录鉴权）。"""
    return {
        "id": ebook.id,
        "edition_id": ebook.edition_id,
        "filename": ebook.filename,
        "format": ebook.format,
        "mime": ebook.mime,
        "size_bytes": ebook.size_bytes,
        "file_url": f"/api/ebooks/{ebook.id}/file",
        "uploaded_by_name": uploaded_by_name,
        "created_at": ebook.created_at,
    }


def _copy_items_with_layer(db: Session, edition: Edition) -> list[dict]:
    """实体册序列化；在架副本补充层内位置/总数，供详情页正确启用上移/下移（按整层判断）。"""
    items: list[dict] = []
    copies = sorted(
        edition.copies or [], key=lambda c: (c.shelf_level_code or "", c.shelf_order or 0, c.id)
    )
    totals: dict[str, int] = {}
    for c in copies:
        item = copy_dict(c)
        if c.status == COPY_ON_SHELF and c.shelf_level_code:
            code = c.shelf_level_code
            if code not in totals:
                totals[code] = int(
                    db.scalar(
                        select(func.count(Copy.id)).where(
                            Copy.shelf_level_code == code, Copy.status == COPY_ON_SHELF
                        )
                    )
                    or 0
                )
            before = int(
                db.scalar(
                    select(func.count(Copy.id)).where(
                        Copy.shelf_level_code == code,
                        Copy.status == COPY_ON_SHELF,
                        Copy.shelf_order < (c.shelf_order or 0),
                    )
                )
                or 0
            )
            item["layer_position"] = before + 1
            item["layer_count"] = totals[code]
        items.append(item)
    return items


def book_list_item(edition: Edition) -> dict:
    counts = _copy_counts(edition)
    first = counts["first_on_shelf"]
    l1, l2 = _category_names(edition)
    authors = get_authors(edition)
    tags = _tag_names(edition)
    sold_copies = [c for c in (edition.copies or []) if c.status == COPY_SOLD]
    sold_last = max(sold_copies, key=lambda c: (c.sold_at.timestamp() if c.sold_at else 0.0)) if sold_copies else None
    return {
        "id": edition.id,
        "isbn13": edition.isbn13,
        "title": edition.title,
        "subtitle": edition.subtitle,
        "edition_statement": edition.edition_statement,
        "authors": authors,
        "publisher": edition.publisher,
        "publish_date": edition.publish_date,
        "category_l1": l1,
        "category_l2": l2,
        "tags": tags,
        "info_status": edition.info_status,
        "info_status_label": INFO_STATUS_LABELS.get(edition.info_status, edition.info_status),
        "ebook_status": edition.ebook_status,
        "ebook_count": len(edition.ebooks or []),
        "key_flag": edition.key_flag,
        "cover_url": _cover_url(edition, thumb=True),
        "set_name": edition.book_set.name if edition.book_set is not None else None,
        "volume_label": edition.volume_label,
        "volume_index": edition.volume_index,
        "volume_total": edition.volume_total,
        "location": first.shelf_level_code if first else None,
        "location_label": level_label(first.shelf_level_code, first.shelf_order) if first else None,
        # 已卖出书目：供书库显示“原位置 + 售出月份”（多册时取最近一次卖出）
        "last_location_code": sold_last.last_location_code if sold_last else None,
        "sold_at": sold_last.sold_at if sold_last else None,
        "sold_note": sold_last.sold_note if sold_last else None,
        "status_summary": counts["status_summary"],
        "copy_count": counts["copy_count"],
        "on_shelf_count": counts["on_shelf_count"],
        "sold_count": counts["sold_count"],
        "uncollected_count": counts["uncollected_count"],
        "updated_at": edition.updated_at,
    }


def edition_detail(db: Session, edition: Edition, *, include_p0: bool = True) -> dict:
    counts = _copy_counts(edition)
    l1, l2 = _category_names(edition)
    authors = get_authors(edition)
    tags = _tag_names(edition)

    active_job = db.scalar(
        select(Job)
        .where(
            Job.target_type == "edition",
            Job.target_id == edition.id,
            Job.type == "lookup",
            Job.status.in_([JOB_QUEUED, JOB_RUNNING]),
        )
        .order_by(Job.id.desc())
        .limit(1)
    )
    last_job = db.scalar(
        select(Job)
        .where(Job.target_type == "edition", Job.target_id == edition.id, Job.type == "lookup")
        .order_by(Job.id.desc())
        .limit(1)
    )
    p0_ids: list[int] = []
    p0_ref_count = int(
        db.scalar(select(func.count(P0Sample.id)).where(P0Sample.edition_id == edition.id)) or 0
    )
    # P0 关闭后不再向图书详情暴露 P0 样本入口/提示（P0 数据与归档报告仍保留）
    if include_p0 and get_settings().p0_validation_enabled:
        p0_ids = list(
            db.scalars(select(P0Sample.id).where(P0Sample.edition_id == edition.id).order_by(P0Sample.id)).all()
        )
    # 彻底删除保护：P0 归档样本 / 资料查询进行中时不可删除
    delete_block_reason: str | None = None
    if p0_ref_count > 0:
        delete_block_reason = "该书目关联已归档的 P0/A01 验证样本，为保持验收记录完整，不能彻底删除。"
    elif active_job is not None:
        delete_block_reason = "该书的资料查询正在进行中，请等待查询完成后再彻底删除。"

    # 分册管理保护（方案 B）：P0 冻结样本 / 查询中不可新增分册；拆分还要求至少 2 册
    volume_create_block_reason: str | None = None
    if p0_ref_count > 0:
        volume_create_block_reason = "该书目关联已归档的 P0/A01 验证样本，为保持验收记录完整，不能新增或拆分分册。"
    elif active_job is not None:
        volume_create_block_reason = "该书的资料查询正在进行中，请等待查询完成后再管理分册。"
    split_block_reason: str | None = None
    if p0_ref_count > 0:
        split_block_reason = "该书目关联已归档的 P0/A01 验证样本，为保持验收记录完整，不能拆分分册。"
    elif active_job is not None:
        split_block_reason = "该书的资料查询正在进行中，请等待查询完成后再拆分分册。"
    elif counts["copy_count"] < 2:
        split_block_reason = "该书目只有 1 册实体册，无需拆分；可直接编辑分册字段（丛书/套装、分册标签、序号/总数），或扫码时选择新增分册。"

    # 同套分册（含当前书）；无套装为空
    set_volumes: list[dict] = []
    if edition.set_id:
        siblings = list(db.scalars(select(Edition).where(Edition.set_id == edition.set_id)).all())
        siblings.sort(key=lambda e: (e.volume_index is None, e.volume_index or 0, e.id))
        for e in siblings:
            c = _copy_counts(e)
            set_volumes.append(
                {
                    "id": e.id,
                    "title": e.title,
                    "volume_label": e.volume_label,
                    "volume_index": e.volume_index,
                    "volume_total": e.volume_total,
                    "status_summary": c["status_summary"],
                    "copy_count": c["copy_count"],
                    "cover_url": _cover_url(e, thumb=True),
                    "info_status": e.info_status,
                    "ebook_status": e.ebook_status,
                    "is_current": e.id == edition.id,
                }
            )

    toc = edition.toc_json if isinstance(edition.toc_json, list) else None
    ebook_rows = sorted(edition.ebooks or [], key=lambda e: e.id)
    ebook_names = _user_display_names(db, {e.uploaded_by for e in ebook_rows if e.uploaded_by})
    ebooks = [ebook_dict(e, ebook_names.get(e.uploaded_by)) for e in ebook_rows]
    return {
        "id": edition.id,
        "isbn13": edition.isbn13,
        "isbn10": edition.isbn10,
        "raw_isbn": edition.raw_isbn,
        "title": edition.title,
        "subtitle": edition.subtitle,
        "original_title": edition.original_title,
        "edition_statement": edition.edition_statement,
        "authors": authors,
        "publisher": edition.publisher,
        "publish_date": edition.publish_date,
        "binding": edition.binding,
        "pages": edition.pages,
        "price": edition.price,
        "language": edition.language,
        "set_id": edition.set_id,
        "set_name": edition.book_set.name if edition.book_set is not None else None,
        "volume_label": edition.volume_label,
        "volume_index": edition.volume_index,
        "volume_total": edition.volume_total,
        "category_l1": l1,
        "category_l2": l2,
        "tags": tags,
        "info_status": edition.info_status,
        "info_status_label": INFO_STATUS_LABELS.get(edition.info_status, edition.info_status),
        "ebook_status": edition.ebook_status,
        "key_flag": edition.key_flag,
        "key_source": edition.key_source,
        "cover_url": _cover_url(edition),
        "cover_source_url": edition.cover_source_url,
        "description": edition.description,
        "author_bio": edition.author_bio,
        "ai_summary": edition.ai_summary,
        "toc": toc,
        "missing_fields": edition.missing_fields_json or [],
        "conflicts": edition.conflicts_json or [],
        "candidates": edition.candidates_json or [],
        "sources": edition.sources_json or [],
        "search_evidence": edition.search_evidence_json or [],
        "last_fetched_at": edition.last_fetched_at,
        "created_at": edition.created_at,
        "updated_at": edition.updated_at,
        "version": edition.version,
        "copies": _copy_items_with_layer(db, edition),
        "ebooks": ebooks,
        "status_summary": counts["status_summary"],
        "copy_count": counts["copy_count"],
        "on_shelf_count": counts["on_shelf_count"],
        "sold_count": counts["sold_count"],
        "uncollected_count": counts["uncollected_count"],
        "active_job": job_dict(active_job),
        "last_job": job_dict(last_job),
        "manual_fields": edition.manual_fields_json or [],
        "p0_sample_ids": p0_ids,
        "can_delete": delete_block_reason is None,
        "delete_block_reason": delete_block_reason,
        "set_total_volumes": edition.book_set.total_volumes if edition.book_set is not None else None,
        "set_volumes": set_volumes,
        "can_volume_create": volume_create_block_reason is None,
        "volume_create_block_reason": volume_create_block_reason,
        "can_split": split_block_reason is None,
        "split_block_reason": split_block_reason,
        "auto_filled": edition.auto_filled,
    }


def scan_entry_dict(entry: ScanEntry) -> dict:
    return {
        "id": entry.id,
        "client_uuid": entry.client_uuid,
        "raw_barcode": entry.raw_barcode,
        "isbn13": entry.isbn13,
        "result": entry.result,
        "edition_id": entry.edition_id,
        "copy_id": entry.copy_id,
        "p0_sample_id": entry.p0_sample_id,
        "scanned_at": entry.scanned_at,
        "error": entry.error,
    }


def scan_session_dict(db: Session, session: ScanSession) -> dict:
    count = db.scalar(select(func.count(ScanEntry.id)).where(ScanEntry.session_id == session.id)) or 0
    return {
        "id": session.id,
        "mode": session.mode,
        "target_level_code": session.target_level_code,
        "p0_batch_id": session.p0_batch_id,
        "device_id": session.device_id,
        "created_by": session.created_by,
        "started_at": session.started_at,
        "finished_at": session.finished_at,
        "scanned_count": int(count),
    }
